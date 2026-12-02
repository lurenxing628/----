from __future__ import annotations

from typing import Any, Dict, List, Set, Tuple

from core.services.scheduler.graph.types import OperationGraphEdge, OperationGraphNode

from .schedule_input_contracts import SolverInput

_GRAPH_INPUT_SCOPE = "all_algo_ops_with_frozen_markers"


def graph_input_scope(
    schedule_input: SolverInput, *, nodes: List[OperationGraphNode],
) -> Dict[str, Any]:
    return {
        "input_scope": _GRAPH_INPUT_SCOPE,
        "total_algo_op_count": len(schedule_input.algo_ops),
        "reschedulable_unfrozen_op_count": len(schedule_input.to_schedule),
        "frozen_node_count": sum(1 for node in nodes if node.is_frozen),
        "seed_result_count": len(schedule_input.seeds.seed_results),
    }


def schedule_input_op_id_sets(schedule_input: SolverInput) -> Tuple[Set[int], Set[int]]:
    """(schedulable, fixed): fixed operations are the frozen ones plus every seeded one."""
    schedulable_op_ids = {op.id for op in schedule_input.to_schedule}
    seed_op_ids = {seed["op_id"] for seed in schedule_input.seeds.seed_results}
    return schedulable_op_ids, schedule_input.seeds.frozen_op_ids | seed_op_ids


def sort_key_by_op_id(nodes: List[OperationGraphNode], *, schedulable_op_ids: Set[int]) -> Dict[int, Tuple[int, int, int]]:
    batch_order: Dict[str, int] = {}
    for node in sorted(nodes, key=lambda item: (item.batch_id, item.seq, item.op_code, item.node_id)):
        batch_order.setdefault(node.batch_id, len(batch_order))
    sort_keys: Dict[int, Tuple[int, int, int]] = {}
    for node in nodes:
        op_id = node.op_id
        if op_id in schedulable_op_ids:
            sort_keys[op_id] = (batch_order[node.batch_id], node.seq, op_id)
    return sort_keys


def build_predecessor_successor_maps(
    nodes: List[OperationGraphNode], edges: List[OperationGraphEdge],
) -> Tuple[Dict[int, Set[int]], Dict[int, Set[int]]]:
    # 边由同一批节点构造（线性链或分件图），两端节点编号必在本次节点里。
    op_id_by_node_id = {node.node_id: node.op_id for node in nodes}
    predecessors: Dict[int, Set[int]] = {op_id: set() for op_id in op_id_by_node_id.values()}
    successors: Dict[int, Set[int]] = {op_id: set() for op_id in op_id_by_node_id.values()}
    for edge in edges:
        from_op_id = op_id_by_node_id[edge.from_node_id]
        to_op_id = op_id_by_node_id[edge.to_node_id]
        predecessors[to_op_id].add(from_op_id)
        successors[from_op_id].add(to_op_id)
    return predecessors, successors


def build_graph_ready_context(
    *,
    nodes: List[OperationGraphNode],
    edges: List[OperationGraphEdge],
    piece_scope: bool,
    op_id_sets: Tuple[Set[int], Set[int]],
    node_metrics_by_op_id: Dict[int, Dict[str, Any]],
) -> Dict[str, Any]:
    schedulable_op_ids, fixed_op_ids = op_id_sets
    predecessor_map, successor_map = build_predecessor_successor_maps(nodes, edges)
    context: Dict[str, Any] = {
        "schedulable_op_ids": schedulable_op_ids,
        "fixed_op_ids": fixed_op_ids,
        "predecessor_op_ids_by_op_id": predecessor_map,
        "successor_op_ids_by_op_id": successor_map,
        "sort_key_by_op_id": sort_key_by_op_id(nodes, schedulable_op_ids=schedulable_op_ids),
        "node_metrics_by_op_id": node_metrics_by_op_id,
    }
    if piece_scope:
        # Only a piece graph carries piece_scope (dispatch/sgs.py, schedule_shared_optimizer.py).
        context["piece_scope"] = True
    return context
