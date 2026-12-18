"""Exact internal point events; no payload, persistence or adoption bypass."""

from core.models.enums import SourceType
from core.models.schedule_arrangement import SchedulePointEvidence, is_point_work
from core.models.target_quantity import target_quantity

#: 有原定额的工序不是零工时工序：零工时复核（``require_point_work``）与求解发布拒绝（``run/solve_selection``）共用的码与文案。
POINT_DURATION_NONZERO = "point_duration_nonzero"
POINT_DURATION_NONZERO_MESSAGE = "这道工序有实际工时，不是零工时工序。"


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


def require_point_work(setup_us, unit_us, quantity):
    """Raise PointEventError unless zero setup and zero unit work over ``quantity`` make an internal point event."""
    if not is_point_work(SourceType.INTERNAL.value, setup_us, unit_us, quantity):
        raise PointEventError(POINT_DURATION_NONZERO, POINT_DURATION_NONZERO_MESSAGE)


def completed_point_evidence(op_id, setup_us, unit_us, quantity, *, at, machine_id, operator_id):
    """The point witness of internal work completed at the one instant ``at``: zero setup and zero unit work over its
    target ``quantity`` (proven by ``point_work_quantity``), on the machine and operator it was done on. Raises
    PointEventError when the work has hours.

    Its one caller, a trial row's current side (``trial/constraints``), hands over the zero-length completion its draft
    admitted and still anchors, and judges itself whether the work is internal."""
    require_point_work(setup_us, unit_us, quantity)
    return SchedulePointEvidence(op_id, machine_id, operator_id, at)


def point_event_dto():
    """Point-event marker fields only; callers retain their own temporal and identity keys."""
    return {"event_kind": "point", "duration_seconds": 0, "occupies_resources": False}


def overlaps(start, end, low, high):
    return low <= start < high if start == end else start < high and end > low
