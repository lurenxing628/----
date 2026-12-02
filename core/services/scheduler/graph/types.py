from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class OperationGraphNode:
    node_id: str
    op_id: int
    batch_id: str
    op_code: str
    seq: int
    duration_minutes: int
    source: str = "internal"
    is_frozen: bool = False
    machine_id: Optional[str] = None
    candidate_machine_ids: Tuple[str, ...] = field(default_factory=tuple)
    external_group_key: Optional[Tuple[str, ...]] = None


@dataclass(frozen=True)
class OperationGraphEdge:
    from_node_id: str
    to_node_id: str


@dataclass
class GraphWarning:
    code: str
    message: str
    data: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GraphAnalysisSummary:
    """One analysis of a directed acyclic graph: linear chains and admitted piece edges only run forward."""

    node_count: int
    edge_count: int
    topological_order: List[str]
    critical_path: List[str]
    critical_path_minutes: int
    node_metrics: Dict[str, Dict[str, Any]]
    warnings: List[GraphWarning]


__all__ = [
    "GraphAnalysisSummary",
    "GraphWarning",
    "OperationGraphEdge",
    "OperationGraphNode",
]
