from __future__ import annotations

from typing import Any, Dict, List

from core.services.scheduler.graph.types import GraphWarning

_GRAPH_WARNING_TEXT_SAMPLE_LIMIT = 500


def is_truncated(values: List[Any], limit: int) -> bool:
    return len(values) > int(limit)


def sample_values(values: List[Any], limit: int) -> List[Any]:
    return values[: int(limit)]


def project_graph_warning(warning: GraphWarning) -> Dict[str, Any]:
    raw_message = warning.message
    message_truncated = len(raw_message) > _GRAPH_WARNING_TEXT_SAMPLE_LIMIT
    message = raw_message[:_GRAPH_WARNING_TEXT_SAMPLE_LIMIT] if message_truncated else raw_message
    return {
        "code": warning.code,
        "message": message,
        "message_length": len(raw_message),
        "message_truncated": message_truncated,
        "data": {
            "node_id": warning.data["node_id"],
            "op_code": warning.data["op_code"],
            "batch_id": warning.data["batch_id"],
            "seq": warning.data["seq"],
        },
        "warning_data_truncated": message_truncated,
    }


def graph_node_metrics_sample(
    *,
    node_metrics: Dict[str, Dict[str, Any]],
    topological_order: List[str],
    limit: int,
) -> List[Dict[str, Any]]:
    if not node_metrics:
        return []
    return [
        {
            "node_id": node_id,
            "is_on_critical_path": bool(node_metrics[node_id]["is_on_critical_path"]),
            "critical_path_rank": node_metrics[node_id]["critical_path_rank"],
            "impact_count": int(node_metrics[node_id]["impact_count"]),
            "generation_index": int(node_metrics[node_id]["generation_index"]),
            "downstream_critical_minutes": int(node_metrics[node_id]["downstream_critical_minutes"]),
        }
        for node_id in topological_order[: int(limit)]
    ]


__all__ = [
    "sample_values",
    "is_truncated",
    "graph_node_metrics_sample",
    "project_graph_warning",
]
