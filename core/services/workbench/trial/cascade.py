"""Atomic single-row edit with optional downstream cascade within the same batch."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, NoReturn, Optional, Sequence, Set, Tuple, cast

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_trial import AdmittedTrialChange, reject, same_arrangement
from core.services.workbench.run.schedule_row_constraints import TrialRowFacts, successor_operation_label

from .constraints import admitted_spans, settle_trial_rows
from .topology import UnarrangedStartedNode, outside_completed_ends_for, source_predecessors_by_ref
from .validation import EditedRow, TrialValidator

_UnitKey = Tuple[str, Any]
_EMPTY_PRE_SETTLED: Mapping[str, TrialRowFacts] = MappingProxyType({})


@dataclass(frozen=True)
class ChangedRow:
    """One row touched by ``plan_edit`` with its arrangement before and after the edit."""

    row: Dict[str, Any]
    before: Dict[str, Any]
    after: Dict[str, Any]


@dataclass(frozen=True)
class EditPlan:
    """Complete result of ``plan_edit``: every active row's admitted current span, every edited row's precomputed
    facts, the changed rows to write (the dragged row's change, then its cascaded downstream changes), and
    already-settled facts of unmoved same-batch rows for reuse by ``evaluate_adjusted``. An edit leaving the dragged
    row's arrangement exactly as it is changes no row, admits no span and cascades nothing: it is not written."""

    current_spans: Dict[str, Tuple[datetime, datetime]]
    edited: Mapping[str, EditedRow]
    changed_rows: Tuple[ChangedRow, ...]
    pre_settled: Mapping[str, TrialRowFacts]


def _reject_cascade_row(row: Dict[str, Any], message: str) -> NoReturn:
    original = row["original"]
    op = original["operation"]
    label = successor_operation_label(original["batch"]["batch_id"], op["piece_id"], op["seq"], op["op_type_name"])
    reason = message.rstrip("。")
    reject(
        "cascade_blocked",
        f"{label}{reason}，不能自动顺延，本次调整没有写入。请先处理它，或不勾选“顺延后道工序”。",
        422,
    )


def _reject_unarranged_started(started_node: UnarrangedStartedNode) -> NoReturn:
    label = successor_operation_label(
        started_node.batch_id, started_node.piece_id, started_node.seq, started_node.op_type_name
    )
    reject(
        "cascade_blocked",
        f"{label}已实际开工，不能自动顺延，本次调整没有写入。请先处理它，或不勾选“顺延后道工序”。",
        422,
    )


def _topological_units(
    batch_preds: Mapping[str, Sequence[str]],
    batch_rows: Sequence[Dict[str, Any]],
    *,
    primary_group: Optional[Tuple[Any, Any, Any]],
    group_keys: Mapping[str, Optional[Tuple[Any, Any, Any]]],
) -> Tuple[
    List[_UnitKey],
    Dict[_UnitKey, List[Dict[str, Any]]],
    Dict[_UnitKey, List[str]],
    Dict[str, _UnitKey],
]:
    """Group non-primary merged external groups (active, retired and unarranged alike) into single DAG units, include
    remaining retired or unarranged batch operations as passthrough nodes, and order all units topologically along
    ``batch_preds``."""
    unit_rows: Dict[_UnitKey, List[Dict[str, Any]]] = {}
    unit_refs: Dict[_UnitKey, List[str]] = {}
    unit_of: Dict[str, _UnitKey] = {}
    unit_order: List[_UnitKey] = []
    for row in batch_rows:
        op_ref = row["operation_ref"]
        gkey = group_keys[op_ref]
        unit: _UnitKey = ("group", gkey) if gkey is not None and gkey != primary_group else ("row", op_ref)
        if unit not in unit_refs:
            unit_rows[unit] = []
            unit_refs[unit] = []
            unit_order.append(unit)
        unit_rows[unit].append(row)
        unit_refs[unit].append(op_ref)
        unit_of[op_ref] = unit
    for op_ref in batch_preds:
        if op_ref not in unit_of:
            gkey = group_keys[op_ref]
            unit = ("group", gkey) if gkey is not None and gkey != primary_group else ("unarranged", op_ref)
            if unit not in unit_refs:
                unit_refs[unit] = []
                unit_order.append(unit)
            unit_refs[unit].append(op_ref)
            unit_of[op_ref] = unit

    outgoing: Dict[_UnitKey, List[_UnitKey]] = defaultdict(list)
    indegree: Dict[_UnitKey, int] = {unit: 0 for unit in unit_order}
    seen_edges: Set[Tuple[_UnitKey, _UnitKey]] = set()
    for unit in unit_order:
        for op_ref in unit_refs[unit]:
            for pred_ref in batch_preds[op_ref]:
                pred_unit = unit_of[pred_ref]
                if pred_unit != unit and (pred_unit, unit) not in seen_edges:
                    seen_edges.add((pred_unit, unit))
                    outgoing[pred_unit].append(unit)
                    indegree[unit] += 1

    queue: deque = deque(unit for unit in unit_order if indegree[unit] == 0)
    ordered: List[_UnitKey] = []
    while queue:
        current = queue.popleft()
        ordered.append(current)
        for nxt in outgoing[current]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    return ordered, unit_rows, unit_refs, unit_of


def _later(left: Optional[datetime], right: Optional[datetime]) -> Optional[datetime]:
    """The later of two finish lower bounds; None is no bound."""
    if left is None:
        return right
    if right is None or right <= left:
        return left
    return right


def _is_pushed(
    row: Dict[str, Any],
    target_start: datetime,
    current_spans: Mapping[str, Tuple[datetime, datetime]],
    settled_rows: Mapping[str, TrialRowFacts],
    validator: TrialValidator,
) -> bool:
    """Whether ``row`` is pushed by ``target_start``: movable rows compare their scheduled span start, while
    immovable protected rows also compare their settled topology start (e.g. ``first_actual_start``)."""
    if current_spans[row["row_ref"]][0] < target_start:
        return True
    return settled_rows[row["operation_ref"]].start < target_start and validator.check_protection(row) is not None


def _batch_predecessors(
    validator: TrialValidator,
    batch_id: str,
    batch_rows: Sequence[Dict[str, Any]],
    finishes: Mapping[str, datetime],
) -> Tuple[Mapping[str, Sequence[str]], Dict[str, datetime]]:
    """The batch's direct predecessor refs by operation ref and the confirmed finishes of its operations outside the
    draft: over the whole source batch (``source_predecessors_by_ref``) once any of its operations has no row here,
    otherwise straight from the rows."""
    origin = validator.origin
    if any(origin.refs_by_op_id[op["id"]] not in finishes for op in origin.operations[batch_id]):
        batch_preds = source_predecessors_by_ref(origin, validator.source_predecessors, batch_id=batch_id)
        reported = validator.live["execution_reported"]
        return batch_preds, outside_completed_ends_for(batch_preds, reported, in_draft=finishes.keys())
    return {row["operation_ref"]: row["original"]["predecessor_operation_refs"] for row in batch_rows}, {}


class _CascadeWalk:
    """One downstream cascade over the dragged row's batch, walked once in topological unit order
    (``_topological_units``). ``out_bound`` is each operation's finish lower bound towards its successors and
    ``out_moved_bound`` the part of it a move pushed; a pushed row is re-adjusted through the single-row entry
    (``TrialValidator.adjusted``, ``earliest=True``) into ``current_spans``/``edited``/``cascaded``. The draft rows
    themselves are never touched here: ``plan_edit`` commits them only after the whole walk succeeded."""

    def __init__(self, validator, primary_row, primary_edited: EditedRow, batch_rows, started, *, current_spans, edited):
        self.validator, self.primary_row = validator, primary_row
        self.current_spans: Dict[str, Tuple[datetime, datetime]] = current_spans
        self.edited: Dict[str, EditedRow] = edited
        self.cascaded: List[ChangedRow] = []
        self.out_bound: Dict[str, Optional[datetime]] = {}
        self.out_moved_bound: Dict[str, Optional[datetime]] = {}
        self.started_by_ref = {node.operation_ref: node for node in started}
        self.group_keys: Mapping[str, Optional[Tuple[Any, Any, Any]]] = validator.source_group_keys
        self.primary_group = self.group_keys[primary_row["operation_ref"]]
        self.primary_end = primary_edited.span[1]
        self.finishes: Dict[str, datetime] = {primary_row["operation_ref"]: self.primary_end}
        other_rows = [row for row in batch_rows if row is not primary_row]
        self.settled_other: Mapping[str, TrialRowFacts] = _EMPTY_PRE_SETTLED
        if other_rows:
            # 用同一套逐行结算求未挪同批行的既有完工时刻与真实拓扑起点（只要行事实，不聚合同批边界），未移动行直接交给
            # evaluate_adjusted 复用。
            self.settled_other = settle_trial_rows(
                other_rows,
                validator.origin,
                reported=validator.live["execution_reported"],
                cycles=validator.resolved.cycles,
                standing=validator.live_work.standing_completions,
                current_spans=current_spans,
                edited=edited,
                continuation_tails=validator.resolved.continuation_tails,
                admitted_paused_ops=validator.resolved.paused_remainders.keys(),
            )
            for row in other_rows:
                self.finishes[row["operation_ref"]] = self.settled_other[row["operation_ref"]].finish
        batch_id = primary_row["original"]["batch"]["batch_id"]
        self.batch_preds, self.outside_ends = _batch_predecessors(validator, batch_id, batch_rows, self.finishes)
        self.ordered_units, self.unit_rows, self.unit_refs, self.unit_of = _topological_units(
            self.batch_preds, batch_rows, primary_group=self.primary_group, group_keys=self.group_keys
        )
        self.primary_unit = self.unit_of[primary_row["operation_ref"]]

    def run(self) -> None:
        for unit in self.ordered_units:
            incoming, moved = self._incoming(unit)
            if unit == self.primary_unit:
                # 被拖行属于合并外协组时，向组外后道输出它与同组前道下界之大者。
                end = _later(self.primary_end, incoming) if self.primary_group is not None else self.primary_end
                self._bound(self.primary_row["operation_ref"], end, end)
            elif unit[0] == "unarranged":
                self._unarranged(unit[1], incoming, moved)
            else:
                self._arranged(unit, incoming, moved)

    def _incoming(self, unit: _UnitKey) -> Tuple[Optional[datetime], Optional[datetime]]:
        """The latest finish bound, and the latest pushed one, entering ``unit`` from outside it."""
        incoming: Optional[datetime] = None
        moved: Optional[datetime] = None
        for op_ref in self.unit_refs[unit]:
            for pred_ref in self.batch_preds[op_ref]:
                if self.unit_of[pred_ref] != unit:
                    incoming = _later(incoming, self.out_bound[pred_ref])
                    moved = _later(moved, self.out_moved_bound[pred_ref])
        return incoming, moved

    def _bound(self, op_ref: str, bound: Optional[datetime], moved: Optional[datetime]) -> None:
        self.out_bound[op_ref] = bound
        self.out_moved_bound[op_ref] = moved

    def _reject_started_before(self, op_ref: str, moved: datetime) -> None:
        """A participating unarranged member that already started cannot be pushed past its actual start."""
        node = self.started_by_ref.get(op_ref)
        if node is not None and moved > node.first_actual_start:
            _reject_unarranged_started(node)

    def _unarranged(self, op_ref: str, incoming: Optional[datetime], moved: Optional[datetime]) -> None:
        if self.primary_group is not None and self.group_keys[op_ref] == self.primary_group:
            # 被拖行本身属于合并外协组时，不拿同组前道卡同组无槽首开，但不截断向组外后道传递的下界与推挤信号。
            bound = _later(self.outside_ends.get(op_ref), incoming)
            self._bound(op_ref, bound, None if moved is None else bound)
            return
        if moved is not None:
            self._reject_started_before(op_ref, moved)
        if op_ref in self.outside_ends:
            self._bound(op_ref, self.outside_ends[op_ref], None)
        else:
            self._bound(op_ref, incoming, moved)

    def _arranged(self, unit: _UnitKey, incoming: Optional[datetime], moved: Optional[datetime]) -> None:
        """A row unit, or a non-primary merged external group unit with its arranged and unarranged members."""
        if unit[0] == "group" and moved is not None:
            for op_ref in self.unit_refs[unit]:
                self._reject_started_before(op_ref, moved)
        members = self.unit_rows.get(unit)
        if members and self.primary_group is not None and len(members) == 1 and (
            self.group_keys[members[0]["operation_ref"]] == self.primary_group
        ):
            # 被拖行本身属于合并外协组时，不替用户挪同组其他成员（external_group_split 照常报），但不截断组外推挤信号。
            op_ref = members[0]["operation_ref"]
            bound = _later(self.finishes[op_ref], incoming)
            self._bound(op_ref, bound, None if moved is None else bound)
            return
        if members:
            self._push_members(unit, members, incoming, moved)
        if unit[0] == "group":
            self._group_out(unit, incoming, moved)

    def _push_members(self, unit: _UnitKey, members, incoming: Optional[datetime], moved: Optional[datetime]) -> None:
        if moved is None or not any(
            _is_pushed(row, moved, self.current_spans, self.settled_other, self.validator) for row in members
        ):
            for row in members:
                self._bound(row["operation_ref"], self.finishes[row["operation_ref"]], None)
            return
        # 合并外协组受前序推挤时取前序下界与组内最晚起点之大者，绝不把原已更晚的成员反向拉早。
        target_start = max(cast(datetime, incoming), max(self.current_spans[m["row_ref"]][0] for m in members))
        if unit[0] == "group":
            self._push_group(members, target_start, moved)
        else:
            self._apply(members[0], target_start)

    def _push_group(self, members, target_start: datetime, moved: datetime) -> None:
        reported = self.validator.live["execution_reported"]
        for row in members:
            first_start = reported[row["operation_ref"]].first_actual_start
            if first_start is not None and moved > first_start:
                protected = cast(Dict[str, Any], self.validator.check_protection(row))
                _reject_cascade_row(row, protected["message"])
        need_move: List[Dict[str, Any]] = []
        at_start: List[Dict[str, Any]] = []
        for row in members:
            current = row["current"]
            idle = current["machine_ref"] is None and current["operator_ref"] is None
            (at_start if idle and self.current_spans[row["row_ref"]][0] == target_start else need_move).append(row)
        target_span: Optional[Tuple[datetime, datetime]] = None
        for row in need_move:
            span = self._apply(row, target_start)
            if target_span is None:
                target_span = span
        for row in at_start:
            if target_span is not None and self.current_spans[row["row_ref"]] == target_span:
                self._bound(row["operation_ref"], self.finishes[row["operation_ref"]], None)
            else:
                self._apply(row, target_start)

    def _group_out(self, unit: _UnitKey, incoming: Optional[datetime], moved: Optional[datetime]) -> None:
        """The whole merged external group's finish towards the operations outside it."""
        group_out: Optional[datetime] = None
        group_moved = False
        for ref in self.unit_refs[unit]:
            group_out = _later(group_out, self.out_bound[ref] if ref in self.finishes else self.outside_ends.get(ref))
            if ref in self.finishes and self.out_moved_bound[ref] is not None:
                group_moved = True
        for ref in self.unit_refs[unit]:
            if group_moved:
                # 整组发生对齐/顺延移动时，全组成员（含原本已在目标周期的末道及无槽成员）统一向组外输出整组完工下界。
                self._bound(ref, group_out, group_out)
            elif ref in self.finishes:
                self.out_bound[ref] = group_out
            elif group_out is not None:
                self._bound(ref, group_out, None)
            else:
                self._bound(ref, incoming, moved)

    def _apply(self, row: Dict[str, Any], target_start: datetime) -> Tuple[datetime, datetime]:
        try:
            new_current, edited_row = self.validator.adjusted(
                row,
                start=target_start,
                machine_ref=row["current"]["machine_ref"],
                operator_ref=row["current"]["operator_ref"],
                earliest=True,
            )
        except WorkbenchCommandRejected as exc:
            _reject_cascade_row(row, str(exc))
        op_ref, end = row["operation_ref"], edited_row.span[1]
        self.current_spans[row["row_ref"]] = edited_row.span
        self.edited[row["row_ref"]] = edited_row
        self.finishes[op_ref] = end
        if new_current != row["current"]:
            self.cascaded.append(ChangedRow(row, row["current"], new_current))
            self._bound(op_ref, end, end)
        else:
            self._bound(op_ref, end, None)
        return edited_row.span


def _cascade(
    validator: TrialValidator,
    primary_row: Dict[str, Any],
    primary_edited: EditedRow,
    *,
    current_spans: Dict[str, Tuple[datetime, datetime]],
    edited: Dict[str, EditedRow],
) -> Tuple[Tuple[ChangedRow, ...], Mapping[str, TrialRowFacts]]:
    """The cascaded changes of the dragged row's batch and the already-settled facts of its unmoved rows; none when the
    batch has no other active row and no started unarranged member."""
    batch_id = primary_row["original"]["batch"]["batch_id"]
    batch_rows = [
        row for row in validator.row_identities.active_rows if row["original"]["batch"]["batch_id"] == batch_id
    ]
    started = [node for node in validator.unarranged_started if node.batch_id == batch_id]
    if len(batch_rows) == 1 and not started:
        return (), _EMPTY_PRE_SETTLED
    walk = _CascadeWalk(
        validator, primary_row, primary_edited, batch_rows, started, current_spans=current_spans, edited=edited
    )
    walk.run()
    return tuple(walk.cascaded), walk.settled_other


def plan_edit(
    validator: TrialValidator,
    rows: Sequence[Dict[str, Any]],
    intent: AdmittedTrialChange,
) -> EditPlan:
    """Apply ``intent`` to the dragged row and, when ``intent.cascade_downstream`` is True, push affected
    same-batch successors forward in topological order using the same predecessor-finish rules and single-row
    calendar/protection entry as validation. Rejects atomically without mutating ``rows`` on any block or error."""
    primary_row = next((item for item in rows if item["task_ref"] == intent.task_ref), None)
    if primary_row is None:
        reject("task_not_in_draft", "这条工序不属于当前试调草稿，没有调整。请回到本草稿重新选择。", 404)

    # 先核被拖行的保护并预估它的新安排，被拒时其余行一行都不解析。
    new_primary, primary_edited = validator.adjusted(
        primary_row, start=intent.start, machine_ref=intent.machine_ref, operator_ref=intent.operator_ref
    )
    # 新安排与现安排完全相同（含工时依据 operation_effort）就没有改动：不准入其余行、不顺延，调用方据此不写入。
    if primary_row["current"] == new_primary:
        return EditPlan({}, {}, (), _EMPTY_PRE_SETTLED)
    edited: Dict[str, EditedRow] = {primary_row["row_ref"]: primary_edited}
    # 其余有效行的当前区间一次准入，被拖行取它刚算出的区间（能调整的行都是有效行）；退出本次有效范围的行由核对
    # 冻结在重放前底稿（``TrialValidator._exited_row_facts``）。
    current_spans = admitted_spans(validator.row_identities.active_rows, edited=edited)
    cascaded, pre_settled = (
        _cascade(validator, primary_row, primary_edited, current_spans=current_spans, edited=edited)
        if intent.cascade_downstream and not same_arrangement(primary_row["current"], new_primary)
        else ((), _EMPTY_PRE_SETTLED)
    )
    primary_change = ChangedRow(primary_row, primary_row["current"], new_primary)
    # 全部顺延成功后再一次性提交内存行状态，任何失败都不会留下半截修改。
    primary_row["current"] = new_primary
    for item in cascaded:
        item.row["current"] = item.after
    return EditPlan(current_spans, edited, (primary_change, *cascaded), pre_settled)
