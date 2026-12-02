from __future__ import annotations

from dataclasses import dataclass
from itertools import groupby
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Dict, FrozenSet, List, Mapping, Optional, Set, Tuple

from core.errors import ValidationError

from .sgs_priority_keys import ValidatedGraphPriorityKeys
from .sgs_scoring import collect_batch_head_candidates

if TYPE_CHECKING:
    from core.algorithm_contracts.types import OpForScheduleAlgo


@dataclass(frozen=True)
class PreparedGraphReadyTopology:
    """Decode-independent graph facts compiled once per preparation; progress and keys belong to each decode.

    ``schedulable_ids`` excludes seeded operations; ``fixed_ids`` holds the frozen and seeded ones.
    """

    schedulable_ids: FrozenSet[int]
    fixed_ids: FrozenSet[int]
    predecessors: Mapping[int, FrozenSet[int]]
    successors: Mapping[int, FrozenSet[int]]
    sort_keys: Mapping[int, Tuple[int, int, int]]
    initial_remaining_counts: Mapping[int, int]
    initial_ready: FrozenSet[int]


def prepare_graph_ready_topology(context: Dict[str, Any]) -> PreparedGraphReadyTopology:
    """Freeze the run's graph facts once for the decodes that share them.

    ``build_graph_ready_context`` built ``context`` in this run from the same operations: the schedulable set is
    exactly the operations to schedule, disjoint from the fixed set, and every link names a graph node.
    """
    schedulable_ids = frozenset(context["schedulable_op_ids"])
    predecessors = {op_id: frozenset(ids) for op_id, ids in context["predecessor_op_ids_by_op_id"].items()}
    successors = {op_id: frozenset(ids) for op_id, ids in context["successor_op_ids_by_op_id"].items()}
    initial_remaining_counts = {
        op_id: sum(1 for predecessor_id in predecessors[op_id] if predecessor_id in schedulable_ids)
        for op_id in sorted(schedulable_ids)
    }
    initial_ready = frozenset(
        op_id for op_id, count in initial_remaining_counts.items() if count == 0
    )
    return PreparedGraphReadyTopology(
        schedulable_ids, frozenset(context["fixed_op_ids"]),
        MappingProxyType(predecessors),
        MappingProxyType(successors),
        MappingProxyType(context["sort_key_by_op_id"]),
        MappingProxyType(initial_remaining_counts),
        initial_ready,
    )


def prepare_graph_ready_state(
    topology: PreparedGraphReadyTopology,
    context: Dict[str, Any],
    *,
    ops_by_batch: Dict[str, List[OpForScheduleAlgo]],
    skip_initial_frontier: bool,
) -> Dict[str, Any]:
    """Independent progress for one decode over the compiled topology; the request supplies its keys."""
    op_by_id: Dict[int, Tuple[str, OpForScheduleAlgo]] = {
        op.id: (batch_id, op) for batch_id, operations in ops_by_batch.items() for op in operations
    }
    fixed_op_ids = set(topology.fixed_ids)
    if skip_initial_frontier:
        remaining_predecessor_count_by_op_id: Dict[int, int] = {}
        ready_op_ids: Set[int] = set()
    else:
        remaining_predecessor_count_by_op_id = dict(topology.initial_remaining_counts)
        ready_op_ids = set(topology.initial_ready)
    score_enabled = context["score_enabled"]
    return {
        "op_by_id": op_by_id,
        "completed_or_fixed_op_ids": fixed_op_ids,
        # completed_or_fixed_op_ids 会随本趟排产成功不断并入新完成工序；
        # input_fixed_op_ids 是"输入即固定"（冻结窗/执行报工 seed）的快照，供失败阻塞
        # 传播区分"撞到已报工的固定后继（现场乱序报工，按批降级）"和
        # "撞到本趟已完成工序（内部不变量破坏，fail-loud）"（审计 A02）。
        "input_fixed_op_ids": topology.fixed_ids,
        "blocked_op_ids": set(),
        "predecessor_op_ids_by_op_id": topology.predecessors,
        "successor_op_ids_by_op_id": topology.successors,
        "sort_key_by_op_id": topology.sort_keys,
        "remaining_predecessor_count_by_op_id": remaining_predecessor_count_by_op_id,
        "ready_op_ids": ready_op_ids,
        "score_enabled": score_enabled,
        "graph_priority_key_by_op_id": context["graph_priority_key_by_op_id"] if score_enabled else {},
    }


