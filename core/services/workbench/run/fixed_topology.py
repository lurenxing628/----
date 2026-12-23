"""这次已受理的真实工艺关系与其上的固定端点：处置行连成的普通链或分件图（``RetentionTopology``），以及硬底固定工序沿它
求出的时窗与最早固定后道（``RetentionFixedBounds``）。保留种子复核、排产检查的固定时窗、候选整链复核与采用、试调的
先后对核对共用这一份。"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, TypeVar

Span = Tuple[datetime, datetime]
_K = TypeVar("_K")
_T = TypeVar("_T")
_SlotEntry = Tuple[datetime, Any]
_TopTwo = Tuple[Optional[_SlotEntry], Optional[_SlotEntry]]


@dataclass(frozen=True)
class TopologyBounds:
    """一道工序在批内拓扑先后约束中的两个独立端点（后道起点 ``start`` 与前道完工放行 ``finish``）。"""

    start: Optional[datetime]
    finish: Optional[datetime]
    cycle_span: Optional[Span]


def topology_bounds(
    *,
    first_actual_start: Optional[datetime],
    interval: Optional[Span],
) -> TopologyBounds:
    """由已准入的执行首开时刻与处置区间构造唯一拓扑端点；``interval`` 为空时不伪造终点或点事件。"""
    start = first_actual_start if first_actual_start is not None else (None if interval is None else interval[0])
    finish = None if interval is None else interval[1]
    return TopologyBounds(start=start, finish=finish, cycle_span=interval)


def topology_pair_problem(
    previous: TopologyBounds,
    current: TopologyBounds,
    *,
    previous_group: Any,
    current_group: Any,
) -> Optional[str]:
    """核验一对批内先后工序：同一非空合并外协组核完整周期相等，异组仅 ``previous.finish > current.start`` 判倒置。"""
    if previous_group is not None and previous_group == current_group:
        if (
            previous.cycle_span is not None
            and current.cycle_span is not None
            and previous.cycle_span != current.cycle_span
        ):
            return "merged_group_split"
        return None
    if previous.finish is not None and current.start is not None and previous.finish > current.start:
        return "precedence_violation"
    return None


def update_top_two_by_group(
    best: Optional[_T],
    second: Optional[_T],
    candidate: _T,
    *,
    is_better: Callable[[_T, _T], bool],
    group_fn: Callable[[_T], Any],
) -> Tuple[Optional[_T], Optional[_T]]:
    """维护全局最优与异组次优两槽：``group is None`` 对所有组生效，避免逐节点复制全部可达外协组字典。"""
    if best is None:
        return candidate, None
    best_group, cand_group = group_fn(best), group_fn(candidate)
    if best_group is not None and best_group == cand_group:
        return (candidate if is_better(candidate, best) else best), second
    if is_better(candidate, best):
        return candidate, (None if cand_group is None else best)
    if best_group is None:
        return best, None
    if second is None or is_better(candidate, second):
        return best, candidate
    return best, second


def select_other_group(
    pair: Tuple[Optional[_T], Optional[_T]],
    group: Any,
    *,
    group_fn: Callable[[_T], Any],
) -> Optional[_T]:
    """从两槽中取与当前 ``group`` 不同组（或无组）的最优项。"""
    best, second = pair
    if best is not None and group is not None and group_fn(best) == group:
        return second
    return best


def reachable_top_two(
    order: Sequence[_K],
    neighbors: Mapping[_K, Iterable[_K]],
    own: Mapping[_K, _T],
    *,
    is_better: Callable[[_T, _T], bool],
    group_fn: Callable[[_T], Any],
) -> Dict[_K, Tuple[Optional[_T], Optional[_T]]]:
    """沿 ``order`` 走一遍：每个节点经 ``neighbors`` 可达（可穿过无自身端点的节点）的最优与异组次优两槽，不含自身。"""
    strict: Dict[_K, Tuple[Optional[_T], Optional[_T]]] = {}
    through: Dict[_K, Tuple[Optional[_T], Optional[_T]]] = {}
    for node in order:
        best: Optional[_T] = None
        second: Optional[_T] = None
        for other in neighbors[node]:
            for entry in through[other]:
                if entry is not None:
                    best, second = update_top_two_by_group(
                        best,
                        second,
                        entry,
                        is_better=is_better,
                        group_fn=group_fn,
                    )
        strict[node] = (best, second)
        endpoint = own.get(node)
        if endpoint is not None:
            best, second = update_top_two_by_group(
                best,
                second,
                endpoint,
                is_better=is_better,
                group_fn=group_fn,
            )
        through[node] = (best, second)
    return strict


def _slot_group(entry: _SlotEntry) -> Any:
    return entry[1]


def _later_slot(a: _SlotEntry, b: _SlotEntry) -> bool:
    return a[0] > b[0]


def _other_group_time(pair: _TopTwo, group: Any) -> Optional[datetime]:
    entry = select_other_group(pair, group, group_fn=_slot_group)
    return None if entry is None else entry[0]


@dataclass(frozen=True)
class RetentionTopology:
    """这次已受理的真实工艺关系：处置行 ``predecessor_refs`` 连成的普通链或分件图（同件前序、共同工序汇合与再分流）。

    ``order`` 是前道总排在后道之前的拓扑顺序；``group_by_op_id`` 只收有合并外协组的工序，``ops_by_group`` 是各组成员
    （组身份含批次、外协组与分件）。固定时窗、底盘保留的释放传播与链路复核共用这一份。"""

    order: Tuple[int, ...]
    predecessor_ids_by_op_id: Mapping[int, Tuple[int, ...]]
    successor_ids_by_op_id: Mapping[int, Tuple[int, ...]]
    group_by_op_id: Mapping[int, Any]
    ops_by_group: Mapping[Any, FrozenSet[int]]


def build_retention_topology(
    dispositions: Sequence[Mapping[str, Any]],
    *,
    groups: Mapping[int, Any],
) -> RetentionTopology:
    """``dispositions`` 是这次受理的全部处置行（每道所选工序一行，前道同批且序号更小），``groups`` 是各工序的合并外协组
    身份（``input_external.execution_groups``）。"""
    rows = sorted(dispositions, key=lambda row: (row["batch_id"], row["sequence"], row["op_id"]))
    op_id_by_ref = {row["operation_ref"]: row["op_id"] for row in rows}
    predecessors = {row["op_id"]: tuple(op_id_by_ref[ref] for ref in row["predecessor_refs"]) for row in rows}
    successors: Dict[int, List[int]] = {op_id: [] for op_id in predecessors}
    for op_id, preds in predecessors.items():
        for pred in preds:
            successors[pred].append(op_id)
    group_by_op = {op_id: group for op_id, group in groups.items() if group is not None}
    members: Dict[Any, Set[int]] = defaultdict(set)
    for op_id, group in group_by_op.items():
        members[group].add(op_id)
    return RetentionTopology(
        order=tuple(predecessors),
        predecessor_ids_by_op_id=predecessors,
        successor_ids_by_op_id={op_id: tuple(items) for op_id, items in successors.items()},
        group_by_op_id=group_by_op,
        ops_by_group={group: frozenset(ids) for group, ids in members.items()},
    )


@dataclass(frozen=True)
class FixedSuccessorBound:
    """某道工序沿工艺关系可达的最早异组固定后道起点及其来源身份。"""

    start: datetime
    op_id: int
    basis: str
    group: Any


def _earlier_successor(a: FixedSuccessorBound, b: FixedSuccessorBound) -> bool:
    return (a.start, a.op_id) < (b.start, b.op_id)


def _successor_group(entry: FixedSuccessorBound) -> Any:
    return entry.group


@dataclass(frozen=True)
class RetentionFixedBounds:
    """硬底沿已受理工艺关系的固定端点：每道工序可达固定前道的完工最晚两槽、可达固定后道的首开最早两槽（``fixed_window``
    取异组的一槽），与最早异组固定后道的来源身份；排产检查的固定时窗、跳过硬因诊断与链路复核共用这一份单次构建产物。"""

    latest_finish_by_op_id: Mapping[int, _TopTwo]
    earliest_start_by_op_id: Mapping[int, _TopTwo]
    earliest_successor_by_op: Mapping[int, FixedSuccessorBound]

    def fixed_window(self, op_id: int, *, group: Any) -> Tuple[Optional[datetime], Optional[datetime]]:
        """返回 ``(release_at, finish_by)``：可达前道异组最晚有效完工，与可达后道异组最早有效首开。"""
        return (
            _other_group_time(self.latest_finish_by_op_id[op_id], group),
            _other_group_time(self.earliest_start_by_op_id[op_id], group),
        )


def build_retention_fixed_bounds(
    topology: RetentionTopology,
    *,
    operations: Sequence[Any],
    seed_results: Sequence[Mapping[str, Any]],
    execution_facts: Mapping[int, Any],
) -> RetentionFixedBounds:
    """硬底固定端点沿 ``topology`` 单次正反两遍：前向求可达前道最晚完工，反向一次同时产出固定后道上界与来源身份。"""
    seed_by_op = {seed["op_id"]: seed for seed in seed_results}
    finishes: Dict[int, _SlotEntry] = {}
    own_starts: Dict[int, FixedSuccessorBound] = {}
    for op in operations:
        seed, fact = seed_by_op.get(op.id), execution_facts.get(op.id)
        first_start = None if fact is None else fact.first_actual_start
        group = topology.group_by_op_id.get(op.id)
        if seed is not None:
            # 种子的完工端点是它的保留终点，起点端点以已开工的首次实开为准（``topology_bounds`` 同一口径）。
            finishes[op.id] = (seed["end_time"], group)
            start, basis = (seed["start_time"], seed["seed_source"]) if first_start is None else (first_start, "actual")
            own_starts[op.id] = FixedSuccessorBound(start=start, op_id=op.id, basis=basis, group=group)
        elif first_start is not None:
            own_starts[op.id] = FixedSuccessorBound(start=first_start, op_id=op.id, basis="actual", group=group)

    latest_finishes = reachable_top_two(
        topology.order,
        topology.predecessor_ids_by_op_id,
        finishes,
        is_better=_later_slot,
        group_fn=_slot_group,
    )
    if own_starts:
        reachable_succs = reachable_top_two(
            topology.order[::-1],
            topology.successor_ids_by_op_id,
            own_starts,
            is_better=_earlier_successor,
            group_fn=_successor_group,
        )
        earliest_starts = {
            op_id: (
                None if first is None else (first.start, first.group),
                None if second is None else (second.start, second.group),
            )
            for op_id, (first, second) in reachable_succs.items()
        }
        earliest_successor_by_op: Dict[int, FixedSuccessorBound] = {}
        for op_id, pair in reachable_succs.items():
            bound = select_other_group(pair, topology.group_by_op_id.get(op_id), group_fn=_successor_group)
            if bound is not None:
                earliest_successor_by_op[op_id] = bound
    else:
        earliest_starts = {op_id: (None, None) for op_id in topology.order}
        earliest_successor_by_op = {}
    return RetentionFixedBounds(
        latest_finish_by_op_id=latest_finishes,
        earliest_start_by_op_id=earliest_starts,
        earliest_successor_by_op=earliest_successor_by_op,
    )
