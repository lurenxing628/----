from __future__ import annotations

from typing import Any, List

from .metrics import node_sort_key
from .types import GraphWarning


def find_isolated_nodes(graph: Any) -> List[str]:
    return sorted(
        (
            node_id
            for node_id in graph.nodes
            if graph.in_degree(node_id) == 0 and graph.out_degree(node_id) == 0
        ),
        key=lambda item: node_sort_key(graph, item),
    )


def collect_graph_warnings(graph: Any) -> List[GraphWarning]:
    warnings: List[GraphWarning] = []

    for node_id in find_isolated_nodes(graph):
        data = graph.nodes[node_id]
        op_code = data["op_code"]
        warnings.append(
            GraphWarning(
                code="ISOLATED_OPERATION",
                message=f"发现孤立工序：{op_code}",
                data={
                    "node_id": node_id,
                    "op_code": op_code,
                    "batch_id": data["batch_id"],
                    "seq": data["seq"],
                },
            )
        )
    return warnings


__all__ = ["collect_graph_warnings"]
