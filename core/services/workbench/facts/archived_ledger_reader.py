"""Connection-free execution ledger reader over an admitted ``ArchivedFactsCapture`` for background computation."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from core.services.scheduler.execution.execution_plan_identity import official_plan_identity
from core.services.workbench.facts.archived_capture import ArchivedFactsCapture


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
        self._entity_by_ref: Optional[Dict[str, Dict[str, Any]]] = None

    @contextmanager
    def read_snapshot(self) -> Iterator[ArchivedLedgerReadScope]:
        yield ArchivedLedgerReadScope(reader=self)

    def current_plan(self, scope: ArchivedLedgerReadScope) -> Optional[Dict[str, Any]]:
        if not scope.plan_read:
            histories = self.capture.table("ScheduleHistory")
            latest = max(histories, key=lambda row: row["version"]) if histories else None
            scope.plan = official_plan_identity(latest)
            scope.plan_read = True
        return scope.plan

    def _entities(self) -> Dict[str, Dict[str, Any]]:
        if self._entity_by_ref is None:
            self._entity_by_ref = {row["ref"]: row for row in self.capture.table("WorkbenchEntityRefs")}
        return self._entity_by_ref

    def resources(self, scope: ArchivedLedgerReadScope, refs: Iterable[str]) -> List[Dict[str, Any]]:
        unique = sorted(set(refs))
        stored = scope.resources
        missing = [ref for ref in unique if ref not in stored]
        if missing:
            entities = self._entities()
            machines = self.capture.index("Machines", "machine_id")
            operators = self.capture.index("Operators", "operator_id")
            for ref in missing:
                entity = entities.get(ref)
                if entity is None:
                    stored[ref] = None
                    continue
                kind = entity["kind"]
                key = entity["entity_key"]
                active = bool(entity["active"])
                label = None
                if active and kind == "machine":
                    machine = machines.get(key)
                    label = None if machine is None else machine["name"]
                elif active and kind == "operator":
                    operator = operators.get(key)
                    label = None if operator is None else operator["name"]
                stored[ref] = {
                    "kind": kind,
                    "ref": ref,
                    "business_code": key,
                    "label": label or key,
                    "available": active,
                }
        return [stored[ref] for ref in unique if stored[ref] is not None]


def archived_ledger_snapshot(capture: ArchivedFactsCapture):
    """Open a connection-free ledger read scope backed by ``capture``."""
    return ArchivedLedgerReader(capture).read_snapshot()
