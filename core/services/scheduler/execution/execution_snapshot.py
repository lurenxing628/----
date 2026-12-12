from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List

from .execution_fact_provider import ExecutionFact


@dataclass(frozen=True)
class ExecutionSnapshot:
    op_ids: List[int]
    op_count: int


def build_execution_snapshot(facts_by_op_id: Dict[int, ExecutionFact]) -> ExecutionSnapshot:
    """Snapshot the sorted operation ids carried by the active chassis's adapted ``ExecutionFact`` map."""
    ids = sorted(facts_by_op_id)
    return ExecutionSnapshot(
        op_ids=ids,
        op_count=len(ids),
    )


__all__ = [
    "ExecutionSnapshot",
    "build_execution_snapshot",
]
