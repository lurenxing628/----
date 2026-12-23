"""Checks one prepared report batch over its compact revision steps and raises its one public rejection.

一步修订直接核对终态投影：超报、同工序报工时段重叠、结案工序改完仍要完整、合并外协对不上、前后道冲突与跨版采用依据变化。
多步校验承接 XLSX 与外协同步的新增及不覆盖已填值的稀疏补齐（结案工序禁止新增且稀疏补齐不能清空已填有效工时，不产生结案不完整），
同时逐条识别跨当前正式计划版本的既有报工修订并共用 ``adopted_conflicts`` 核对（含暂停开放报工按当前正式版冻结段补齐放行）；
因为只增不改，数量、最早开工、稳定完工、同工序时段重叠与跨版采用冲突在步序上均单调，命中后二分出最早失败步并按原行号整单拒绝。
“稳定完工”指工序从某一步起直到本批最后一步都保持台账完工时的最晚实际完工；中途完工又被新单打开的不算。
"""

from bisect import bisect_right
from datetime import datetime
from functools import partial
from typing import Any, Dict, FrozenSet, Iterator, List, NamedTuple, Optional, Sequence, Set, Tuple

from core.models.enums import RetentionReason
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_execution import ExecutionProjection
from core.models.workbench_execution_input import required_report_fields
from core.services.execution.ledger_reader import (
    ExecutionLedgerReader,
    ExecutionLedgerReadScope,
    project_loaded_operation,
)
from core.services.execution.projection import (
    actual_period,
    classify_execution_state,
    occupied_segments,
    overlapping_segments,
)
from core.services.execution.quality import quantity_exceeds
from core.services.workbench.facts.plan_closeout import batch_execution_complete

from .production_report_dependencies import ReportDependencies
from .production_report_validation import (
    DeferredRead,
    Period,
    adopted_conflicts,
    execution_conflict_details,
    execution_conflicts,
    frozen_segments_loader,
    merged_cycle_error,
    project_adopted_rows,
    quantity_exceeded,
    single_merged_cycle_error,
    validate_report_step,
)

_NEVER = 1 << 30
_CLOSED_OUT_INCOMPLETE_MSG = "已结案批次的报工改完后仍要是完整的完工记录，有效工时不能清除。请填写有效工时后重新提交。"
_CONFLICT_MSG = "这次报工会影响前后道工序或已采用的排产安排。请先处理下面列出的影响。"
# 每组（合并外协组，或普通工序自己）只留最晚的一个完工时刻，整体再留最晚的两组：排除同组后取最晚只需看这两项。
_Top = Tuple[Tuple[datetime, Any], ...]


class BatchStep(NamedTuple):
    """One admitted changed row; ``index`` is its compact revision step number, from 1."""

    index: int
    row_number: int
    operation_ref: str
    report_ref: str
    row: Dict[str, Any]
    is_fact_step: bool


class ReportTrack(NamedTuple):
    """One track of revisions on an operation: full chains in ``steps``, fact-only steps, and terminal projection."""

    steps: Tuple[BatchStep, ...]
    fact_steps: Tuple[BatchStep, ...]
    after: ExecutionProjection


class OperationState(NamedTuple):
    """Per-operation revision tracks and terminal conflict flags."""

    all: ReportTrack
    adopted: ReportTrack
    adopted_before: ExecutionProjection
    check_adopted: bool
    check_conflicts: bool


class _Member(NamedTuple):
    value: Period
    before: Period


def project_rows(before: Dict[str, Any], op_ref: str, rows: Sequence[Dict[str, Any]]) -> ExecutionProjection:
    """``op_ref``'s authoritative projection over its pre-batch reports plus ``rows`` appended in order."""
    base = before["reports"].get(op_ref, {})
    histories = dict(base)
    copied: Set[str] = set()
    for row in rows:
        report_ref = row["report_ref"]
        if report_ref not in copied:
            histories[report_ref] = list(base[report_ref]) if report_ref in base else []
            copied.add(report_ref)
        histories[report_ref].append(row)
    return project_loaded_operation(dict(before, reports={op_ref: histories}), op_ref)


