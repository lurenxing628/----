"""Prove resources, occupied intervals, calendar duration and readiness explicitly."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import chain
from typing import TYPE_CHECKING, AbstractSet, Any, Dict, List, Mapping, Optional, Sequence, Tuple, cast

from core.algorithm_contracts.schedule_point_evidence import SchedulePointEvidence
from core.algorithm_runtime.operation_effort import internal_operation_effort
from core.models.content import content_text
from core.models.enums import OperationRequirementRole
from core.models.target_quantity import target_quantity
from core.models.workbench_run_adoption import CandidateAdoptionBlocked
from core.services.scheduler.run.schedule_payload_contract import (
    ValidatedSchedulePayload,
    build_validated_schedule_payload,
)
from core.services.workbench.facts.archived_calendar import planned_machine_span
from core.services.workbench.facts.piece_scope import block

from .compute_validation import prepare_candidate_validation_context, validate_candidate
from .input_runtime import RuntimeResourceInputs, runtime_resource_inputs
from .schedule_occupancy_constraints import (
    collect_occupancy_issues,
    collect_resource_segments,
    resource_overlap_issue,
)
from .schedule_row_constraints import (
    calendar_duration_verdict,
    collect_draft_predecessor_issues,
    evaluate_draft_row,
    external_holds_resources,
    readiness_problem,
    resource_gaps,
)

if TYPE_CHECKING:
    from .input import PreparedBusinessInput


@dataclass(frozen=True)
class ScheduleValidationOutcome:
    validated_payload: ValidatedSchedulePayload
    issues: Tuple[Dict[str, Any], ...]


def arrangement_calendar(business: PreparedBusinessInput, arrangements: Sequence[Any]):
    operator_ids = frozenset(
        item
        for item in (
            *(seed["operator_id"] for seed in business.seeds.seed_results),
            *(op.operator_id for op in business.operations),
            *(row.operator_id for row in arrangements),
        )
        if item is not None
    )
    return business.facts.calendar(operator_ids)


def prepare_schedule_validation_context(
    business: PreparedBusinessInput,
    *,
    validation_context: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """What every row check of ``business`` shares; no downtime is read here: a row that plans a machine span reads its
    machine's downtime from the capture when it is checked (``RuntimeResourceInputs.downtime_index``)."""
    required_hours = {
        effort.op_id: float(effort.required_standard_hours)
        for effort in business.operation_efforts
        if effort.requirement_role == OperationRequirementRole.NEW_SCHEDULE.value
        and effort.required_standard_hours is not None
    }
    return {
        "checks": business.facts.checks(),
        "ops": {op.id: op for op in business.operations},
        "raw_batches": {batch_id: vars(batch) for batch_id, batch in business.batches.items()},
        "actual": business.execution_guard.execution_completed_op_ids,
        "continuation": business.execution_guard.execution_continuation_op_ids,
        "actual_intervals": business.seeds.unscheduled_external_seed_by_op,
        "required_hours": required_hours,
        "validation_context": (
            prepare_candidate_validation_context(business)
            if validation_context is None
            else validation_context
        ),
    }


#: 分件采用排出的工序不是共同工序与每个分件各一次（不含已结案、跳过的）时的拒绝说法。
PIECE_SCOPE_INCOMPLETE = "排产结果没有把共同工序和每个分件各排一次，本次没有采用。请回「执行排产」重新排一次。"
CANDIDATE_CONSTRAINT_UNPROVEN = "这个候选方案没有通过完整复核，不能采用，正式计划没有改动。请重新排产后再试。"


def require_adoption_schedule_scope(prepared: PreparedBusinessInput, payload: ValidatedSchedulePayload) -> None:
    """A formal adoption arranges exactly the operations ``prepared`` allows, checked once per adoption: a piece scope
    refuses by its own code before its constraint issues (``piece_adoption.validate_piece_adoption``), any other scope
    after them and after its saved record is matched; publication keeps a lawful partial result."""
    if payload.scheduled_op_ids != prepared.allowed_op_ids:
        if prepared.piece_scope is not None:
            block("piece_scope_incomplete", PIECE_SCOPE_INCOMPLETE)
        raise CandidateAdoptionBlocked("candidate_scope_incomplete", "这个候选方案没有排全选中的工序，不能采用。请重新排产后再试。")