def graph_priority_key_map(keys: Dict[int, Tuple[float, ...]]) -> ValidatedGraphPriorityKeys:
    """Freeze one producer's graph priority keys with their static order and weak-order classes."""
    order = tuple(sorted(keys, key=lambda op_id: (keys[op_id], op_id)))
    preorder = tuple(tuple(group) for _key, group in groupby(order, key=keys.__getitem__))
    return ValidatedGraphPriorityKeys(keys, order=order, preorder=preorder)


def collect_ready_candidates(
    *,
    graph_state: Optional[Dict[str, Any]],
    batch_ids: List[str],
    ops_by_batch: Dict[str, List[OpForScheduleAlgo]],
    next_idx: Dict[str, int],
    blocked_batches: set,
) -> List[Tuple[str, OpForScheduleAlgo]]:
    if graph_state is None:
        return collect_batch_head_candidates(
            batch_ids_in_order=batch_ids,
            ops_by_batch=ops_by_batch,
            next_idx=next_idx,
            blocked_batches=blocked_batches,
        )
    ready_op_ids: List[int] = []
    for op_id in graph_state["ready_op_ids"]:
        if op_id in graph_state["completed_or_fixed_op_ids"] or op_id in graph_state["blocked_op_ids"]:
            continue
        batch_id, _op = graph_state["op_by_id"][op_id]
        if batch_id in blocked_batches:
            continue
        ready_op_ids.append(op_id)
    # The pick itself is order-free (every dispatch key ends with the op_id), but scoring stops at the
    # first candidate that raises, so the sort keeps *which* invalid operation surfaces deterministic.
    # Measured at 0.2% of a 300-operation graph decode; keyed on the map's own lookup, no lambda.
    if len(ready_op_ids) > 1:
        ready_op_ids.sort(key=graph_state["sort_key_by_op_id"].__getitem__)
    return [graph_state["op_by_id"][op_id] for op_id in ready_op_ids]


def ensure_graph_ready_complete(
    *, graph_state: Dict[str, Any], ops_by_batch: Dict[str, List[OpForScheduleAlgo]], blocked_batches: set,
) -> None:
    expected = set(graph_state["op_by_id"])
    finished = graph_state["completed_or_fixed_op_ids"]
    blocked = set(graph_state["blocked_op_ids"])
    for batch_id in blocked_batches:
        blocked.update(op.id for op in ops_by_batch.get(batch_id, []))
    if expected.issubset(finished.union(blocked)):
        return
    remaining = sorted(expected.difference(finished).difference(blocked))
    raise ValidationError(f"图 ready 队列没有可排工序，但仍有未完成工序：{remaining}", field="graph_ready_context")


def mark_graph_operation_completed(graph_state: Dict[str, Any], op_id: int) -> None:
    completed_or_fixed = graph_state["completed_or_fixed_op_ids"]
    completed_or_fixed.add(op_id)
    graph_state["ready_op_ids"].discard(op_id)
    for successor_id in graph_state["successor_op_ids_by_op_id"][op_id]:
        if successor_id not in graph_state["op_by_id"]:
            continue
        if successor_id in completed_or_fixed or successor_id in graph_state["blocked_op_ids"]:
            continue
        remaining = graph_state["remaining_predecessor_count_by_op_id"][successor_id] - 1
        graph_state["remaining_predecessor_count_by_op_id"][successor_id] = remaining
        if remaining == 0:
            graph_state["ready_op_ids"].add(successor_id)