class _Tally:
    """Running totals of one operation's effective reports while filled values are only added, never overwritten."""

    def __init__(self, required: Sequence[str], parsed_times: Dict[str, datetime]):
        self.required, self.parsed_times = required, parsed_times
        self.known = self.unknown = self.incomplete = 0
        self.min_start: Optional[datetime] = None
        self.max_end: Optional[datetime] = None

    def count(self, values: Dict[str, Any], sign: int) -> None:
        quantity = values["completed_quantity"]
        if quantity is None:
            self.unknown += sign
        else:
            self.known += sign * quantity
        if any(values[field] is None for field in self.required):
            self.incomplete += sign

    def extend(self, values: Dict[str, Any]) -> None:
        if values["actual_start"] is not None:
            start = self._parse(values["actual_start"])
            self.min_start = start if self.min_start is None else min(self.min_start, start)
        if values["actual_end"] is not None:
            end = self._parse(values["actual_end"])
            self.max_end = end if self.max_end is None else max(self.max_end, end)

    def _parse(self, text: str) -> datetime:
        parsed = self.parsed_times.get(text)
        if parsed is None:
            parsed = self.parsed_times[text] = datetime.fromisoformat(text)
        return parsed

    def complete(self, target: Optional[int]) -> bool:
        return (
            classify_execution_state(
                has_reports=True,
                target_quantity=target,
                known_completed_quantity=self.known,
                unknown_record_count=self.unknown,
                records_complete=self.incomplete == 0,
                any_actual_end=self.max_end is not None,
            )
            == "complete"
        )


class _Timeline:
    """One operation's prefix states at its fact steps: change points of the earliest start and latest end,
    the first over-quantity step and the step its stable completion starts at."""

    def __init__(
        self,
        tally: _Tally,
        history: Dict[str, List[Dict[str, Any]]],
        target: Optional[int],
        fact_steps: Sequence[BatchStep],
    ):
        self.start_keys, self.starts = [0], [tally.min_start]
        self.end_keys, self.ends = [0], [tally.max_end]
        self.over = self.settled = _NEVER
        current: Dict[str, Dict[str, Any]] = {}
        for step in fact_steps:
            previous = current.get(step.report_ref)
            if previous is None and step.report_ref in history:
                previous = history[step.report_ref][-1]["values"]
            if previous is not None:
                tally.count(previous, -1)
            current[step.report_ref] = step.row["values"]
            tally.count(step.row["values"], 1)
            tally.extend(step.row["values"])
            self._mark(step.index, tally, target)

    def _mark(self, index: int, tally: _Tally, target: Optional[int]) -> None:
        if tally.min_start != self.starts[-1]:
            self.start_keys.append(index)
            self.starts.append(tally.min_start)
        if tally.max_end != self.ends[-1]:
            self.end_keys.append(index)
            self.ends.append(tally.max_end)
        if self.over == _NEVER and quantity_exceeds(tally.known, target):
            self.over = index
        if not tally.complete(target):
            self.settled = _NEVER
        elif self.settled == _NEVER:
            self.settled = index

    def start_at(self, k: int) -> Optional[datetime]:
        return self.starts[bisect_right(self.start_keys, k) - 1]

    def finish_at(self, k: int) -> Optional[datetime]:
        return None if k < self.settled else self.ends[bisect_right(self.end_keys, k) - 1]


def _push(top: _Top, value: Optional[datetime], group: Any) -> _Top:
    if value is None:
        return top
    latest = {group: value}
    for when, key in top:
        if key not in latest or when > latest[key]:
            latest[key] = when
    return tuple(sorted(((when, key) for key, when in latest.items()), key=lambda entry: entry[0], reverse=True)[:2])


def _merge(top: _Top, other: _Top) -> _Top:
    for when, key in other:
        top = _push(top, when, key)
    return top


def _inherited(tops: Dict[str, Tuple[_Top, _Top]], predecessors: Sequence[str]) -> Tuple[_Top, _Top]:
    """已算过的前道各自的两组最晚完工合成这一道的；只有一道前道时直接沿用它的。"""
    known = [tops[predecessor] for predecessor in predecessors if predecessor in tops]
    if not known:
        return (), ()
    every, changed = known[0]
    for other_every, other_changed in known[1:]:
        every, changed = _merge(every, other_every), _merge(changed, other_changed)
    return every, changed


def _later(top: _Top, group: Any, than: Optional[datetime]) -> bool:
    """排除同组后最晚的完工时刻是否晚于 ``than``。"""
    latest = next((when for when, key in top if key != group), None)
    return latest is not None and than is not None and latest > than


def _has_overlap(projection: ExecutionProjection) -> bool:
    return overlapping_segments(occupied_segments(projection)) is not None


