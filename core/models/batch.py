from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import AbstractSet, Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

from core.shared.stored_dates import stored_day

from .enums import BatchPriority, DeliveryRisk, DueState, ReadyStatus

RUSH_BATCH_PRIORITIES = frozenset((BatchPriority.URGENT.value, BatchPriority.CRITICAL.value))
DueDateRecord = Tuple[Optional[str], Optional[datetime], str, Optional[str]]
_NO_DELAY, _HOUR, _DAY = timedelta(0), timedelta(hours=1), timedelta(days=1)


@dataclass
class Batch:
    batch_id: str
    part_no: str
    part_name: Optional[str] = None
    quantity: int = 0
    due_date: Optional[str] = None  # YYYY-MM-DD（SQLite DATE）
    priority: str = BatchPriority.NORMAL.value  # normal/urgent/critical
    ready_status: str = ReadyStatus.YES.value  # yes/no/partial
    ready_date: Optional[str] = None  # YYYY-MM-DD（SQLite DATE）；仅启用齐套检查时表示最早可开工日
    remark: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    plan_code: Optional[str] = None  # 计划号（可空）
    pinned: int = 0  # 1 表示批次被钉住

    def to_dict(self) -> Dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "part_no": self.part_no,
            "part_name": self.part_name,
            "quantity": self.quantity,
            "due_date": self.due_date,
            "priority": self.priority,
            "ready_status": self.ready_status,
            "ready_date": self.ready_date,
            "remark": self.remark,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "plan_code": self.plan_code,
            "pinned": self.pinned,
        }


@dataclass(frozen=True)
class BatchDeliveryVerdict:
    """Whole-batch delivery evaluation shared by workbench delivery projection and strategy cards.

    ``delay`` is the exact overrun past the exclusive deadline; hours and days divide its integer microseconds once."""

    known: bool
    is_overdue: Optional[bool]
    delay: Optional[timedelta]
    risk: str

    @property
    def on_time(self) -> bool:
        return self.known and self.is_overdue is False

    @property
    def delay_hours(self) -> Optional[float]:
        return self.delay / _HOUR if self.delay is not None else None

    @property
    def delay_days(self) -> Optional[float]:
        return self.delay / _DAY if self.delay is not None else None


@dataclass(frozen=True)
class DeliveryScope:
    """本次受理范围内有效批次的完整工序分母、结案成员与解析交期。"""

    expected_ops_by_batch: Mapping[str, FrozenSet[int]]
    closed_out_ops_by_batch: Mapping[str, FrozenSet[int]]
    due_by_batch: Mapping[str, DueDateRecord]


@dataclass(frozen=True)
class RushStats:
    """急单整批交付统计：只有整批排齐且明确交期内按期才进 ``on_time_ids``。"""

    on_time_ids: FrozenSet[str]
    unknown_ids: FrozenSet[str]
    unmet_ids: Tuple[str, ...]
    known_tardiness: timedelta = timedelta()


def parse_stored_due_date(raw: Any) -> DueDateRecord:
    """A stored due date's raw text or ``date``, under the same strict rule as scheduling admission."""
    day = raw if isinstance(raw, date) and not isinstance(raw, datetime) else stored_day(raw)
    if day is None:
        missing = raw is None or raw == ""
        return None, None, DueState.INVALID.value, "due_date_missing" if missing else "due_date_invalid"
    text = raw if type(raw) is str else day.isoformat()
    if day == date.max:
        return text, None, DueState.UNSPECIFIED.value, None
    return text, datetime(day.year, day.month, day.day, 0, 0, 0) + timedelta(days=1), DueState.SPECIFIED.value, None


def whole_batch_coverage(
    expected: AbstractSet[Any],
    scheduled_ops: AbstractSet[Any],
    *,
    closed_out_ops: AbstractSet[Any],
) -> Tuple[FrozenSet[Any], FrozenSet[Any], FrozenSet[Any]]:
    """Return ``(closed_out_in_scope, scheduled_active, missing)`` under the whole-batch rule."""
    closed_out = frozenset(expected & closed_out_ops)
    scheduled = frozenset(op for op in scheduled_ops if op not in closed_out)
    missing = frozenset(expected - scheduled - closed_out)
    return closed_out, scheduled, missing


def evaluate_batch_delivery(
    *,
    complete: bool,
    finish: Optional[datetime],
    deadline: Optional[datetime],
    due_state: str,
) -> BatchDeliveryVerdict:
    """Judge on-time/overdue/unknown for one batch from whole-batch completion and exclusive deadline."""
    known, overdue, delay = False, None, None
    if complete and finish is not None and deadline is not None:
        known, overdue = True, finish >= deadline
        delay = max(_NO_DELAY, finish - deadline)
    risk = (
        DeliveryRisk.NOT_APPLICABLE.value
        if due_state == DueState.UNSPECIFIED.value
        else DeliveryRisk.OVERDUE.value
        if overdue
        else DeliveryRisk.ON_TIME.value
        if known
        else DeliveryRisk.UNKNOWN.value
    )
    return BatchDeliveryVerdict(
        known=known, is_overdue=overdue, delay=delay, risk=risk,
    )


