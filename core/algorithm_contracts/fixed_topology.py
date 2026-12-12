"""固定工序拓扑先后约束的时窗原语（算法与服务层共同消费）。

有工艺关系（普通链或分件图）时沿它求可达固定端点（``ReachableFixedWindows``）；只有批内序号时按前后缀
（``BatchTopologyBounds``）。两者都经 ``tighten_fixed_window`` 与工序已带的时窗取更紧交集。
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Collection, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, TypeVar

from .types import OpForScheduleAlgo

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
    finish_basis: str
    cycle_span: Optional[Span]


def topology_bounds(
    *, first_actual_start: Optional[datetime], interval: Optional[Span], finish_basis: str,
) -> TopologyBounds:
    """由已准入的执行首开时刻与处置区间构造唯一拓扑端点；``interval`` 为空时不伪造终点或点事件。"""
    start = first_actual_start if first_actual_start is not None else (None if interval is None else interval[0])
    finish = None if interval is None else interval[1]
    return TopologyBounds(start=start, finish=finish, finish_basis=finish_basis, cycle_span=interval)


def topology_pair_problem(
    previous: TopologyBounds, current: TopologyBounds, *, previous_group: Any, current_group: Any,
) -> Optional[str]:
    """核验一对批内先后工序：同一非空合并外协组核完整周期相等，异组仅 ``previous.finish > current.start`` 判倒置。"""
    if previous_group is not None and previous_group == current_group:
        if previous.cycle_span is not None and current.cycle_span is not None and previous.cycle_span != current.cycle_span:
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
    pair: Tuple[Optional[_T], Optional[_T]], group: Any, *, group_fn: Callable[[_T], Any],
) -> Optional[_T]:
    """从两槽中取与当前 ``group`` 不同组（或无组）的最优项。"""
    best, second = pair
    if best is not None and group is not None and group_fn(best) == group:
        return second
    return best


def _slot_group(entry: _SlotEntry) -> Any:
    return entry[1]


def _later(a: _SlotEntry, b: _SlotEntry) -> bool:
    return a[0] > b[0]


def _earlier(a: _SlotEntry, b: _SlotEntry) -> bool:
    return a[0] < b[0]


def _other_group_time(pair: _TopTwo, group: Any) -> Optional[datetime]:
    entry = select_other_group(pair, group, group_fn=_slot_group)
    return None if entry is None else entry[0]


def tighten_fixed_window(
    op: OpForScheduleAlgo, release_at: Optional[datetime], finish_by: Optional[datetime],
) -> Tuple[Optional[datetime], Optional[datetime]]:
    """拓扑固定时窗与工序已带的 ``fixed_release_at``/``fixed_finish_by`` 取更紧交集：放行取较晚，完工上限取较早。"""
    if op.fixed_release_at is not None and (release_at is None or op.fixed_release_at > release_at):
        release_at = op.fixed_release_at
    if op.fixed_finish_by is not None and (finish_by is None or op.fixed_finish_by < finish_by):
        finish_by = op.fixed_finish_by
    return release_at, finish_by


def topological_order(
    predecessors: Mapping[int, Collection[int]], successors: Mapping[int, Iterable[int]],
) -> Tuple[int, ...]:
    """前道总排在后道之前的确定性拓扑顺序：无前道的工序按映射次序先出，前道全部出列的后道依次追加。"""
    remaining = {op_id: len(preds) for op_id, preds in predecessors.items()}
    order = [op_id for op_id, count in remaining.items() if count == 0]
    for op_id in order:  # 边遍历边追加新就绪的后道
        for successor in successors[op_id]:
            remaining[successor] -= 1
            if remaining[successor] == 0:
                order.append(successor)
    return tuple(order)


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
                        best, second, entry, is_better=is_better, group_fn=group_fn,
                    )
        strict[node] = (best, second)
        endpoint = own.get(node)
        if endpoint is not None:
            best, second = update_top_two_by_group(
                best, second, endpoint, is_better=is_better, group_fn=group_fn,
            )
        through[node] = (best, second)
    return strict


def reachable_endpoint_pairs(
    order: Sequence[int],
    predecessors: Mapping[int, Iterable[int]],
    successors: Mapping[int, Iterable[int]],
    *,
    finishes: Mapping[int, _SlotEntry],
    starts: Mapping[int, _SlotEntry],
) -> Tuple[Dict[int, _TopTwo], Dict[int, _TopTwo]]:
    """沿真实工艺关系正反两遍，返回 ``ReachableFixedWindows`` 的两份索引：每道工序可达前道的固定完工最晚两槽与可达后道的
    固定首开最早两槽。``order`` 是前道总排在后道之前的拓扑顺序（``topological_order``）；``finishes``/``starts`` 是固定
    工序自身的 ``(时刻, 合并外协组)`` 端点。"""
    return (
        reachable_top_two(order, predecessors, finishes, is_better=_later, group_fn=_slot_group),
        reachable_top_two(order[::-1], successors, starts, is_better=_earlier, group_fn=_slot_group),
    )


@dataclass(frozen=True)
class ReachableFixedWindows:
    """每道工序沿工艺关系可达固定前道的异组最晚完工、可达固定后道的异组最早首开两槽（``reachable_endpoint_pairs``）。"""

    latest_finish_by_op_id: Mapping[int, _TopTwo]
    earliest_start_by_op_id: Mapping[int, _TopTwo]

    def fixed_window(self, op_id: int, *, group: Any) -> Tuple[Optional[datetime], Optional[datetime]]:
        """返回 ``(release_at, finish_by)``：可达前道异组最晚有效完工，与可达后道异组最早有效首开。"""
        return (
            _other_group_time(self.latest_finish_by_op_id[op_id], group),
            _other_group_time(self.earliest_start_by_op_id[op_id], group),
        )


@dataclass(frozen=True)
class BatchTopologyBounds:
    """单批固定工序按批内序号的完工前缀与首开后缀两槽索引（无工艺关系图的解码种子时窗）。"""

    finish_seqs: Tuple[int, ...]
    prefix_finishes: Tuple[_TopTwo, ...]
    start_seqs: Tuple[int, ...]
    suffix_starts: Tuple[_TopTwo, ...]

    def fixed_window(self, seq: int, *, group: Any) -> Tuple[Optional[datetime], Optional[datetime]]:
        """返回 ``(release_at, finish_by)``：严格在前异组最晚有效完工，与严格在后异组最早有效首开。"""
        pred_idx = bisect_left(self.finish_seqs, seq) - 1
        succ_idx = bisect_right(self.start_seqs, seq)
        return (
            _other_group_time(self.prefix_finishes[pred_idx], group) if pred_idx >= 0 else None,
            _other_group_time(self.suffix_starts[succ_idx], group) if succ_idx < len(self.start_seqs) else None,
        )


def _batch_topology_bounds(entries: Sequence[Tuple[int, TopologyBounds, Any]]) -> BatchTopologyBounds:
    finish_by_seq: Dict[int, List[_SlotEntry]] = defaultdict(list)
    start_by_seq: Dict[int, List[_SlotEntry]] = defaultdict(list)
    for seq, bounds, group in entries:
        if bounds.finish is not None:
            finish_by_seq[seq].append((bounds.finish, group))
        if bounds.start is not None:
            start_by_seq[seq].append((bounds.start, group))
    finish_seqs, prefix_finishes, best, second = [], [], None, None
    for seq in sorted(finish_by_seq):
        for item in finish_by_seq[seq]:
            best, second = update_top_two_by_group(best, second, item, is_better=_later, group_fn=_slot_group)
        finish_seqs.append(seq)
        prefix_finishes.append((best, second))
    start_seqs_rev, suffix_starts_rev, best, second = [], [], None, None
    for seq in sorted(start_by_seq, reverse=True):
        for item in start_by_seq[seq]:
            best, second = update_top_two_by_group(best, second, item, is_better=_earlier, group_fn=_slot_group)
        start_seqs_rev.append(seq)
        suffix_starts_rev.append((best, second))
    return BatchTopologyBounds(
        tuple(finish_seqs), tuple(prefix_finishes), tuple(reversed(start_seqs_rev)), tuple(reversed(suffix_starts_rev)),
    )


def build_batch_topology_bounds_from_entries(
    entries_by_batch: Mapping[str, Sequence[Tuple[int, TopologyBounds, Any]]],
) -> Dict[str, BatchTopologyBounds]:
    """从批内 ``(seq, bounds, group)`` 条目构建各批整批前后缀索引。"""
    return {batch_id: _batch_topology_bounds(rows) for batch_id, rows in entries_by_batch.items()}


def operation_fixed_window(
    op: OpForScheduleAlgo,
    bounds_by_batch: Mapping[str, BatchTopologyBounds],
    *,
    group: Any,
) -> Tuple[Optional[datetime], Optional[datetime]]:
    """按批内序号前后缀取工序的种子拓扑时窗，与工序已带业务端点取更紧交集，返回最终生效的 ``(release_at, finish_by)``。"""
    batch_bounds = bounds_by_batch.get(op.batch_id)
    if batch_bounds is None:
        return op.fixed_release_at, op.fixed_finish_by
    return tighten_fixed_window(op, *batch_bounds.fixed_window(op.seq, group=group))
