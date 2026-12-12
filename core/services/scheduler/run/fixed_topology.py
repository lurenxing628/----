"""服务层固定工序拓扑适配器：把执行事实与卡片种子转为固定端点，沿这次已受理的真实工艺关系求时窗。

待排工序的解码时窗（``apply_fixed_windows``）、底盘保留的固定复核与释放传播共用同一份工艺关系
（``build_retention_topology``）：普通链按批内顺序，分件图同批独立分件互不牵连。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

from core.algorithm_contracts.fixed_topology import (
    ReachableFixedWindows,
    Span,
    reachable_top_two,
    select_other_group,
    tighten_fixed_window,
    topology_bounds,
)
from core.algorithm_contracts.types import OpForScheduleAlgo


def _finish_is_later(a: Tuple[datetime, Any], b: Tuple[datetime, Any]) -> bool:
    return a[0] > b[0]


def _finish_group(entry: Tuple[datetime, Any]) -> Any:
    return entry[1]


@dataclass(frozen=True)
class RetentionTopology:
    """这次已受理的真实工艺关系：处置行 ``predecessor_refs`` 连成的普通链或分件图（同件前序、共同工序汇合与再分流）。

    ``order`` 是前道总排在后道之前的拓扑顺序；``group_by_op_id`` 只收有合并外协组的工序，``ops_by_group`` 是各组成员
    （组身份含批次、外协组与分件）。待排时窗、底盘保留的固定复核与释放传播共用这一份。"""

    order: Tuple[int, ...]
    predecessor_ids_by_op_id: Mapping[int, Tuple[int, ...]]
    successor_ids_by_op_id: Mapping[int, Tuple[int, ...]]
    group_by_op_id: Mapping[int, Any]
    ops_by_group: Mapping[Any, FrozenSet[int]]


def build_retention_topology(
    dispositions: Sequence[Mapping[str, Any]], *, groups: Mapping[int, Any],
) -> RetentionTopology:
    """``dispositions`` 是这次受理的全部处置行（每道所选工序一行，前道同批且序号更小），``groups`` 是各算法工序的
    合并外协组身份（``merged_external_group_identity``）。"""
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
class RetentionFixedBounds(ReachableFixedWindows):
    """硬底沿已受理工艺关系的固定时窗（``fixed_window``：可达前道异组最晚完工、可达后道异组最早首开）、合并外协组已定
    周期与最早异组固定后道来源身份；待排工序时窗、底盘保留复核与链路诊断共用同一份单次构建产物。"""

    group_spans: Mapping[Any, Span]
    earliest_successor_by_op: Mapping[int, FixedSuccessorBound]

    def problem(self, op_id: int, interval: Span, *, group: Any) -> Optional[str]:
        """按原槽 ``interval`` 保留的工序与硬底冲突时返回 ``merged_group_split`` 或 ``precedence_violation``。"""
        if group in self.group_spans and interval != self.group_spans[group]:
            return "merged_group_split"
        release_at, finish_by = self.fixed_window(op_id, group=group)
        if (release_at is not None and release_at > interval[0]) or (finish_by is not None and interval[1] > finish_by):
            return "precedence_violation"
        return None


def build_retention_fixed_bounds(
    topology: RetentionTopology,
    *,
    operations: Sequence[Any],
    seed_results: Sequence[Mapping[str, Any]],
    execution_facts: Mapping[int, Any],
) -> RetentionFixedBounds:
    """硬底固定端点沿 ``topology`` 单次正反两遍：前向求可达前道最晚完工，反向一次同时产出固定后道上界与来源身份。"""
    seed_by_op = {seed["op_id"]: seed for seed in seed_results}
    finishes: Dict[int, Tuple[datetime, Any]] = {}
    own_starts: Dict[int, FixedSuccessorBound] = {}
    group_spans: Dict[Any, Span] = {}
    for op in operations:
        seed, fact = seed_by_op.get(op.id), execution_facts.get(op.id)
        first_start = None if fact is None else fact.first_actual_start
        group = topology.group_by_op_id.get(op.id)
        if seed is not None:
            bounds = topology_bounds(
                first_actual_start=first_start, interval=(seed["start_time"], seed["end_time"]), finish_basis="",
            )
            if bounds.finish is not None:
                finishes[op.id] = (bounds.finish, group)
            if group is not None and bounds.cycle_span is not None:
                group_spans.setdefault(group, bounds.cycle_span)
            basis = "actual" if first_start is not None else seed["seed_source"]
            assert bounds.start is not None
            own_starts[op.id] = FixedSuccessorBound(start=bounds.start, op_id=op.id, basis=basis, group=group)
        elif first_start is not None:
            own_starts[op.id] = FixedSuccessorBound(start=first_start, op_id=op.id, basis="actual", group=group)

    latest_finishes = reachable_top_two(
        topology.order,
        topology.predecessor_ids_by_op_id,
        finishes,
        is_better=_finish_is_later,
        group_fn=_finish_group,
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
        group_spans=group_spans,
        earliest_successor_by_op=earliest_successor_by_op,
    )


def apply_fixed_windows(
    *,
    topology: RetentionTopology,
    algo_ops: List[OpForScheduleAlgo],
    to_schedule: List[OpForScheduleAlgo],
    fixed_bounds: RetentionFixedBounds,
) -> Tuple[List[OpForScheduleAlgo], List[OpForScheduleAlgo]]:
    """按本卡最终确定的固定边界 ``fixed_bounds`` 沿 ``topology`` 为待排工序生成带固定前后道时窗的不可变副本（与工序
    已带时窗取更紧交集，不原地修改共享对象）。"""
    updated: Dict[int, OpForScheduleAlgo] = {}
    for op in to_schedule:
        release_at, finish_by = tighten_fixed_window(
            op, *fixed_bounds.fixed_window(op.id, group=topology.group_by_op_id.get(op.id)),
        )
        if release_at != op.fixed_release_at or finish_by != op.fixed_finish_by:
            updated[op.id] = replace(op, fixed_release_at=release_at, fixed_finish_by=finish_by)
    if not updated:
        return algo_ops, to_schedule
    return [updated.get(op.id, op) for op in algo_ops], [updated.get(op.id, op) for op in to_schedule]


__all__ = [
    "FixedSuccessorBound",
    "RetentionFixedBounds",
    "RetentionTopology",
    "apply_fixed_windows",
    "build_retention_fixed_bounds",
    "build_retention_topology",
]
