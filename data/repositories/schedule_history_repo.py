from __future__ import annotations

import json
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, cast

from .base_repo import BaseRepository

#: 一版正式计划头行除自增版本号外的列；版本号由 ``ScheduleHistory.version``（``INTEGER PRIMARY KEY AUTOINCREMENT``）分配并随写入返回。
_HEAD_COLUMNS = (
    "plan_ref",
    "adopted_at",
    "batch_count",
    "op_count",
    "request_key",
    "declared_operator",
    "application_operator",
    "reason",
    "source_kind",
    "source_ref",
    "source_label",
    "run_ref",
    "draft_ref",
    "accepted_at",
    "finished_at",
    "algorithm_json",
    "baseline_version",
    "baseline_ref",
    "baseline_kind",
    "baseline_captured_at",
    "baseline_captured_task_count",
    "material_policy_json",
    "operation_effort_json",
    "plan_start_time",
    "plan_end_time",
    "end_includes_point",
    "receipt_ref",
)

_INSERT_SQL = (
    "INSERT INTO ScheduleHistory ("
    + ", ".join(_HEAD_COLUMNS)
    + ") VALUES ("
    + ", ".join("?" for _ in _HEAD_COLUMNS)
    + ") RETURNING version, schedule_time, committed_at_utc"
)

_RUN_PAGE_INDEX_COLUMNS = (
    "j.run_ref, j.state, j.run_seq, j.accepted_at, j.started_at, j.finished_at, "
    "j.selected_candidate_ref, j.baseline_version, j.baseline_plan_ref"
)

_OFFICIAL_PAGE_INDEX_COLUMNS = (
    "h.version, h.plan_ref, h.adopted_at, h.source_kind, h.source_ref, "
    "h.run_ref, h.draft_ref, h.baseline_version, h.baseline_ref, "
    "h.schedule_time, h.committed_at_utc, h.receipt_ref, h.request_key"
)


class ScheduleHistoryRepository(BaseRepository):
    """排产历史仓库（ScheduleHistory）。"""

    def create(self, payload: Mapping[str, Any]) -> Tuple[int, str, str]:
        """Insert the plan head; returns the allocated ``(version, schedule_time, committed_at_utc)``."""
        rows = self.execute(
            _INSERT_SQL,
            tuple(payload[col] for col in _HEAD_COLUMNS),
        ).fetchall()
        row = rows[0]
        return cast(int, row[0]), cast(str, row[1]), cast(str, row[2])


