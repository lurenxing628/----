"""Checks one prepared report batch over its compact revision steps and raises its one public rejection.

一步修订（表单的登记、补齐、更正，及只改了一行的文件）直接核对终态投影：超报、结案工序改完仍要完整、
合并外协对不上、前后道冲突与采用依据变化。

多步校验仅承接 XLSX 新增与不覆盖已填值的稀疏补齐，不核对采用依据和结案完整性，依据是跨层守卫链：
重排边界 ``ensure_ledger_execution_schedulable``（``execution_ledger_guard``）只让台账完工、必填项全满的工序跨版本
沿用为排程种子，未勾选的同口径工序由预检阻断，所以当前正式计划采用的更早计划下的报工必已完工、必填项全满；
准入阶段已完工工序拒绝新增，稀疏补齐只填空项，完工工序没有空缺的必填项、补齐不出事实步；结案工序锁定数量、
实际起止与实际设备人员（均见 ``production_report_prepare``）。于是多步不会改变已采用的依据，也不会让结案工序变得
不完整；``check_adopted`` 只在一步修订里计算，撤销另按同一口径核对。同样因为只增不改，数量、最早开工与稳定完工
在步序上单调。多步时先按终态找出超报工序、对不上的合并外协组和前后道时间冲突的批次，都没有就放行；否则只在
这些命中上二分出最早成立的修订步，按这一步的工序依次报超报、合并外协对不上或前后道冲突。
“稳定完工”指工序从某一步起直到本批最后一步都保持台账完工时的最晚实际完工；中途完工又被新单打开的不算。
"""

from bisect import bisect_right
from datetime import datetime
from typing import Any, Dict, FrozenSet, Iterator, List, NamedTuple, Optional, Sequence, Set, Tuple

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_execution import ExecutionProjection
from core.models.workbench_execution_input import required_report_fields
from core.services.execution.ledger_reader import (
    ExecutionLedgerReader,
    ExecutionLedgerReadScope,
    project_loaded_operation,
)
from core.services.execution.projection import actual_period, classify_execution_state
from core.services.execution.totals import quantity_exceeds
from core.services.workbench.facts.plan_closeout import batch_execution_complete
from core.shared.local_datetime import us_to_datetime