_CANDIDATE_ISSUES = {
    "protected_resource_invalid": {
        "code": "candidate_resource_invalid",
        "message": "实际安排的原资源身份或自制外协归属不完整，不能正式采用。",
    },
    "resource_invalid": {
        "code": "candidate_resource_invalid",
        "message": "候选实际使用的设备、人员资质、工种或供应商不合法。",
    },
    "material_not_ready": {
        "code": "candidate_material_not_ready",
        "message": "候选仍有未齐套物料，不能正式采用。",
    },
    "before_material": {
        "code": "candidate_before_material",
        "message": "候选安排早于本工序物料到齐日期。",
    },
    "before_ready_date": {
        "code": "candidate_before_ready_date",
        "message": "候选安排早于实际可开工日期。",
    },
    "before_execution_release": {
        "code": "candidate_before_execution_release",
        "message": "候选安排早于暂停后的最早可重排时间。",
    },
    "calendar_duration_conflict": {
        "code": "candidate_calendar_duration_conflict",
        "message": "候选开完工时间与真实班次、效率、停机或工时不一致。",
    },
    "calendar_unproven": {
        "code": "candidate_constraint_unproven",
        "message": CANDIDATE_CONSTRAINT_UNPROVEN,
    },
    "execution_resource_interval_unknown": {
        "code": "execution_resource_interval_unknown",
        "message": "同一设备或人员在排产起日之后有起止时间不完整的历史报工，无法证明资源何时可用。",
    },
    "external_resource_conflict": {
        "code": "candidate_external_resource_conflict",
        "message": "外协候选带有未支持的内部资源占用。",
    },
    "external_duration_conflict": {
        "code": "candidate_external_duration_conflict",
        "message": "外协候选与真实外协周期不一致。",
    },
}

_PIECE_ISSUES = {
    "protected_resource_invalid": {
        "code": "piece_resource_invalid",
        "message": "原工序资料或分配的设备、人员、工种资格有问题，本次没有采用。请到基础资料核对后重新排产。",
    },
    "resource_invalid": {
        "code": "piece_resource_invalid",
        "message": "原工序资料或分配的设备、人员、工种资格有问题，本次没有采用。请到基础资料核对后重新排产。",
    },
    "material_not_ready": {
        "code": "piece_material_not_ready",
        "message": "批次齐套条件不满足，本次没有采用。请到批次管理核对齐套状态后重新排产。",
    },
    "before_material": {
        "code": "piece_before_material",
        "message": "有工序早于本序物料到齐日期，本次没有采用。请重新排产。",
    },
    "before_ready_date": {
        "code": "piece_before_ready_date",
        "message": "有工序排在齐套日期之前，本次没有采用。请回「执行排产」重新排一次。",
    },
    "before_execution_release": {
        "code": "piece_before_execution_release",
        "message": "有工序排在暂停后的最早可重排时间之前，本次没有采用。请回「执行排产」重新排一次。",
    },
    "calendar_duration_conflict": {
        "code": "piece_calendar_duration_conflict",
        "message": "工序时长和数量、工时定额、工作日历算出来的对不上，本次没有采用。请回「执行排产」重新排一次。",
    },
    "calendar_unproven": {
        "code": "piece_constraint_unproven",
        "message": "按现在的工作日历算不出这道工序的完工时间，本次没有采用。请核对工作日历、个人日历或班次后重新排产。",
    },
    "execution_resource_interval_unknown": {
        "code": "execution_resource_interval_unknown",
        "message": "同一设备或人员在排产起日之后有起止时间不完整的历史报工，无法证明资源何时可用。",
    },
    "external_resource_conflict": {
        "code": "piece_external_duration_conflict",
        "message": "外协工序的周期或设备人员安排和原资料不一致，本次没有采用。请回「执行排产」重新排一次。",
    },
    "external_duration_conflict": {
        "code": "piece_external_duration_conflict",
        "message": "外协工序的周期或设备人员安排和原资料不一致，本次没有采用。请回「执行排产」重新排一次。",
    },
}


def _candidate_external_conflict(calendar: Any, row: Any, op: Any, actual_intervals: Mapping[int, Any]) -> bool:
    expected = actual_intervals.get(row.op_id)
    if expected is not None:
        return expected != (row.start_time, row.end_time)
    days = op.ext_group_total_days if op.ext_merge_mode == "merged" else op.ext_days
    return calendar.add_calendar_days(row.start_time, days) != row.end_time


def _unproven_release(guard: Any, row: Any) -> bool:
    return row.machine_id in guard.unproven_machine_ids or row.operator_id in guard.unproven_operator_ids


def _protected_problem(
    guard: Any,
    row: Any,
    span: Optional[Tuple[str, Any, Any]],
    downtimes: RuntimeResourceInputs,
    protected_gaps: Sequence[Any],
    *,
    is_actual: bool,
) -> Optional[str]:
    """A protected cycle checks its protected resource identities; a completed actual nothing more, an internal WIP
    continuation its resources' known release and only its positive-length tail against downtime."""
    if protected_gaps:
        return "protected_resource_invalid"
    if is_actual or row.source != "internal":
        return None
    if _unproven_release(guard, row):
        return "execution_resource_interval_unknown"
    # 续占只按正时长尾段核停机，不按标准工时重算。
    if span is not None and downtimes.downtime_index(span[0]).overlaps(span[1], span[2]):
        return "calendar_duration_conflict"
    return None


