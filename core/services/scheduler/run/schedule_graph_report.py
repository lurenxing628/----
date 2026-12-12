from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from core.algorithm_contracts.resource_pool import ResourcePool
from core.errors import ValidationError
from core.services.scheduler.graph.analysis_service import ScheduleGraphAnalysisService
from core.services.scheduler.graph.input_adapter import build_operation_nodes_from_rows
from core.services.scheduler.graph.nx_runtime import NetworkXUnavailable
from core.services.scheduler.graph.precedence_builder import build_linear_edges_by_batch, build_predecessor_edges
from core.services.scheduler.graph.types import GraphAnalysisSummary

from .schedule_graph_dispatch_context import graph_input_scope
from .schedule_graph_projection_helpers import (
    graph_node_metrics_sample,
    is_truncated,
    project_graph_warning,
    sample_values,
)
from .schedule_graph_projections import GraphDispatchProjections, build_graph_dispatch_projections
from .schedule_input_contracts import SolverInput

_GRAPH_TOPOLOGICAL_SAMPLE_LIMIT = 20
_GRAPH_CRITICAL_PATH_SAMPLE_LIMIT = 50
_GRAPH_WARNING_SAMPLE_LIMIT = 20
_GRAPH_NODE_METRIC_SAMPLE_LIMIT = 20


@dataclass(frozen=True)
class ScheduleGraphDispatchPreparation:
    graph_analysis_public: Optional[Dict[str, Any]]
    graph_analysis_diagnostics: Optional[Dict[str, Any]]
    graph_ready_context: Optional[Any]


def _elapsed_ms(started: float) -> int:
    """The graph analysis's own wall time: ``started`` is its time.monotonic() start (not the search budget clock)."""
    return int((time.monotonic() - started) * 1000)


def prepare_schedule_graph_for_dispatch(
    schedule_input: SolverInput,
    *,
    resource_pool: ResourcePool,
) -> ScheduleGraphDispatchPreparation:
    """为本次搜索构建一次图分析、派工和资源投影。

    普通工序按批次线性连边，分件工序用分件准入给出的前道边；两者只在建边这一步不同，计时、分析和投影共用一条路。
    分件排产固定按 ``on`` 语义启用依赖图（不受 off/report 配置影响），不跑普通图的二分图资源匹配。
    ``on`` 算完整节点指标（精细计算的图特征读取），``report`` 只算基础分析。
    """
    predecessors = schedule_input.predecessors
    piece_scope = bool(predecessors)
    mode = "on" if piece_scope else schedule_input.config.graph_analysis_mode
    if mode == "off":
        return ScheduleGraphDispatchPreparation(None, None, None)
    started = time.monotonic()
    nodes = build_operation_nodes_from_rows(
        schedule_input.algo_ops,
        required_hours_by_op_id=schedule_input.required_hours_by_op_id,
        resource_pool=resource_pool,
        frozen_op_ids=schedule_input.seeds.frozen_op_ids,
    )
    edges = build_predecessor_edges(nodes, predecessors) if piece_scope else build_linear_edges_by_batch(nodes)
    scope = graph_input_scope(schedule_input, nodes=nodes)
    try:
        summary = ScheduleGraphAnalysisService().analyze_precedence(
            nodes, edges, metrics_mode="full" if mode == "on" else "basic",
        )
        projections = build_graph_dispatch_projections(
            schedule_input,
            mode=mode,
            piece_scope=piece_scope,
            nodes=nodes,
            edges=edges,
            summary=summary,
        )
    except NetworkXUnavailable as exc:
        return _networkx_unavailable_preparation(mode=mode, exc=exc, elapsed_ms=_elapsed_ms(started), scope=scope)
    public, diagnostics = _project_graph_analysis(
        mode=mode, summary=summary, projections=projections, elapsed_ms=_elapsed_ms(started), scope=scope,
    )
    return ScheduleGraphDispatchPreparation(public, diagnostics, projections.ready_context)


def _networkx_unavailable_preparation(
    *,
    mode: str,
    exc: NetworkXUnavailable,
    elapsed_ms: int,
    scope: Dict[str, Any],
) -> ScheduleGraphDispatchPreparation:
    """``on`` 依赖图参与派工，图不可用就不能排产；``report`` 只把原因写进图报告，照常排产。"""
    message = str(exc)
    if mode == "on":
        raise ValidationError(
            f"工序图增强无法启用：{message}",
            field="networkx_unavailable",
            details={"reason": "networkx_unavailable", "status": "unavailable"},
        ) from exc
    public = {
        "mode": mode,
        "status": "unavailable",
        "reason": "networkx_unavailable",
        "message": message,
        "time_cost_ms": elapsed_ms,
        **scope,
    }
    return ScheduleGraphDispatchPreparation(public, None, None)


def _project_graph_analysis(
    *,
    mode: str,
    summary: GraphAnalysisSummary,
    projections: GraphDispatchProjections,
    elapsed_ms: int,
    scope: Dict[str, Any],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    topological_order = summary.topological_order
    critical_path = summary.critical_path
    warnings = summary.warnings
    node_metrics = summary.node_metrics

    public = {
        "mode": mode,
        "status": "available",
        "node_count": summary.node_count,
        "edge_count": summary.edge_count,
        "critical_path_minutes": summary.critical_path_minutes,
        "critical_path_node_count": len(critical_path),
        "warning_count": len(warnings),
        "time_cost_ms": elapsed_ms,
        **scope,
    }
    diagnostics = {
        "topological_order_sample": sample_values(topological_order, _GRAPH_TOPOLOGICAL_SAMPLE_LIMIT),
        "topological_order_count": len(topological_order),
        "topological_order_truncated": is_truncated(topological_order, _GRAPH_TOPOLOGICAL_SAMPLE_LIMIT),
        "critical_path_sample": sample_values(critical_path, _GRAPH_CRITICAL_PATH_SAMPLE_LIMIT),
        "critical_path_count": len(critical_path),
        "critical_path_truncated": is_truncated(critical_path, _GRAPH_CRITICAL_PATH_SAMPLE_LIMIT),
        "warnings_sample": [project_graph_warning(warning) for warning in warnings[:_GRAPH_WARNING_SAMPLE_LIMIT]],
        "warning_count": len(warnings),
        "node_metrics_sample": graph_node_metrics_sample(
            node_metrics=node_metrics,
            topological_order=topological_order,
            limit=_GRAPH_NODE_METRIC_SAMPLE_LIMIT,
        ),
        "node_metrics_count": len(node_metrics),
        "node_metrics_truncated": len(node_metrics) > _GRAPH_NODE_METRIC_SAMPLE_LIMIT,
        "node_metrics_status": "available" if node_metrics else "skipped_basic_report",
    }
    if projections.resource_matching_public is not None:
        public["resource_matching"] = projections.resource_matching_public
        diagnostics["resource_matching"] = projections.resource_matching_diagnostics
    return public, diagnostics


__all__ = [
    "ScheduleGraphDispatchPreparation",
    "prepare_schedule_graph_for_dispatch",
]
