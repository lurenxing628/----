"""Request-local, SELECT-only catalog pages over structured ScheduleHistory headers."""

from __future__ import annotations

import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from .schedule_plan_query_repo import HISTORY_HEADER_COLUMNS, SchedulePlanQueryRepository


class WorkbenchPlanCatalogRepository(SchedulePlanQueryRepository):
    """Transaction-local header cache for one catalog or plan read."""

    def __init__(self, conn: sqlite3.Connection, logger=None):
        super().__init__(conn, logger=logger)
        self._histories: Dict[int, Optional[Dict[str, Any]]] = {}
        self._versions_by_ref: Dict[str, int] = {}
        self._latest_version: Optional[int] = None
        self._latest_version_loaded = False

    def cache_version_by_ref(self, plan_ref: str, version: int) -> None:
        self._versions_by_ref[plan_ref] = version

    def cache_history_row(self, row: Dict[str, Any]) -> None:
        version = row["version"]
        self._histories[version] = row
        self._versions_by_ref[row["plan_ref"]] = version

    def cached_version_by_ref(self, plan_ref: str) -> Optional[int]:
        return self._versions_by_ref.get(plan_ref)

    def latest_version(self) -> Optional[int]:
        if not self._latest_version_loaded:
            row = self.fetchone("SELECT version FROM ScheduleHistory WHERE version > 0 ORDER BY version DESC LIMIT 1")
            self._latest_version = row["version"] if row else None
            self._latest_version_loaded = True
        return self._latest_version

    def latest_history_row(self) -> Optional[Dict[str, Any]]:
        if not self._latest_version_loaded:
            row = super().latest_history_row()
            if row is not None:
                self.cache_history_row(row)
                self._latest_version = row["version"]
            else:
                self._latest_version = None
            self._latest_version_loaded = True
            return row
        return None if self._latest_version is None else self.get_history_row(self._latest_version)

    def get_history_row(self, version: int) -> Optional[Dict[str, Any]]:
        normalized = int(version)
        if normalized not in self._histories:
            row = self.fetchone(
                f"SELECT {HISTORY_HEADER_COLUMNS} FROM ScheduleHistory WHERE version = ?",
                (normalized,),
            )
            if row is not None:
                self.cache_history_row(row)
            else:
                self._histories[normalized] = None
        return self._histories[normalized]

    def history_page(
        self,
        *,
        page_size: int,
        before_version: Optional[int],
    ) -> Tuple[List[Dict[str, Any]], bool]:
        where, params = ("", []) if before_version is None else ("WHERE version < ?", [before_version])
        fetched = self.fetchall(
            f"SELECT version, plan_ref FROM ScheduleHistory {where} ORDER BY version DESC LIMIT ?",
            params + [page_size + 1],
        )
        return fetched[:page_size], len(fetched) > page_size