class ReportBatchCheck:
    """Validates a prepared batch once all rows are admitted; raises the first causing step's rejection. The frozen
    segments of the current plan, needed only by some checks, are read through ``read_later``."""

    def __init__(
        self,
        *,
        ledger: ExecutionLedgerReader,
        ledger_scope: ExecutionLedgerReadScope,
        before: Dict[str, Any],
        before_projections: Dict[str, ExecutionProjection],
        parsed_times: Dict[str, datetime],
        closed_out: FrozenSet[str],
        dependencies: ReportDependencies,
        steps: Sequence[BatchStep],
        states: Dict[str, OperationState],
        read_later: DeferredRead,
    ):
        self.ledger, self.ledger_scope, self.before = ledger, ledger_scope, before
        self.before_projections, self.parsed_times, self.closed_out = before_projections, parsed_times, closed_out
        self.deps, self.steps, self.states = dependencies, steps, states
        self._load_frozen_segments = (
            frozen_segments_loader(ledger_scope.conn, before["plan"]["version"], read_later)
            if before["plan"] is not None
            else None
        )

    def run(self) -> None:
        if len(self.steps) == 1:
            self._check_single(self.steps[0])
            return
        self._prepare_multi()
        size = len(self.steps)
        direct = [op for op, state in self.states.items() if quantity_exceeded(state.all.after) is not None]
        # 只增不改：只有走过事实步的工序时段会变，终态不重叠的工序每一步都不重叠。
        overlapped = [op for op in self.first_fact if _has_overlap(self.states[op].all.after)]
        groups = dict.fromkeys(self.deps.merged[op] for op in self.entry_steps if op in self.deps.merged)
        hit_groups = [group for group in groups if self._merged_hit(group, size)]
        batches = dict.fromkeys(self.before["operations"][op]["batch_id"] for op in self.entry_steps)
        hit_batches = [batch_id for batch_id in batches if self._batch_hit(batch_id, size)]
        hit_adopted = [
            op
            for op, state in self.states.items()
            if state.check_adopted and self._adopted_for(op, state.adopted.after)
        ]
        if not (direct or overlapped or hit_groups or hit_batches or hit_adopted):
            return
        low, high = 1, size
        while low < high:
            middle = (low + high) // 2
            if (
                any(self._over(op, middle) for op in direct)
                or any(_has_overlap(self._projection_at(op, middle)) for op in overlapped)
                or any(self._merged_hit(group, middle) for group in hit_groups)
                or any(self._batch_hit(batch_id, middle) for batch_id in hit_batches)
                or any(self._adopted_hit(op, middle) for op in hit_adopted)
            ):
                high = middle
            else:
                low = middle + 1
        self._reject_at(self.steps[low - 1], hit_groups)

    def _prepare_multi(self) -> None:
        """多步才用的步序索引：各工序的首末事实步与起核步。"""
        self.first_fact = {
            op: state.all.fact_steps[0].index for op, state in self.states.items() if state.all.fact_steps
        }
        self.last_fact = {
            op: state.all.fact_steps[-1].index for op, state in self.states.items() if state.all.fact_steps
        }
        # 报工改了执行事实的工序都有事实步；从它的第一条事实步起核对它自己和前道的时间。
        self.entry_steps = {op: self.first_fact[op] for op, state in self.states.items() if state.check_conflicts}
        self._timelines: Dict[str, _Timeline] = {}
        self._members: Dict[str, _Member] = {}
        self._gate_cache: Dict[str, Tuple[int, int, int]] = {}
        self._axis_hits: Dict[Tuple[Any, int, int], bool] = {}

    def _check_single(self, step: BatchStep) -> None:
        op, row_number = step.operation_ref, step.row_number
        state = self.states[op]
        validate_report_step(
            state.all.after, report_ref=step.report_ref, row_number=row_number, is_fact_step=step.is_fact_step
        )
        if op in self.closed_out and not batch_execution_complete([state.all.after]):
            raise WorkbenchCommandRejected(
                "closed_out_field_locked",
                _CLOSED_OUT_INCOMPLETE_MSG,
                409,
                row_number=row_number,
                fields=("effective_processing_hours",),
            )
        merged = single_merged_cycle_error(
            self.deps,
            self.before,
            self.before["operations"][op],
            self.before_projections[op],
            state.all.after,
            correcting=step.row["action"] == "correct",
            closed_out=self.closed_out,
        )
        if merged is not None:
            merged.row_number = row_number
            raise merged
        if state.check_conflicts:
            conflicts = self._conflicts_at(step, after=state.all.after)
            if conflicts:
                raise self._conflict_rejection(conflicts, row_number)

    def _reject_at(self, step: BatchStep, hit_groups: List[Any]) -> None:
        """``step`` makes the first terminal hit hold; build its rejection strictly from prefix ``k = step.index``."""
        owner, k, row_number = step.operation_ref, step.index, step.row_number
        after = self._projection_at(owner, k)
        validate_report_step(after, report_ref=step.report_ref, row_number=row_number, is_fact_step=step.is_fact_step)
        group = self.deps.merged.get(owner)
        if group in hit_groups and self._merged_hit(group, k):
            peer = min(self._peer_choices(group, owner, k))[1]
            error = merged_cycle_error(self.deps, peer, actual_period(self._projection_at(peer, k)))
            error.row_number = row_number
            raise error
        raise self._conflict_rejection(self._conflicts_at(step, after=after), row_number)

    def _adopted_for(self, op: str, revised: ExecutionProjection) -> List[Dict[str, Any]]:
        task = self.before["current_tasks"][op]
        return adopted_conflicts(
            self.states[op].adopted_before,
            revised,
            self.before["operations"][op]["source"],
            execution_seed=task["retention_reason"] == RetentionReason.REPORT_PROTECTED.value,
            load_frozen_segments=self._load_frozen_segments,
        )

    def _adopted_hit(self, op: str, k: int) -> bool:
        track = self.states[op].adopted
        if k < track.fact_steps[0].index:
            return False
        if k >= track.fact_steps[-1].index:
            return True
        return bool(self._adopted_for(op, self._adopted_projection_at(op, k)))

    def _projections_at(self, refs: Sequence[str], k: int) -> List[ExecutionProjection]:
        return [self._projection_at(ref, k) for ref in refs]

    def _conflicts_at(self, step: BatchStep, *, after: ExecutionProjection) -> List[Dict[str, Any]]:
        op, k = step.operation_ref, step.index
        state = self.states[op]
        adopted_active = state.check_adopted and k >= state.adopted.fact_steps[0].index
        adopted = (state.adopted_before, self._adopted_projection_at(op, k)) if adopted_active else None
        return execution_conflicts(
            self.before,
            self.before_projections[op],
            after,
            dependencies=self.deps,
            adopted=adopted,
            projections_at=partial(self._projections_at, k=k),
            load_frozen_segments=self._load_frozen_segments,
        )

    def _conflict_rejection(self, conflicts: List[Dict[str, Any]], row_number: int) -> WorkbenchCommandRejected:
        details = execution_conflict_details(self.ledger, self.ledger_scope, conflicts)
        return WorkbenchCommandRejected("constraint_conflict", _CONFLICT_MSG, row_number=row_number, conflicts=details)

    def _timeline(self, op: str) -> _Timeline:
        if op not in self._timelines:
            history = self.before["reports"].get(op, {})
            tally = _Tally(required_report_fields(self.before["operations"][op]["source"]), self.parsed_times)
            for report_ref, rows in history.items():
                if report_ref not in self.before["voids"]:
                    tally.count(rows[-1]["values"], 1)
                    tally.extend(rows[-1]["values"])
            self._timelines[op] = _Timeline(
                tally, history, self.before_projections[op].target_quantity, self.states[op].all.fact_steps
            )
        return self._timelines[op]

    def _settled(self, op: str, k: int) -> bool:
        return k >= self.last_fact.get(op, 0)

    def _untouched(self, op: str, k: int) -> bool:
        return k < self.first_fact[op]

    def _over(self, op: str, k: int) -> bool:
        return self._settled(op, k) or (not self._untouched(op, k) and self._timeline(op).over <= k)

    def _bound(self, op: str, k: int, axis: int) -> Optional[datetime]:
        if self._settled(op, k):
            return actual_period(self.deps.projected[op])[axis]
        if self._untouched(op, k):
            return actual_period(self.before_projections[op])[axis]
        timeline = self._timeline(op)
        return timeline.start_at(k) if axis == 0 else timeline.finish_at(k)

    def _batch_hit(self, batch_id: str, k: int) -> bool:
        """单趟按拓扑序前推：任一工序的实际开工早于组外前道的实际完工。"""
        parents = self.deps.routes[batch_id][0]
        tops: Dict[str, Tuple[_Top, _Top]] = {}
        for node, predecessors in parents.items():
            if node not in self.deps.projected:
                continue
            group = self.deps.merged.get(node, node)
            every, changed = _inherited(tops, predecessors)
            start = self._bound(node, k, 0)
            if _later(changed, group, start) or (
                self.entry_steps.get(node, _NEVER) <= k and _later(every, group, start)
            ):
                return True
            finish = self._bound(node, k, 1)
            if self.entry_steps.get(node, _NEVER) <= k:
                changed = _push(changed, finish, group)
            tops[node] = _push(every, finish, group), changed
        return False

    def _member(self, op: str) -> _Member:
        if op not in self._members:
            value = actual_period(self.deps.projected[op])
            before = actual_period(self.before_projections[op]) if op in self.states else value
            self._members[op] = _Member(value, before)
        return self._members[op]

    def _gates(self, op: str) -> Tuple[int, int, int]:
        """该成员每项终值首次可见的步与它的实际周期首次偏离批前的步；可见的完工须先稳定完工。
        都不早于它的首个事实步，所以只对已走过事实步的成员才读。"""
        if op not in self._gate_cache:
            timeline = self._timeline(op)
            value, before = self._member(op)
            changed = min(
                timeline.start_keys[1] if len(timeline.start_keys) > 1 else _NEVER,
                timeline.settled if value[1] != before[1] else _NEVER,
            )
            self._gate_cache[op] = timeline.start_keys[-1], max(timeline.settled, timeline.end_keys[-1]), changed
        return self._gate_cache[op]

    def _visible(self, op: str, axis: int, k: int) -> bool:
        value, before = self._member(op)
        if value[axis] is None:
            return False
        return (
            value[axis] == before[axis]
            or self._settled(op, k)
            or (not self._untouched(op, k) and self._gates(op)[axis] <= k)
        )

    def _changed_by(self, op: str, k: int) -> bool:
        value, before = self._member(op)
        return value != before and (self._settled(op, k) or (not self._untouched(op, k) and self._gates(op)[2] <= k))

    def _axis_hit(self, group: Any, axis: int, k: int) -> bool:
        key = (group, axis, k)
        if key not in self._axis_hits:
            values = set()
            changed = False
            for member in self.deps.cycles[group]:
                if self._visible(member, axis, k):
                    values.add(self._member(member).value[axis])
                    changed = changed or self._changed_by(member, k)
            self._axis_hits[key] = changed and len(values) > 1
        return self._axis_hits[key]

    def _merged_hit(self, group: Any, k: int) -> bool:
        return self._axis_hit(group, 0, k) or self._axis_hit(group, 1, k)

    def _peer_choices(self, group: Any, owner: str, k: int) -> Iterator[Tuple[Tuple[bool, int], str]]:
        """命中项上和这道终值不同的可见成员，终值批前就已登记的优先，再按工序顺序。"""
        owner_value = self._member(owner).value
        owner_changed = self._changed_by(owner, k)
        for axis in (0, 1):
            if not (self._visible(owner, axis, k) and self._axis_hit(group, axis, k)):
                continue
            for peer in self.deps.cycles[group]:
                value, before = self._member(peer)
                if (
                    peer != owner
                    and self._visible(peer, axis, k)
                    and value[axis] != owner_value[axis]
                    and (owner_changed or self._changed_by(peer, k))
                ):
                    yield (value[axis] != before[axis], self.deps.sequences[peer]), peer

    def _adopted_projection_at(self, op: str, k: int) -> ExecutionProjection:
        state = self.states[op]
        track = state.adopted
        if k >= track.fact_steps[-1].index:
            return track.after
        rows = [step.row for step in track.steps if step.index <= k]
        plan_ref = self.before["current_tasks"][op]["plan_ref"]
        return project_adopted_rows(self.before, op, plan_ref, rows)

    def _projection_at(self, op: str, k: int) -> ExecutionProjection:
        state = self.states.get(op)
        if state is None:
            return self.deps.projected[op]
        track = state.all
        if not track.fact_steps or k < track.fact_steps[0].index:
            return self.before_projections[op]
        if k >= track.fact_steps[-1].index:
            return track.after
        rows = [step.row for step in track.steps if step.index <= k]
        return project_rows(self.before, op, rows)