def _new_arrangement_problem(
    prepared: PreparedBusinessInput,
    checks: Any,
    row: Any,
    algo: Any,
    raw_batch: Mapping[str, Any],
    raw: Mapping[str, Any],
    *,
    resource_invalid: bool,
) -> Optional[str]:
    """A newly planned row's resources, readiness and execution release (a protected cycle checks none of them)."""
    if resource_invalid:
        return "resource_invalid"
    code = readiness_problem(checks, raw_batch, raw, row.start_time, prepared.settings)
    if code is None and algo.execution_release_at is not None and row.start_time < algo.execution_release_at:
        return "before_execution_release"
    return code


def _internal_problem(
    guard: Any,
    calendar: Any,
    row: Any,
    algo: Any,
    batch: Any,
    span: Optional[Tuple[str, Any, Any]],
    downtimes: RuntimeResourceInputs,
    required_hours: Mapping[int, float],
    *,
    held: bool,
) -> Optional[str]:
    """An internal row's resources' known release, then, unless publication holds it, its duration recomputed from its
    start; only a positive span (``planned_machine_span``) has one, and it sees only the downtime that span crosses."""
    if _unproven_release(guard, row):
        return "execution_resource_interval_unknown"
    if held or span is None:
        return None
    machine_id, start, end = span
    total_hours = required_hours.get(row.op_id)
    if total_hours is None:
        _, target = target_quantity(algo.piece_id, batch.quantity)
        total_hours = float(
            cast(
                float,
                internal_operation_effort(
                    algo, batch, remaining_quantity=None, slot_quantity=cast(int, target)
                ).required_standard_hours,
            )
        )
    # 重算是否对得上只看与这段安排相交的停机：视界内无班段归 calendar_unproven，班次/停机对不上归冲突。
    return calendar_duration_verdict(
        calendar, row, algo, batch, downtimes.downtime_index(machine_id).between(start, end),
        total_hours_base=total_hours,
    )


def _external_problem(
    calendar: Any, row: Any, algo: Any, actual_intervals: Mapping[int, Any], *, held: bool
) -> Optional[str]:
    if external_holds_resources(row):
        return "external_resource_conflict"
    if not held and _candidate_external_conflict(calendar, row, algo, actual_intervals):
        return "external_duration_conflict"
    return None


def _evaluate_row(
    prepared: PreparedBusinessInput,
    calendar: Any,
    checks: Any,
    row: Any,
    algo: Any,
    batch: Any,
    raw_batch: Mapping[str, Any],
    raw: Mapping[str, Any],
    downtimes: RuntimeResourceInputs,
    actual_ids: Any,
    continuation_ids: Any,
    actual_intervals: Mapping[int, Any],
    required_hours: Mapping[int, float],
    *,
    purpose: str,
) -> Optional[str]:
    guard = prepared.execution_guard
    is_actual = row.op_id in actual_ids
    is_continuation = row.op_id in continuation_ids
    protected_cycle = is_actual or is_continuation or row.op_id in actual_intervals
    protected_gaps, field_gaps, res_gaps = resource_gaps(
        checks, raw_batch, raw, protected_cycle=protected_cycle
    )
    # 只有计划占设备的正时长自制安排核停机：完工实绩、外协与零工时点不读停机（点照常核班次，见载荷的点见证）。
    span = planned_machine_span(row.source, row.machine_id, row.start_time, row.end_time, completed=is_actual)
    if protected_cycle and (protected_gaps or is_actual or is_continuation):
        return _protected_problem(guard, row, span, downtimes, protected_gaps, is_actual=is_actual)
    if not protected_cycle:
        code = _new_arrangement_problem(
            prepared, checks, row, algo, raw_batch, raw, resource_invalid=bool(field_gaps or res_gaps)
        )
        if code is not None:
            return code
    held = purpose == "publication" and row.op_id in prepared.seeds.frozen_op_ids
    if row.source == "internal":
        return _internal_problem(guard, calendar, row, algo, batch, span, downtimes, required_hours, held=held)
    return _external_problem(calendar, row, algo, actual_intervals, held=held)