class DecisionHistoryCatalogRepository(BaseRepository):
    """双线无目录历史查询仓库：直查 ``WorkbenchRunJobs`` 与 ``ScheduleHistory``，延迟回表补读规范输入。"""

    def directory_summary(self) -> Dict[str, int]:
        row = self.fetchone(
            "SELECT "
            "(SELECT COUNT(*) FROM WorkbenchRunJobs) AS run_cnt, "
            "(SELECT COUNT(*) FROM ScheduleHistory) AS official_cnt"
        )
        assert row is not None
        return {"run": int(row["run_cnt"]), "official": int(row["official_cnt"])}

    def count_run_entries(
        self,
        *,
        state: Optional[str],
        start_at: Optional[str],
        end_at: Optional[str],
    ) -> int:
        clauses: List[str] = []
        params: List[Any] = []
        if state is not None:
            clauses.append("state = ?")
            params.append(state)
        if start_at is not None:
            clauses.append("accepted_at >= ? AND accepted_at < ?")
            params.extend((start_at, end_at))
        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        return int(self.fetchvalue(f"SELECT COUNT(*) FROM WorkbenchRunJobs{where_sql}", tuple(params)))

    def count_official_entries(
        self,
        *,
        start_at: Optional[str],
        end_at: Optional[str],
    ) -> int:
        if start_at is not None:
            return int(
                self.fetchvalue(
                    "SELECT COUNT(*) FROM ScheduleHistory WHERE adopted_at >= ? AND adopted_at < ?",
                    (start_at, end_at),
                )
            )
        return int(self.fetchvalue("SELECT COUNT(*) FROM ScheduleHistory"))

    def query_run_entries(
        self,
        *,
        state: Optional[str],
        start_at: Optional[str],
        end_at: Optional[str],
        order: str,
        limit: Optional[int] = None,
        offset: int = 0,
        skip_run_refs: Sequence[str] = (),
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        cte_sql = ""
        if skip_run_refs:
            cte_sql = "WITH skipped_refs AS (SELECT value AS run_ref FROM json_each(?))"
            params.append(json.dumps(list(skip_run_refs)))
        if state is not None:
            clauses.append("j.state = ?")
            params.append(state)
        if start_at is not None:
            clauses.append("j.accepted_at >= ? AND j.accepted_at < ?")
            params.extend((start_at, end_at))
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        direction = "ASC" if order == "asc" else "DESC"
        order_sql = f"j.accepted_at {direction}, j.run_ref {direction}"
        limit_sql = ""
        if limit is not None:
            limit_sql = " LIMIT ? OFFSET ?"
            params.extend((limit, offset))
        if skip_run_refs:
            join_sql = (
                "LEFT JOIN skipped_refs sr ON sr.run_ref = p.run_ref "
                "LEFT JOIN WorkbenchRunJobs rj ON sr.run_ref IS NULL AND rj.run_ref = p.run_ref "
                "LEFT JOIN WorkbenchRunReceipts rr ON sr.run_ref IS NULL AND rr.run_ref = p.run_ref"
            )
        else:
            join_sql = (
                "JOIN WorkbenchRunJobs rj ON rj.run_ref = p.run_ref "
                "LEFT JOIN WorkbenchRunReceipts rr ON rr.run_ref = p.run_ref"
            )
        sql = f"""
        {cte_sql}
        SELECT
            p.run_ref, p.state, p.run_seq, p.accepted_at, p.started_at, p.finished_at,
            p.selected_candidate_ref, p.baseline_version, p.baseline_plan_ref,
            rj.request_key, rr.receipt_ref,
            rj.normalized_input_json AS run_normalized_input_json
        FROM (
            SELECT {_RUN_PAGE_INDEX_COLUMNS},
                   ROW_NUMBER() OVER (ORDER BY {order_sql}) AS _page_ord
            FROM WorkbenchRunJobs j
            {where_sql}
            ORDER BY {order_sql}{limit_sql}
        ) p
        {join_sql}
        ORDER BY p._page_ord ASC
        """
        return self.fetchall(sql, tuple(params))

    def query_official_entries(
        self,
        *,
        start_at: Optional[str],
        end_at: Optional[str],
        order: str,
        limit: Optional[int] = None,
        offset: int = 0,
        skip_plan_refs: Sequence[str] = (),
    ) -> List[Dict[str, Any]]:
        params: List[Any] = []
        cte_sql = ""
        if skip_plan_refs:
            cte_sql = "WITH skipped_refs AS (SELECT value AS plan_ref FROM json_each(?))"
            params.append(json.dumps(list(skip_plan_refs)))
        where_sql = ""
        if start_at is not None:
            where_sql = "WHERE h.adopted_at >= ? AND h.adopted_at < ?"
            params.extend((start_at, end_at))
        direction = "ASC" if order == "asc" else "DESC"
        order_sql = f"h.adopted_at {direction}, h.version {direction}"
        limit_sql = ""
        if limit is not None:
            limit_sql = " LIMIT ? OFFSET ?"
            params.extend((limit, offset))
        if skip_plan_refs:
            join_sql = (
                "LEFT JOIN skipped_refs sr ON sr.plan_ref = p.plan_ref "
                "LEFT JOIN WorkbenchRunJobs rj ON sr.plan_ref IS NULL "
                "AND p.run_ref IS NOT NULL AND rj.run_ref = p.run_ref"
            )
        else:
            join_sql = "LEFT JOIN WorkbenchRunJobs rj ON p.run_ref IS NOT NULL AND rj.run_ref = p.run_ref"
        sql = f"""
        {cte_sql}
        SELECT
            p.version, p.plan_ref, p.adopted_at, p.source_kind, p.source_ref,
            p.run_ref, p.draft_ref, p.baseline_version, p.baseline_ref,
            p.schedule_time, p.committed_at_utc, p.receipt_ref, p.request_key,
            rj.normalized_input_json AS run_normalized_input_json
        FROM (
            SELECT {_OFFICIAL_PAGE_INDEX_COLUMNS},
                   ROW_NUMBER() OVER (ORDER BY {order_sql}) AS _page_ord
            FROM ScheduleHistory h
            {where_sql}
            ORDER BY {order_sql}{limit_sql}
        ) p
        {join_sql}
        ORDER BY p._page_ord ASC
        """
        return self.fetchall(sql, tuple(params))

    def run_entries_by_refs(self, run_refs: Sequence[str]) -> List[Dict[str, Any]]:
        if not run_refs:
            return []
        return self.fetchall(
            f"""
            SELECT
                {_RUN_PAGE_INDEX_COLUMNS},
                j.request_key, rr.receipt_ref,
                j.normalized_input_json AS run_normalized_input_json
            FROM WorkbenchRunJobs j
            LEFT JOIN WorkbenchRunReceipts rr ON rr.run_ref = j.run_ref
            WHERE j.run_ref IN (SELECT value FROM json_each(?))
            """,
            (json.dumps(list(run_refs)),),
        )

    def official_entries_by_refs(self, plan_refs: Sequence[str]) -> List[Dict[str, Any]]:
        if not plan_refs:
            return []
        return self.fetchall(
            f"""
            SELECT
                {_OFFICIAL_PAGE_INDEX_COLUMNS},
                rj.normalized_input_json AS run_normalized_input_json
            FROM ScheduleHistory h
            LEFT JOIN WorkbenchRunJobs rj ON h.run_ref IS NOT NULL AND rj.run_ref = h.run_ref
            WHERE h.plan_ref IN (SELECT value FROM json_each(?))
            """,
            (json.dumps(list(plan_refs)),),
        )
