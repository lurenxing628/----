"""Scheduler graph analysis service orchestration.

This module must not import NetworkX at module import time.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable

from .metrics import build_node_metrics, get_critical_path, get_topological_generations
from .precedence_builder import build_precedence_graph
from .types import GraphAnalysisSummary, OperationGraphEdge, OperationGraphNode
from .validators import collect_graph_warnings


class ScheduleGraphAnalysisService:
    """工序图分析服务。"""

    def analyze_precedence(
        self, nodes: Iterable[OperationGraphNode], edges: Iterable[OperationGraphEdge], *, metrics_mode: str,
    ) -> GraphAnalysisSummary:
        """Analyze the same edges the dispatcher will consume."""
        return self._analyze_graph(build_precedence_graph(nodes, edges), metrics_mode=metrics_mode)

    def _analyze_graph(self, graph: Any, *, metrics_mode: str) -> GraphAnalysisSummary:
        # 普通线性边与分件准入边都只从前道连向后道，图在构造上无环。
        topological_generations = get_topological_generations(graph)
        topological_order = [node_id for group in topological_generations for node_id in group]
        critical_path, critical_path_minutes = get_critical_path(graph, topological_order=topological_order)
        node_metrics: Dict[str, Dict[str, Any]] = {}
        if metrics_mode == "full":
            node_metrics = build_node_metrics(
                graph,
                topological_order=topological_order,
                critical_path=critical_path,
                generation_index={
                    node_id: index
                    for index, group in enumerate(topological_generations)
                    for node_id in group
                },
            )
        return GraphAnalysisSummary(
            node_count=graph.number_of_nodes(),
            edge_count=graph.number_of_edges(),
            topological_order=topological_order,
            critical_path=critical_path,
            critical_path_minutes=critical_path_minutes,
            node_metrics=node_metrics,
            warnings=collect_graph_warnings(graph),
        )


__all__ = [
    "ScheduleGraphAnalysisService",
]
