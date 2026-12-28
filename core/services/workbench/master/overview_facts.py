"""SELECT-only raw collections for master data overview."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.process.template_source import TemplateSourceFacts
from core.services.workbench.facts.source_revisions import (
    MASTER_OVERVIEW_SOURCE_KEYS,
    read_source_revisions,
)
from data.repositories.workbench_master_query_repo import WorkbenchMasterQueryRepository


def plain(value):
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [plain(item) for item in value]
    if isinstance(value, bytes):
        return {"storage_type": "blob", "hex": value.hex()}
    if isinstance(value, float) and not math.isfinite(value):
        return {"storage_type": "float", "value": str(value)}
    return value


@dataclass
class MasterOverviewFactScope:
    """One read's raw tables; the active identity index and the outsourcing source diagnostics come from those rows.

    The scope is built after the read transaction ends, so deriving them holds no SQLite read lock."""

    as_of: str
    material_day: str
    revisions: Dict[str, int]
    tables: Dict[str, List[Dict[str, Any]]]
    identities: Dict[Tuple[str, str], Dict[str, Any]] = field(init=False)
    template_source_facts: TemplateSourceFacts = field(init=False)
    _indexes: Dict[Tuple[str, str], Dict[Any, Dict[str, Any]]] = field(default_factory=dict)
    _groups: Dict[Tuple[str, str], Dict[Any, List[Dict[str, Any]]]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.identities = {
            (row["kind"], row["entity_key"]): row for row in self.rows("WorkbenchEntityRefs") if row["active"] == 1
        }
        self.template_source_facts = TemplateSourceFacts(
            [op for op in self.rows("PartOperations") if op["status"] == "active"],
            self.rows("ExternalGroups"),
            self.rows("Suppliers"),
            self.rows("WorkbenchSupplierOpTypes"),
        )

    def rows(self, table: str) -> List[Dict[str, Any]]:
        return self.tables[table]

    def index(self, table: str, key: str) -> Dict[Any, Dict[str, Any]]:
        cache_key = (table, key)
        if cache_key not in self._indexes:
            self._indexes[cache_key] = {row[key]: row for row in self.rows(table)}
        return self._indexes[cache_key]

    def grouped(self, table: str, key: str) -> Dict[Any, List[Dict[str, Any]]]:
        cache_key = (table, key)
        if cache_key not in self._groups:
            groups: Dict[Any, List[Dict[str, Any]]] = {}
            for row in self.rows(table):
                groups.setdefault(row[key], []).append(row)
            self._groups[cache_key] = groups
        return self._groups[cache_key]

    def ref(self, kind: str, key: Any) -> str:
        row = self.identities.get((kind, str(plain(key))))
        if row is None:
            raise WorkbenchCommandRejected(
                "storage_failure", "基础资料缺少有效的系统编号，请联系维护人员核对资料。", 500
            )
        return row["ref"]


class MasterOverviewFacts:
    def __init__(self, conn):
        self.conn = conn
        self.repo = WorkbenchMasterQueryRepository(conn)

    def read(
        self, *, as_of: datetime, verify_revisions: Optional[Callable[[Dict[str, int], str], Any]] = None
    ) -> MasterOverviewFactScope:
        """``as_of`` is the request's read time; the material day is its factory-local date.

        The read transaction covers only the source revisions, optional stamp verification and the raw table pull."""
        as_of_text = as_of.isoformat(timespec="seconds")
        material_day = as_of.date().isoformat()
        with TransactionManager(self.conn).transaction():
            revisions = read_source_revisions(self.conn, MASTER_OVERVIEW_SOURCE_KEYS)
            if verify_revisions is not None:
                verify_revisions(revisions, material_day)
            tables = self.repo.overview_tables()
        return MasterOverviewFactScope(as_of=as_of_text, material_day=material_day, revisions=revisions, tables=tables)
