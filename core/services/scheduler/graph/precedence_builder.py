from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Sequence

from .nx_runtime import import_networkx
from .types import OperationGraphEdge, OperationGraphNode


def build_linear_edges_by_batch(nodes: Iterable[OperationGraphNode]) -> List[OperationGraphEdge]:
    # 线性批次无分件（分件范围走 build_predecessor_edges），直接按 batch_id 分组成链。
    grouped: Dict[str, List[OperationGraphNode]] = {}

    for node in nodes:
        grouped.setdefault(node.batch_id, []).append(node)

    edges: List[OperationGraphEdge] = []
    for batch_nodes in grouped.values():
        ordered = sorted(batch_nodes, key=lambda item: (item.seq, item.op_code, item.node_id))
        for prev_node, next_node in zip(ordered, ordered[1:]):
            edges.append(OperationGraphEdge(prev_node.node_id, next_node.node_id))

    return edges


def build_predecessor_edges(
    nodes: Iterable[OperationGraphNode], predecessors: Mapping[int, Sequence[int]],
) -> List[OperationGraphEdge]:
    # 分件前道边来自分件准入（facts/piece_scope.py 按工序顺序逐段连接，只从前道连向后道），端点均在本次图里。
    node_id_by_op_id = {node.op_id: node.node_id for node in nodes}
    return [
        OperationGraphEdge(node_id_by_op_id[previous], node_id_by_op_id[op_id])
        for op_id, previous_ids in predecessors.items()
        for previous in previous_ids
    ]


def build_precedence_graph(
    nodes: Iterable[OperationGraphNode],
    edges: Iterable[OperationGraphEdge],
) -> Any:
    # 节点编号取自工序主键（make_operation_node_id），边只由上面两个构造函数从这批节点连出，端点必在节点集里。
    graph = import_networkx().DiGraph()
    for node in nodes:
        graph.add_node(node.node_id, **_node_attrs(node))
    graph.add_edges_from((edge.from_node_id, edge.to_node_id) for edge in edges)
    return graph


def _node_attrs(node: OperationGraphNode) -> Dict[str, Any]:
    return {
        "batch_id": node.batch_id,
        "op_code": node.op_code,
        "seq": node.seq,
        "duration_minutes": node.duration_minutes,
        "machine_id": node.machine_id,
        "candidate_machine_ids": node.candidate_machine_ids,
        "external_group_key": node.external_group_key,
    }


__all__ = [
    "build_linear_edges_by_batch",
    "build_precedence_graph",
    "build_predecessor_edges",
]
