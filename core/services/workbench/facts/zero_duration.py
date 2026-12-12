"""Exact internal point events; no payload, persistence or adoption bypass."""

from datetime import datetime
from itertools import chain

from core.algorithm_contracts.schedule_point_evidence import SchedulePointEvidence, is_point_work
from core.algorithm_runtime.internal_slot import estimate_point_slot
from core.models.enums import SourceType
from core.models.target_quantity import target_quantity


class PointEventError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def point_work_quantity(piece_id, batch_quantity, execution):
    """The point work's target from its execution record, proven against the original single-piece target (never
    the enclosing batch quantity).

    Every caller hands over admitted identities: ``piece_id`` is an archived or admitted operation's, of a batch of
    ``batch_quantity``, and ``execution`` the record of that operation's permanent ref: written with it from one
    source (a disposition's own ``execution``, or a draft row's saved point work), or, for a trial row's current
    completed point, the record its check reads of the work its draft admitted (``TrialOrigin.admitted_work``). What
    this proves across sources is that the record's target and counting basis are the operation's; whether the work
    is internal is the caller's own point judgment. ``batch_quantity`` is a positive count wherever the batch comes
    from: ``Batches.quantity`` by CHECK, an admitted draft or run archive by the same domain, the official plan's
    ``Schedule.batch_quantity`` as written from it."""
    basis, quantity = target_quantity(piece_id, batch_quantity)
    target = execution["target_quantity"]
    if type(target) is not int or target != quantity or execution["target_basis"] != basis:
        raise PointEventError("quantity_unknown", "零工时工序的数量或计数方式与原报工记录不一致，不能核对。")
    return target


def _require_naive_datetime(at):
    if not isinstance(at, datetime) or at.tzinfo is not None:
        raise PointEventError("point_time_invalid", "零工时工序的时间必须是完整时刻。")


def completed_point_evidence(op_id, setup_hours, unit_hours, quantity, *, at, machine_id, operator_id):
    """The point witness of internal work completed at the one instant ``at``: zero setup and zero unit hours over its
    target ``quantity`` (proven by ``point_work_quantity``), on the machine and operator it was done on. Raises
    PointEventError when the work has hours.

    Each caller hands over a zero-length completion it already admitted, and judges whether the work is internal and
    still this completion: a candidate's row its payload admitted with equal start and end
    (``schedule_payload_contract``), matched to the operation's guarded execution fact; a trial's current side at its
    admitted zero-length span, holding its draft's still standing completed anchor."""
    if not is_point_work(SourceType.INTERNAL.value, setup_hours, unit_hours, quantity):
        raise PointEventError("point_duration_nonzero", "这道工序有实际工时，不是零工时工序。")
    return SchedulePointEvidence(op_id, machine_id, operator_id, at, setup_hours, unit_hours, quantity)


def point_event_dto():
    """Point-event marker fields only; callers retain their own temporal and identity keys."""
    return {"event_kind": "point", "duration_seconds": 0, "occupies_resources": False}


def overlaps(start, end, low, high):
    return low <= start < high if start == end else start < high and end > low


def estimate_point_event(calendar, *, setup_hours, unit_hours, quantity, machine_id, operator_id, priority, start):
    """Use real shift/priority/efficiency rules, with no occupied resource interval.

    This is not an adoption proof: identity, precedence, readiness, locks and
    execution remain mandatory at the caller's complete-plan boundary. Callers estimate internal work only.
    """
    if not is_point_work(SourceType.INTERNAL.value, setup_hours, unit_hours, quantity):
        raise PointEventError("point_duration_nonzero", "这道工序有实际工时，不是零工时工序。")
    _require_naive_datetime(start)
    if any(type(value) is not str or not value.strip() for value in (machine_id, operator_id)):
        raise PointEventError("resource_required", "零工时工序也要选好设备和人员，虽然它不占设备人员时间。")
    return estimate_point_slot(calendar=calendar, priority=priority, machine_id=machine_id,
                               operator_id=operator_id, start=start)


def candidate_point_validator(schedule_input):
    """Build one index for all rows in this exact prepared input."""
    operations = {op.id: op for op in schedule_input.operations}
    dispositions = {item["op_id"]: item for item in schedule_input.dispositions}
    base_operators = frozenset(
        operator_id
        for operator_id in chain(
            (seed["operator_id"] for seed in schedule_input.seeds.seed_results),
            (op.operator_id for op in schedule_input.operations),
        )
        if operator_id is not None
    )

    def validate(row):
        return _candidate_point_evidence(schedule_input, row, operations, dispositions, base_operators)

    return validate


def _candidate_point_evidence(schedule_input, row, operations, dispositions, base_operators):
    op = operations[row.op_id]
    # 排产输入为每道工序恰好分类一行处置（classify_rows），找得到工序就找得到处置。
    disposition = dispositions[row.op_id]
    batch = schedule_input.batches[op.batch_id]
    if op.source != "internal":
        raise PointEventError("point_source_unproven", "只有自制工序才能是零工时工序。")
    quantity = point_work_quantity(op.piece_id, batch.quantity, disposition["execution"])
    if row.op_id in schedule_input.execution_guard.execution_completed_op_ids:
        evidence = completed_point_evidence(row.op_id, op.setup_hours, op.unit_hours, quantity, at=row.start_time,
                                            machine_id=row.machine_id, operator_id=row.operator_id)
        fact = schedule_input.execution_guard.execution_facts[row.op_id]
        if (
            (row.start_time, row.end_time) == (fact.actual_start_time, fact.actual_end_time)
            and (row.machine_id, row.operator_id) == (fact.actual_machine_id, fact.actual_operator_id)
        ):
            return evidence
    # 载荷准入在点校验之前已拒绝缺设备或人员的自制行（``schedule_payload_contract``），外协在上面已退出。
    calendar = schedule_input.facts.calendar(
        base_operators if row.operator_id in base_operators else base_operators | {row.operator_id}
    )
    start, end = estimate_point_event(calendar, setup_hours=op.setup_hours,
        unit_hours=op.unit_hours, quantity=quantity, machine_id=row.machine_id,
        operator_id=row.operator_id, priority=batch.priority, start=row.start_time)
    if (start, end) != (row.start_time, row.end_time):
        raise PointEventError("point_calendar_conflict", "零工时工序的时间不符合实际班表，不能采用。")
    return SchedulePointEvidence(row.op_id, row.machine_id, row.operator_id, start,
                                 op.setup_hours, op.unit_hours, quantity)
