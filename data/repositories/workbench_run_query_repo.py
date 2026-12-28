"""SQL pagination over durable run heads and their immutable read models."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Dict, List

from .base_repo import BaseRepository

_SORT_SPECS = {
    "accepted_at": ("j.accepted_at", ""),
    "started_at": ("j.started_at", " INDEXED BY idx_wb_run_started"),
    "finished_at": ("j.finished_at", " INDEXED BY idx_wb_run_finished"),
}
_ORDER_SQL = {"asc": "ASC", "desc": "DESC"}


class WorkbenchRunHistoryQueryRepository(BaseRepository):
    @staticmethod
    def _filter(scope):
        clauses, values = [], []
        if scope is not None:
            if scope.state != "all":
                clauses.append("j.state=?")
                values.append(scope.state)
            if scope.accepted_from is not None:
                next_day = (date.fromisoformat(scope.accepted_to) + timedelta(days=1)).isoformat()
                clauses.extend(("j.accepted_at>=?", "j.accepted_at<?"))
                values.extend((scope.accepted_from + "T00:00:00", next_day + "T00:00:00"))
        return (" WHERE " + " AND ".join(clauses) if clauses else ""), values

    def count_jobs(self, scope=None) -> int:
        where, values = self._filter(scope)
        return self.execute("SELECT COUNT(*) FROM WorkbenchRunJobs j" + where, values).fetchone()[0]

    def list_jobs(self, scope) -> List[Dict[str, Any]]:
        where, values = self._filter(scope)
        field_sql, indexed_by = _SORT_SPECS[scope.sort]
        order_sql = _ORDER_SQL[scope.order]
        sorting = f"{field_sql} {order_sql} NULLS LAST,j.run_ref {order_sql}"
        values.extend((scope.size, (scope.page - 1) * scope.size))
        return self.fetchall(
            "SELECT j.run_ref,j.run_seq,j.request_key,j.input_ref,j.state,"
            "j.accepted_at,j.started_at,j.finished_at,"
            "j.selected_candidate_ref,j.baseline_plan_ref,j.baseline_version,"
            "d.scope_json,d.header_json "
            "FROM WorkbenchRunJobs j"
            + indexed_by
            + " LEFT JOIN WorkbenchRunDecisionReadModels d ON d.run_ref=j.run_ref"
            + where
            + " ORDER BY "
            + sorting
            + " LIMIT ? OFFSET ?",
            values,
        )
