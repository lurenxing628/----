"""Bounded SQL count and page queries for trial directory headers, without large JSON payloads."""

import sqlite3
from typing import Any, List, Tuple

_BASE_JOINS = """LEFT JOIN ScheduleHistory h ON d.base_kind='plan_ref' AND h.plan_ref=d.base_ref
    LEFT JOIN WorkbenchRunCandidates c ON d.base_kind='candidate_ref' AND c.candidate_ref=d.base_ref
    LEFT JOIN WorkbenchRunJobs r ON r.run_ref=c.run_ref
    LEFT JOIN WorkbenchTrialScenarios bs ON d.base_kind='trial_scenario' AND bs.scenario_ref=d.base_ref"""
_BASE_COLUMNS = """d.draft_ref,d.base_kind,d.base_ref,d.row_count,h.version AS base_version,
    c.sequence AS candidate_sequence,r.accepted_at AS candidate_accepted_at,bs.name AS base_scenario_name"""


class WorkbenchTrialCatalogRepository:
    def __init__(self, conn):
        self.conn = conn

    def count_rows(self, scope, limit: int) -> int:
        """Count matching catalog rows up to `limit + 1` so callers can reject oversized scopes without full scans."""
        where, params = _where(scope)
        if scope.collection == "drafts":
            source = "WorkbenchTrialDrafts d"
        elif scope.base_kind is None:
            source = "WorkbenchTrialScenarios s"
        else:
            source = "WorkbenchTrialScenarios s JOIN WorkbenchTrialDrafts d ON d.draft_ref=s.draft_ref"
        sql = "SELECT COUNT(*) FROM (SELECT 1 FROM " + source + " WHERE " + where + " LIMIT ?)"
        return self.conn.execute(sql, params + [limit + 1]).fetchone()[0]

    def page_rows(self, scope, *, limit: int, offset: int) -> List[sqlite3.Row]:
        """Return one directory page of header rows for `scope` in directory order."""
        sql, params = _query(scope)
        return self.conn.execute(sql, params + [limit, offset]).fetchall()


def _where(scope) -> Tuple[str, List[Any]]:
    where: List[str] = []
    params: List[Any] = []
    if scope.draft_ref is not None:
        where.append("s.draft_ref=?")
        params.append(scope.draft_ref)
    if scope.base_kind is not None:
        where += ["d.base_kind=?", "d.base_ref=?"]
        params += [scope.base_kind, scope.base_ref]
    if scope.collection == "drafts" and scope.status != "all":
        where.append("d.status=?")
        params.append(scope.status)
    return (" AND ".join(where) if where else "1=1"), params


def _query(scope) -> Tuple[str, List[Any]]:
    where, params = _where(scope)
    if scope.collection == "drafts":
        order = "d.updated_at DESC,d.draft_ref ASC"
        page = (
            "(SELECT draft_ref,name,base_kind,base_ref,row_count,revision,status,created_at,updated_at,local_operator "
            "FROM WorkbenchTrialDrafts d WHERE " + where + " ORDER BY " + order + " LIMIT ? OFFSET ?) d"
        )
        columns = (
            _BASE_COLUMNS
            + ",d.name,d.revision,d.status,d.created_at,d.updated_at,d.local_operator,"
            + "(SELECT COUNT(*) FROM WorkbenchTrialScenarios s WHERE s.draft_ref=d.draft_ref) AS scenario_count,"
            + "(SELECT MAX(s.saved_at) FROM WorkbenchTrialScenarios s WHERE s.draft_ref=d.draft_ref) AS latest_saved_at"
        )
        source = page + " " + _BASE_JOINS
    elif scope.base_kind is None:
        order = "s.saved_at DESC,s.scenario_ref ASC"
        page = (
            "(SELECT scenario_ref,draft_ref,name,saved_at,local_operator "
            "FROM WorkbenchTrialScenarios s WHERE " + where + " ORDER BY " + order + " LIMIT ? OFFSET ?) s"
        )
        columns = _BASE_COLUMNS + ",s.scenario_ref,s.name,s.saved_at,s.local_operator"
        source = page + " JOIN WorkbenchTrialDrafts d ON d.draft_ref=s.draft_ref " + _BASE_JOINS
    else:
        order = "d.saved_at DESC,d.scenario_ref ASC"
        page = (
            "(SELECT s.scenario_ref,s.draft_ref,s.name,s.saved_at,s.local_operator,d.base_kind,d.base_ref,d.row_count "
            "FROM WorkbenchTrialScenarios s JOIN WorkbenchTrialDrafts d ON d.draft_ref=s.draft_ref WHERE "
            + where
            + " ORDER BY s.saved_at DESC,s.scenario_ref ASC LIMIT ? OFFSET ?) d"
        )
        columns = _BASE_COLUMNS + ",d.scenario_ref,d.name,d.saved_at,d.local_operator"
        source = page + " " + _BASE_JOINS
    return "SELECT " + columns + " FROM " + source + " ORDER BY " + order, params
