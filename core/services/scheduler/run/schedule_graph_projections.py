"""Build the graph projections owned by one search preparation."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set

from core.services.scheduler.graph.types import GraphAnalysisSummary, OperationGraphEdge, OperationGraphNode

from .schedule_graph_dispatch_context import build_graph_ready_context, schedule_input_op_id_sets
from .schedule_graph_resource_matching_context import build_graph_resource_matching_projection
from .schedule_input_contracts import SolverInput


@dataclass(frozen=True)
class GraphDispatchProjections:
    ready_context: Optional[Dict[str, Any]]
    # A piece graph has its own dispatch semantics and does not run the ordinary bipartite matching.
    resource_matching_public: Optional[Dict[str, Any]]
    resource_matching_diagnostics: Optional[Dict[str, Any]]


def schedulable_node_metrics(
    nodes: List[OperationGraphNode],
    node_metrics: Dict[str, Dict[str, Any]],
    schedulable_op_ids: Set[int],
) -> Dict[int, Dict[str, Any]]:
    """The full graph metrics of the operations this run schedules, by operation ID, in node order.

    The improve run's graph features (``prepare_shared_graph_features``) read them from the ready context.
    """
    return {node.op_id: node_metrics[node.node_id] for node in nodes if node.op_id in schedulable_op_ids}


def build_graph_dispatch_projections(
    schedule_input: SolverInput,
    *,
    mode: str,
    piece_scope: bool,
    nodes: List[OperationGraphNode],
    edges: List[OperationGraphEdge],
    summary: GraphAnalysisSummary,
) -> GraphDispatchProjections:
    """``on`` builds the ready context over the full metrics; ``report`` only reports the analysis."""
    op_id_sets = schedule_input_op_id_sets(schedule_input)
    ready = (
        build_graph_ready_context(
            nodes=nodes, edges=edges, piece_scope=piece_scope, op_id_sets=op_id_sets,
            node_metrics_by_op_id=schedulable_node_metrics(nodes, summary.node_metrics, op_id_sets[0]),
        )
        if mode == "on"
        else None
    )
    if piece_scope:
        return GraphDispatchProjections(ready, None, None)
    resource_public, resource_diagnostics = build_graph_resource_matching_projection(
        nodes=nodes,
        edges=edges,
        graph_ready_context=ready,
        op_id_sets=op_id_sets,
    )
    return GraphDispatchProjections(ready, resource_public, resource_diagnostics)