from .production_report_dependencies import ReportDependencies
from .production_report_validation import (
    Period,
    execution_conflict_details,
    execution_conflicts,
    merged_cycle_error,
    quantity_exceeded,
    single_merged_cycle_error,
    validate_projection_change,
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


class OperationState(NamedTuple):
    """An operation's terminal projections; ``existing_after`` applies only revisions of pre-batch reports,
    ``existing_facts`` are those revisions' fact steps in step order."""

    after: ExecutionProjection
    existing_after: ExecutionProjection
    existing_facts: Tuple[BatchStep, ...]
    check_adopted: bool
    check_conflicts: bool
    plan_protected: bool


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
        return classify_execution_state(
            has_reports=True, target_quantity=target, known_completed_quantity=self.known,
            unknown_record_count=self.unknown, records_complete=self.incomplete == 0,
            any_actual_end=self.max_end is not None) == "complete"


class _Timeline:
    """One operation's prefix states at its fact steps: change points of the earliest start and latest end,
    the first over-quantity step and the step its stable completion starts at."""

    def __init__(self, tally: _Tally, history: Dict[str, List[Dict[str, Any]]], target: Optional[int],
                 fact_steps: Sequence[BatchStep]):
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


def _inherited(tops: Dict[str, Tuple[_Top, _Top, _Top]], predecessors: Sequence[str]) -> Tuple[_Top, _Top, _Top]:
    """已算过的前道各自的三组最晚完工合成这一道的；只有一道前道时直接沿用它的。"""
    known = [tops[predecessor] for predecessor in predecessors if predecessor in tops]
    if not known:
        return (), (), ()
    every, changed, existing = known[0]
    for other_every, other_changed, other_existing in known[1:]:
        every, changed = _merge(every, other_every), _merge(changed, other_changed)
        existing = _merge(existing, other_existing)
    return every, changed, existing


def _later(top: _Top, group: Any, than: Optional[datetime]) -> bool:
    """排除同组后最晚的完工时刻是否晚于 ``than``。"""
    latest = next((when for when, key in top if key != group), None)
    return latest is not None and than is not None and latest > than


class ReportBatchCheck:
    """Validates a prepared batch once all rows are admitted; raises the first causing step's rejection."""

    def __init__(self, *, ledger: ExecutionLedgerReader, ledger_scope: ExecutionLedgerReadScope,
                 before: Dict[str, Any], before_projections: Dict[str, ExecutionProjection],
                 parsed_times: Dict[str, datetime], closed_out: FrozenSet[str], dependencies: ReportDependencies,
                 task_map: Dict[str, Any], steps: Sequence[BatchStep],
                 steps_by_op: Dict[str, List[BatchStep]], states: Dict[str, OperationState]):
        self.ledger, self.ledger_scope, self.before = ledger, ledger_scope, before
        self.before_projections, self.parsed_times, self.closed_out = before_projections, parsed_times, closed_out
        self.deps, self.task_map, self.steps, self.states = dependencies, task_map, steps, states
        self.steps_by_op = steps_by_op

    def run(self) -> None:
        if len(self.steps) == 1:
            self._check_single(self.steps[0])
            return
        self._prepare_multi()
        size = len(self.steps)
        direct = [op for op, state in self.states.items() if quantity_exceeded(state.after) is not None]
        groups = dict.fromkeys(self.deps.merged[op] for op in self.entry_steps if op in self.deps.merged)
        hit_groups = [group for group in groups if self._merged_hit(group, size)]
        batches = dict.fromkeys(self.before["operations"][op]["batch_id"] for op in self.entry_steps)
        hit_batches = [batch_id for batch_id in batches if self._batch_hit(batch_id, size)]
        if not (direct or hit_groups or hit_batches):
            return
        low, high = 1, size
        while low < high:
            middle = (low + high) // 2
            if (any(self._over(op, middle) for op in direct)
                    or any(self._merged_hit(group, middle) for group in hit_groups)
                    or any(self._batch_hit(batch_id, middle) for batch_id in hit_batches)):
                high = middle
            else:
                low = middle + 1
        self._reject_at(self.steps[low - 1], direct, hit_groups)

    def _prepare_multi(self) -> None:
        """多步才用的步序索引：各工序的事实步与首末事实步、起核步，受正式安排保护的工序及其批前报工的末次事实步。"""
        self.fact_steps = {op: [step for step in rows if step.is_fact_step] for op, rows in self.steps_by_op.items()}
        self.first_fact = {op: rows[0].index for op, rows in self.fact_steps.items() if rows}
        self.last_fact = {op: rows[-1].index for op, rows in self.fact_steps.items() if rows}
        # 报工改了执行事实的工序都有事实步；从它的第一条事实步起核对它自己和前道的时间。
        self.entry_steps = {op: self.first_fact[op] for op, state in self.states.items() if state.check_conflicts}
        self.protected_ops = {op for op, state in self.states.items() if state.plan_protected}
        self.planned_starts = {ref: us_to_datetime(task["start_us"]) for ref, task in self.task_map.items()}
        self._timelines: Dict[Tuple[str, bool], _Timeline] = {}
        self._members: Dict[str, _Member] = {}
        self._gate_cache: Dict[str, Tuple[int, int, int]] = {}
        self._axis_hits: Dict[Tuple[Any, int, int], bool] = {}

    def _check_single(self, step: BatchStep) -> None:
        op, row_number = step.operation_ref, step.row_number
        state = self.states[op]
        self._reject_over(op, row_number)
        if op in self.closed_out and not batch_execution_complete([state.after]):
            raise WorkbenchCommandRejected("closed_out_field_locked", _CLOSED_OUT_INCOMPLETE_MSG, 409,
                                           row_number=row_number, fields=("effective_processing_hours",))
        merged = single_merged_cycle_error(self.deps, self.before["operations"][op], self.before_projections[op],
                                           state.after, correcting=step.row["action"] == "correct")
        if merged is not None:
            merged.row_number = row_number
            raise merged
        if state.check_conflicts:
            conflicts = self._conflicts(op)
            if conflicts:
                raise self._conflict_rejection(conflicts, row_number)

    def _reject_at(self, step: BatchStep, direct: List[str], hit_groups: List[Any]) -> None:
        """``step`` makes the first terminal hit hold; it involves its own operation, checked in priority order."""
        owner, row_number = step.operation_ref, step.row_number
        if owner in direct and self._over(owner, step.index):
            self._reject_over(owner, row_number)
        group = self.deps.merged.get(owner)
        if group in hit_groups and self._merged_hit(group, step.index):
            peer = self._merged_peer(group, owner, step.index)
            error = merged_cycle_error(self.deps, peer, self._period_at(peer, step.index))
            error.row_number = row_number
            raise error
        raise self._conflict_rejection(self._conflicts(owner), row_number)

    def _reject_over(self, op: str, row_number: int) -> None:
        try:
            validate_projection_change(self.states[op].after)
        except WorkbenchCommandRejected as exc:
            exc.row_number = row_number
            raise

    def _conflicts(self, op: str) -> List[Dict[str, Any]]:
        state = self.states[op]
        return execution_conflicts(self.before, self.before_projections[op], state.after, dependencies=self.deps,
                                   plans=self.task_map if state.plan_protected else {},
                                   existing_after=state.existing_after, check_adopted=state.check_adopted)

    def _conflict_rejection(self, conflicts: List[Dict[str, Any]], row_number: int) -> WorkbenchCommandRejected:
        details = execution_conflict_details(self.ledger, self.ledger_scope, self.before, conflicts)
        return WorkbenchCommandRejected("constraint_conflict", _CONFLICT_MSG, row_number=row_number,
                                        conflicts=details)

    def _timeline(self, op: str, existing: bool) -> _Timeline:
        """``existing`` 时只走批前报工的事实步；一道工序的修订全在批前报工上时，两者是同一条时间线。"""
        state = self.states[op]
        existing = existing and state.existing_after is not state.after
        key = (op, existing)
        if key not in self._timelines:
            history = self.before["reports"].get(op, {})
            tally = _Tally(required_report_fields(self.before["operations"][op]["source"]), self.parsed_times)
            for report_ref, rows in history.items():
                if report_ref not in self.before["voids"]:
                    tally.count(rows[-1]["values"], 1)
                    tally.extend(rows[-1]["values"])
            steps = state.existing_facts if existing else self.fact_steps[op]
            self._timelines[key] = _Timeline(tally, history, self.before_projections[op].target_quantity, steps)
        return self._timelines[key]

    def _settled(self, op: str, k: int) -> bool:
        """``op`` 在第 ``k`` 步时已走完全部事实步，状态就是终态投影。"""
        return k >= self.last_fact.get(op, 0)

    def _untouched(self, op: str, k: int) -> bool:
        """还有事实步没走完的 ``op`` 在第 ``k`` 步时一步事实都还没走，状态就是批前投影。"""
        return k < self.first_fact[op]

    def _over(self, op: str, k: int) -> bool:
        return self._settled(op, k) or (not self._untouched(op, k) and self._timeline(op, False).over <= k)

    def _start(self, op: str, k: int) -> Optional[datetime]:
        if self._settled(op, k):
            return actual_period(self.deps.projected[op])[0]
        if self._untouched(op, k):
            return actual_period(self.before_projections[op])[0]
        return self._timeline(op, False).start_at(k)

    def _finish(self, op: str, k: int) -> Optional[datetime]:
        if self._settled(op, k):
            return actual_period(self.deps.projected[op])[1]
        if self._untouched(op, k):
            return actual_period(self.before_projections[op])[1]
        return self._timeline(op, False).finish_at(k)

    def _existing_finish(self, op: str, k: int) -> Optional[datetime]:
        facts = self.states[op].existing_facts
        if k >= facts[-1].index:
            return actual_period(self.states[op].existing_after)[1]
        if k < facts[0].index:
            return actual_period(self.before_projections[op])[1]
        return self._timeline(op, True).finish_at(k)

    def _batch_hit(self, batch_id: str, k: int) -> bool:
        """单趟按拓扑序前推：任一工序的开工早于组外前道的完工，或组外前道的完工晚于它的正式安排开工。"""
        parents = self.deps.routes[batch_id][0]
        tops: Dict[str, Tuple[_Top, _Top, _Top]] = {}
        for node, predecessors in parents.items():
            if node not in self.deps.projected:
                continue
            group = self.deps.merged.get(node, node)
            every, changed, existing = _inherited(tops, predecessors)
            start = self._start(node, k)
            if (_later(changed, group, start)
                    or (self.entry_steps.get(node, _NEVER) <= k and _later(every, group, start))
                    or (node in self.planned_starts and _later(existing, group, self.planned_starts[node]))):
                return True
            tops[node] = self._extended(node, group, k, every, changed, existing)
        return False

    def _extended(self, node: str, group: Any, k: int, every: _Top, changed: _Top,
                  existing: _Top) -> Tuple[_Top, _Top, _Top]:
        finish = self._finish(node, k)
        if node in self.protected_ops:
            existing = _push(existing, self._existing_finish(node, k), group)
        if node in self.entry_steps:
            changed = _push(changed, finish, group)
        return _push(every, finish, group), changed, existing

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
            timeline = self._timeline(op, False)
            value, before = self._member(op)
            changed = min(timeline.start_keys[1] if len(timeline.start_keys) > 1 else _NEVER,
                          timeline.settled if value[1] != before[1] else _NEVER)
            self._gate_cache[op] = timeline.start_keys[-1], max(timeline.settled, timeline.end_keys[-1]), changed
        return self._gate_cache[op]

    def _visible(self, op: str, axis: int, k: int) -> bool:
        value, before = self._member(op)
        if value[axis] is None:
            return False
        return (value[axis] == before[axis] or self._settled(op, k)
                or (not self._untouched(op, k) and self._gates(op)[axis] <= k))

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

    def _merged_peer(self, group: Any, owner: str, k: int) -> str:
        """提示对端：命中项上和这道终值不同的可见成员，终值批前就已登记的优先，再按工序顺序。"""
        return min(self._peer_choices(group, owner, k))[1]

    def _peer_choices(self, group: Any, owner: str, k: int) -> Iterator[Tuple[Tuple[bool, int], str]]:
        owner_value = self._member(owner).value
        owner_changed = self._changed_by(owner, k)
        for axis in (0, 1):
            if not (self._visible(owner, axis, k) and self._axis_hit(group, axis, k)):
                continue
            for peer in self.deps.cycles[group]:
                value, before = self._member(peer)
                if (peer != owner and self._visible(peer, axis, k) and value[axis] != owner_value[axis]
                        and (owner_changed or self._changed_by(peer, k))):
                    yield (value[axis] != before[axis], self.deps.sequences[peer]), peer

    def _period_at(self, op: str, k: int) -> Period:
        """``op`` 截至第 ``k`` 步时的实际周期。"""
        if self.first_fact.get(op, _NEVER) > k:
            return self._member(op).before
        if self._settled(op, k):
            return self._member(op).value
        rows = [step.row for step in self.steps_by_op[op] if step.index <= k]
        return actual_period(project_rows(self.before, op, rows))
