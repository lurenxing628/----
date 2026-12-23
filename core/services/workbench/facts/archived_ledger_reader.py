"""Connection-free execution ledger reader over an admitted ``ArchivedFactsCapture`` for background computation."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from core.services.execution.plan_identity import official_plan_identity
from core.services.workbench.facts.archived_capture import ArchivedFactsCapture
from core.services.workbench.facts.production_capture import latest_history


@dataclass
class ArchivedLedgerReadScope:
    """In-memory ledger read scope carrying per-run caches for computation without any SQLite connection."""

    reader: ArchivedLedgerReader
    plan: Optional[Dict[str, Any]] = None
    plan_read: bool = False
    resources: Dict[str, Any] = field(default_factory=dict)
    fact_changes: Dict[Tuple[str, str, Any, Any, Any, Any], Optional[Dict[str, Any]]] = field(default_factory=dict)


class ArchivedLedgerReader:
    """Pure in-memory counterpart of ``ExecutionLedgerReader`` for computation-time plan and resource lookups."""

    def __init__(self, capture: ArchivedFactsCapture):
        self.capture = capture

    def current_plan(self, scope: ArchivedLedgerReadScope) -> Optional[Dict[str, Any]]:
        if not scope.plan_read:
            scope.plan = official_plan_identity(latest_history(self.capture))
            scope.plan_read = True
        return scope.plan

    def resources(self, scope: ArchivedLedgerReadScope, refs: Iterable[str]) -> List[Dict[str, Any]]:
        """归档身份表里 ``refs`` 这些报工资源的身份（``kind``、``ref``、业务编码 ``business_code`` 与是否仍有效
        ``available``）：计算只按它们判报工资源可不可用（``execution_ledger_guard._resource_id``），不读资源名称。"""
        unique = sorted(set(refs))
        stored = scope.resources
        missing = [ref for ref in unique if ref not in stored]
        if missing:
            entities = self.capture.index("WorkbenchEntityRefs", "ref")
            for ref in missing:
                entity = entities.get(ref)
                stored[ref] = (
                    None
                    if entity is None
                    else {
                        "kind": entity["kind"],
                        "ref": ref,
                        "business_code": entity["entity_key"],
                        "available": bool(entity["active"]),
                    }
                )
        return [stored[ref] for ref in unique if stored[ref] is not None]


@contextmanager
def archived_ledger_snapshot(capture: ArchivedFactsCapture) -> Iterator[ArchivedLedgerReadScope]:
    """Open a connection-free ledger read scope backed by ``capture``."""
    yield ArchivedLedgerReadScope(reader=ArchivedLedgerReader(capture))