def build_delivery_scope(
    active_batches: Mapping[str, Batch],
    operations: Sequence[Any],
    closed_out_op_ids: FrozenSet[int],
) -> DeliveryScope:
    expected_mut: Dict[str, Set[int]] = {bid: set() for bid in active_batches}
    closed_mut: Dict[str, Set[int]] = {bid: set() for bid in active_batches}
    for op in operations:
        bid = op.batch_id
        if bid not in expected_mut:
            continue
        oid = int(op.id)
        expected_mut[bid].add(oid)
        if oid in closed_out_op_ids:
            closed_mut[bid].add(oid)
    return DeliveryScope(
        expected_ops_by_batch={bid: frozenset(oids) for bid, oids in expected_mut.items()},
        closed_out_ops_by_batch={bid: frozenset(oids) for bid, oids in closed_mut.items()},
        due_by_batch={bid: parse_stored_due_date(batch.due_date) for bid, batch in active_batches.items()},
    )


def batch_result_summary(
    results: Sequence[Any],
) -> Tuple[Dict[str, Set[int]], Dict[str, datetime]]:
    scheduled_ops: Dict[str, Set[int]] = {}
    finishes: Dict[str, datetime] = {}
    for row in results:
        scheduled_ops.setdefault(row.batch_id, set()).add(row.op_id)
        prev = finishes.get(row.batch_id)
        if prev is None or row.end_time > prev:
            finishes[row.batch_id] = row.end_time
    return scheduled_ops, finishes


def batch_delivery_verdict(
    batch_id: str,
    *,
    scheduled_ops_by_batch: Mapping[str, AbstractSet[int]],
    finish_by_batch: Mapping[str, datetime],
    expected_ops_by_batch: Mapping[str, FrozenSet[int]],
    closed_out_ops_by_batch: Mapping[str, FrozenSet[int]],
    due_by_batch: Mapping[str, DueDateRecord],
) -> BatchDeliveryVerdict:
    expected = expected_ops_by_batch[batch_id]
    closed_out = closed_out_ops_by_batch.get(batch_id, frozenset())
    _, _, missing = whole_batch_coverage(
        expected, scheduled_ops_by_batch.get(batch_id, frozenset()), closed_out_ops=closed_out
    )
    _raw_due, deadline, due_state, _due_issue = due_by_batch[batch_id]
    return evaluate_batch_delivery(
        complete=bool(expected) and not missing,
        finish=finish_by_batch.get(batch_id),
        deadline=deadline,
        due_state=due_state,
    )


def rush_stats(
    results: Sequence[Any],
    *,
    rush_batch_ids: FrozenSet[str],
    expected_ops_by_batch: Mapping[str, FrozenSet[int]],
    closed_out_ops_by_batch: Mapping[str, FrozenSet[int]],
    due_by_batch: Mapping[str, DueDateRecord],
) -> RushStats:
    if not rush_batch_ids:
        return RushStats(frozenset(), frozenset(), (), timedelta())
    scheduled_ops, finishes = batch_result_summary(results)
    on_time: Set[str] = set()
    unknown: Set[str] = set()
    unmet: List[str] = []
    tardiness = timedelta()
    for bid in sorted(rush_batch_ids):
        verdict = batch_delivery_verdict(
            bid,
            scheduled_ops_by_batch=scheduled_ops,
            finish_by_batch=finishes,
            expected_ops_by_batch=expected_ops_by_batch,
            closed_out_ops_by_batch=closed_out_ops_by_batch,
            due_by_batch=due_by_batch,
        )
        if verdict.on_time:
            on_time.add(bid)
        elif verdict.delay is None:
            unknown.add(bid)
            unmet.append(bid)
        else:
            tardiness += verdict.delay
            unmet.append(bid)
    return RushStats(frozenset(on_time), frozenset(unknown), tuple(unmet), tardiness)


def overdue_batch_stats(
    results: Sequence[Any],
    *,
    batch_ids: FrozenSet[str],
    expected_ops_by_batch: Mapping[str, FrozenSet[int]],
    closed_out_ops_by_batch: Mapping[str, FrozenSet[int]],
    due_by_batch: Mapping[str, DueDateRecord],
) -> Tuple[int, timedelta]:
    scheduled_ops, finishes = batch_result_summary(results)
    overdue = 0
    tardiness = timedelta()
    for bid in batch_ids:
        if bid not in expected_ops_by_batch:
            continue
        verdict = batch_delivery_verdict(
            bid,
            scheduled_ops_by_batch=scheduled_ops,
            finish_by_batch=finishes,
            expected_ops_by_batch=expected_ops_by_batch,
            closed_out_ops_by_batch=closed_out_ops_by_batch,
            due_by_batch=due_by_batch,
        )
        if verdict.delay is not None and verdict.is_overdue is True:
            overdue += 1
            tardiness += verdict.delay
    return overdue, tardiness
