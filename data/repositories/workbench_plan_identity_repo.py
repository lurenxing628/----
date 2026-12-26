"""SELECT-only permanent plan and operation ref lookups in the caller's read snapshot.

``fetch_plan_version`` and ``fetch_plan_history_row`` resolve one ``ScheduleHistory`` plan ref
(raising ``WorkbenchPlanReferenceError`` when absent); ``fetch_plan_versions`` maps non-empty FK-backed
plan refs to versions in one ``json_each(?)`` query; ``operation_refs_by_ids`` resolves active
``WorkbenchPlanSourceRefs`` for ``BatchOperations`` ids in one ``json_each(?)`` query.
No missing mapping is repaired, no stale ref is rebound, and no latest fallback exists.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, NoReturn, Sequence

from .base_repo import BaseRepository
from .schedule_plan_query_repo import HISTORY_HEADER_COLUMNS


class WorkbenchPlanReferenceError(ValueError):
    """The plan ref names no ``ScheduleHistory`` row; its message is the one a plan read shows for it."""


def fail_plan_reference() -> NoReturn:
    raise WorkbenchPlanReferenceError("所选计划已不存在，请刷新列表后重新选择。")


class WorkbenchPlanIdentityRepository(BaseRepository):
    def fetch_plan_version(self, ref: str) -> int:
        row = self.fetchone("SELECT version FROM ScheduleHistory WHERE plan_ref = ?", (ref,))
        if row is None:
            fail_plan_reference()
        return row["version"]

    def fetch_plan_history_row(self, ref: str) -> Dict[str, Any]:
        row = self.fetchone(
            f"SELECT {HISTORY_HEADER_COLUMNS} FROM ScheduleHistory WHERE plan_ref = ?",
            (ref,),
        )
        if row is None:
            fail_plan_reference()
        return row

    def fetch_plan_versions(self, refs: Sequence[str]) -> Dict[str, int]:
        """Caller passes non-empty, deduplicated plan refs backed by ScheduleHistory FK."""
        rows = self.fetchall(
            "SELECT plan_ref, version FROM ScheduleHistory WHERE plan_ref IN (SELECT value FROM json_each(?))",
            (json.dumps(refs),),
        )
        return {row["plan_ref"]: row["version"] for row in rows}

    def operation_refs_by_ids(self, ids: Iterable[int]) -> Dict[int, str]:
        keys = [str(op_id) for op_id in ids]
        if not keys:
            return {}
        rows = self.fetchall(
            "SELECT CAST(source_key AS INTEGER) AS op_id, ref "
            "FROM WorkbenchPlanSourceRefs "
            "WHERE active = 1 AND source_key IN (SELECT value FROM json_each(?))",
            (json.dumps(keys),),
        )
        return {row["op_id"]: row["ref"] for row in rows}

    def operation_ids_by_refs(self, refs: Sequence[str]) -> Dict[str, int]:
        """调用方传入非空去重永久工序 ref 集，一次查出对应 ``BatchOperations.id``（不限 active，涵盖已退役历史记录）。"""
        rows = self.fetchall(
            "SELECT ref, CAST(source_key AS INTEGER) AS op_id "
            "FROM WorkbenchPlanSourceRefs "
            "WHERE ref IN (SELECT value FROM json_each(?))",
            (json.dumps(refs),),
        )
        return {row["ref"]: row["op_id"] for row in rows}