def evaluate_draft_schedule_constraints(
    downtimes: RuntimeResourceInputs,
    rows: Sequence[Mapping[str, Any]],
    *,
    active_refs: AbstractSet[str],
    context: Mapping[str, Any],
) -> Tuple[Dict[str, Any], ...]:
    """A trial draft's constraint issues over ``rows``, its live rows (``TrialValidator``) of operation refs
    ``active_refs``, each reported once: the occupancy blockers come out of ``collect_occupancy_issues`` already
    unique and share no code with the rest, which are deduplicated here by content in their order. A row's planned
    downtime is read from ``downtimes``, this transaction's capture, only when that row is checked against it."""
    trial_intervals = context["trial_intervals"]
    issues: List[Dict[str, Any]] = []
    for row in rows:
        issues.extend(evaluate_draft_row(downtimes, row, context))
    issues.extend(
        collect_draft_predecessor_issues(
            rows,
            trial_intervals.rows,
            unarranged_started=context["unarranged_started"],
            topology=context["predecessor_topology"],
        )
    )
    occupancy = collect_occupancy_issues(
        rows,
        context["live"],
        active_refs=active_refs,
        trial_intervals=trial_intervals,
        chassis_rows=context["chassis_rows"],
        since=context["occupancy_since"],
    )
    unique = {content_text(item): item for item in chain(context["base_issues"], issues, context["piece_issues"])}
    return (*unique.values(), *occupancy)


def bind_validated_schedule_outcome(
    business: PreparedBusinessInput,
    schedule_rows: Sequence[Any],
    *,
    proven_points: Mapping[int, SchedulePointEvidence],
) -> ScheduleValidationOutcome:
    """A checked trial's rows as the validated payload. ``proven_points`` are the point witnesses its check issued
    for the current side, by operation id (``TrialSide.witness``): a zero-length final row is a point event only when
    the witness of its operation matches it (``verified_point``); no other proof is drawn here."""
    payload = build_validated_schedule_payload(
        schedule_rows,
        allowed_op_ids=business.allowed_op_ids,
        point_validator=lambda row: proven_points.get(row.op_id),
        operation_sources=business.operation_sources,
    )
    return ScheduleValidationOutcome(validated_payload=payload, issues=())


def evaluate_schedule_constraints(
    business: PreparedBusinessInput,
    calendar: Any,
    arrangements: Sequence[Any],
    *,
    purpose: str = "adoption",
    context: Optional[Mapping[str, Any]] = None,
    failure_details: Sequence[Any] = (),
) -> ScheduleValidationOutcome:
    """Unified schedule constraint evaluation for candidate publication and adoption."""
    resolved_context = prepare_schedule_validation_context(business) if context is None else context
    payload = validate_candidate(
        business,
        arrangements,
        failure_details=failure_details,
        context=resolved_context["validation_context"],
    )
    rows: Sequence[Any] = payload.schedule_rows
    resource_segments = collect_resource_segments(rows, business.execution_guard)
    overlap_issue = resource_overlap_issue(resource_segments)
    if overlap_issue is not None:
        return ScheduleValidationOutcome(validated_payload=payload, issues=(overlap_issue,))
    checks = resolved_context["checks"]
    ops = resolved_context["ops"]
    algo_by_id = resolved_context["validation_context"]["algo_by_id"]
    raw_batches = resolved_context["raw_batches"]
    actual_ids = resolved_context["actual"]
    continuation_ids = resolved_context["continuation"]
    actual_intervals = resolved_context["actual_intervals"]
    required_hours = resolved_context["required_hours"]
    downtimes = runtime_resource_inputs(business.facts)

    issue_map = _PIECE_ISSUES if business.piece_scope is not None else _CANDIDATE_ISSUES
    for row in rows:
        op = ops[row.op_id]
        algo = algo_by_id[row.op_id]
        batch = business.batches[op.batch_id]
        raw_batch = raw_batches[op.batch_id]
        raw = {**vars(op), "machine_id": row.machine_id, "operator_id": row.operator_id}
        reason = _evaluate_row(
            business,
            calendar,
            checks,
            row,
            algo,
            batch,
            raw_batch,
            raw,
            downtimes,
            actual_ids,
            continuation_ids,
            actual_intervals,
            required_hours,
            purpose=purpose,
        )
        if reason is not None:
            return ScheduleValidationOutcome(validated_payload=payload, issues=(issue_map[reason],))
    return ScheduleValidationOutcome(validated_payload=payload, issues=())


def validate_adoption_constraints(prepared: PreparedBusinessInput, payload: Sequence[Any]) -> ScheduleValidationOutcome:
    outcome = evaluate_schedule_constraints(
        prepared,
        arrangement_calendar(prepared, payload),
        payload,
    )
    if outcome.issues:
        first = outcome.issues[0]
        raise CandidateAdoptionBlocked(first["code"], first["message"])
    return outcome
