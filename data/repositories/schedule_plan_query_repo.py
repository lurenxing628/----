from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Collection, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from core.infrastructure.single_pass_indexes_schema import planned_machine_span_predicate
from core.models.schedule_plan_resolution import ScheduleTimeSpanRow
from core.shared.local_datetime import LocalWindow, datetime_to_us

from .base_repo import BaseRepository
from .schedule_version_archive_repo import ACTIVE_CHASSIS_BATCH_IDS_SQL
from .sqlite_rows import batch_execution_summary_sql
from .workbench_execution_repo import in_use_schedule_row_sql

HISTORY_HEADER_COLUMNS = (
    "version, plan_ref, schedule_time, adopted_at, "
    "batch_count, op_count, request_key, declared_operator, "
    "application_operator, reason, source_kind, source_ref, source_label, run_ref, "
    "draft_ref, accepted_at, finished_at, baseline_version, baseline_ref, "
    "baseline_kind, baseline_captured_at, baseline_captured_task_count, "
    "plan_start_time, plan_end_time, end_includes_point"
)

_ADOPTION_AUDIT_H_COLUMNS = "h.version, h.plan_ref, h.adopted_at, h.declared_operator, h.application_operator, h.reason"

_ADOPTION_ENTRY_SPEC = {
    "candidate_adoption": (
        "candidate_ref",
        f"h.op_count AS row_count, {_ADOPTION_AUDIT_H_COLUMNS}, h.baseline_version, h.baseline_ref",
    ),
    "trial_adoption": (
        "scenario_ref",
        f"h.op_count, {_ADOPTION_AUDIT_H_COLUMNS}",
    ),
}


def official_adoption_entry(
    conn,
    *,
    source_kind: str,
    ref_value: str,
) -> Optional[Dict[str, Any]]:
    """Official adoption entry joined to ScheduleHistory via plan_version; committed_at_utc is read from times_json.

    Frozen-baseline checks in candidate and trial adoption together with monotonic official version advancement
    guarantee at most 1 row per candidate_ref / scenario_ref on the official timeline. ``source_kind`` is emitted
    as a SQL literal from the static map so SQLite matches the partial adoption indexes.
    """
    ref_column, history_columns_sql = _ADOPTION_ENTRY_SPEC[source_kind]
    row = conn.execute(
        f"SELECT e.receipt_ref, e.request_key, json_extract(e.times_json, '$.committed_at_utc') AS committed_at_utc, "
        f"{history_columns_sql} "
        f"FROM WorkbenchHistoryEntries e "
        f"JOIN ScheduleHistory h ON h.version = e.plan_version "
        f"WHERE e.timeline = 'official' AND e.source_kind = '{source_kind}' AND e.{ref_column} = ? "
        f"LIMIT 1",
        (ref_value,),
    ).fetchone()
    return None if row is None else dict(row)


_HISTORY_DOCUMENT_COLUMNS = frozenset(
    {
        "algorithm_json",
        "material_policy_json",
        "operation_effort_json",
    }
)


def schedule_row_columns(plan_alias: str) -> str:
    """计划读取的 Schedule 行列清单：任务身份与工序属性取任务行 ``s``；计划安排（起止、点事件、
    冻结单件工时与目标数量及设备、人员、外协和该版冻结标签）取 ``plan_alias`` 那一行，不联活表。"""
    p = plan_alias
    return (
        "s.id, s.id AS schedule_id, s.version, s.task_ref, s.op_id, s.op_code, s.operation_ref, "
        f"{p}.start_time, {p}.end_time, {p}.start_us, {p}.end_us, {p}.is_point_event, "
        "s.batch_id, s.batch_priority, s.piece_id, s.seq, "
        "s.op_type_name, s.op_type_ref, s.op_type_label, s.source, "
        "s.setup_us, s.unit_us, s.quantity, s.remaining_quantity, s.batch_quantity, "
        f"{p}.unit_us AS basis_unit_us, {p}.quantity AS basis_quantity, "
        "s.quantity_basis, s.quantity_reason, "
        f"{p}.machine_id, {p}.machine_ref, {p}.machine_label, "
        f"{p}.operator_id, {p}.operator_ref, {p}.operator_label, "
        f"{p}.supplier_id, {p}.supplier_ref, {p}.supplier_label, "
        "s.retention_reason, s.basis_kind, "
        "s.entry_report_ref, s.exit_report_ref, s.pause_ref, s.continuation_report_ref, s.first_actual_start_us, "
        "s.created_at"
    )


_SCHEDULE_SELF_CONTAINED_COLUMNS = schedule_row_columns("s")

_GANTT_NODE_COLUMNS = (
    "s.task_ref, s.operation_ref, s.batch_id, s.piece_id, s.seq, s.op_type_name, "
    "s.start_us, s.end_us, s.basis_kind, "
    "s.entry_report_ref, s.exit_report_ref, s.pause_ref, s.first_actual_start_us"
)
_GANTT_NODE_RESERVATION_COLUMNS = (
    _GANTT_NODE_COLUMNS
    + ", s.is_point_event, s.start_time, s.end_time, s.machine_ref, s.operator_ref, s.retention_reason"
)

_WINDOW_SEED_COLUMNS = "s.id, s.operation_ref, s.source, s.basis_kind, s.start_us, s.end_us"


def range_overlap_sql(alias: str) -> str:
    """Schedule 行（别名 ``alias``）与半开时间窗相交：区间行两端严格交叠，点事件落在窗内。参数 (终点, 起点, 起点, 终点)。"""
    return (
        f"(({alias}.is_point_event = 0 AND {alias}.start_us < ? AND {alias}.end_us > ?) "
        f"OR ({alias}.is_point_event = 1 AND {alias}.start_us >= ? AND {alias}.start_us < ?))"
    )


RANGE_OVERLAP_SQL = range_overlap_sql("s")


def schedule_batch_in_sql(batch_ids: Sequence[str]) -> Tuple[str, List[str]]:
    """The predicate (and its one parameter) keeping Schedule rows (aliased ``s``, like ``RANGE_OVERLAP_SQL``)
    whose ``batch_id`` is exactly one of ``batch_ids``, compared as whole strings."""
    return "s.batch_id IN (SELECT value FROM json_each(?))", [json.dumps(batch_ids)]


def plan_time_span(row: Mapping[str, Any]) -> ScheduleTimeSpanRow:
    """The span of one ScheduleHistory header."""
    return {
        "start_time": row["plan_start_time"],
        "end_time": row["plan_end_time"],
        "end_includes_point": bool(row["end_includes_point"]),
    }


def _range_where(version: int, window: Optional[LocalWindow]) -> Tuple[str, List[Any]]:
    """``window`` 是准入好的半开请求时间窗，None 表示整版。"""
    if window is None:
        return "s.version = ?", [int(version)]
    start_us, end_us = window.bounds_us
    return (
        f"s.version = ? AND {RANGE_OVERLAP_SQL}",
        [int(version), end_us, start_us, start_us, end_us],
    )


_RESOURCE_SUMMARY_KEYS: Tuple[str, ...] = (
    "machine_id",
    "machine_ref",
    "machine_label",
    "operator_id",
    "operator_ref",
    "operator_label",
    "supplier_id",
    "supplier_ref",
    "supplier_label",
)


def _window_ops_select(version: int, start_us: int, end_us: int) -> Tuple[str, List[Any]]:
    return (
        "SELECT operation_ref FROM Schedule "
        "WHERE version = ? AND is_point_event = 0 AND start_us < ? AND end_us > ? "
        "UNION "
        "SELECT operation_ref FROM Schedule "
        "WHERE version = ? AND is_point_event = 1 AND start_us >= ? AND start_us < ?",
        [int(version), end_us, start_us, int(version), start_us, end_us],
    )


def _window_matched_ops_cte(
    version: int,
    window: LocalWindow,
    extra_operation_refs: Collection[str],
) -> Tuple[str, List[Any]]:
    """单版本窄窗命中（行区间与窗口相交 ∪ 冻结历史段与窗口相交的工序），按 ``operation_ref`` 去重。"""
    start_us, end_us = window.bounds_us
    base_sql, params = _window_ops_select(version, start_us, end_us)
    params.append(json.dumps(list(extra_operation_refs)))
    return f"WITH matched_ops(operation_ref) AS ({base_sql} UNION SELECT value FROM json_each(?))", params


def _visible_ops_cte(
    base_version: int,
    selected_version: int,
    window: Optional[LocalWindow],
    *,
    base_extra_ops: Collection[str] = (),
    selected_extra_ops: Collection[str] = (),
) -> Tuple[str, List[Any]]:
    """两版之间至少一侧（行区间或冻结历史段）落在请求时间窗内的去重 ``operation_ref`` 集合（无窗时为两版全集）。"""
    if window is None:
        return (
            "WITH visible_ops(operation_ref) AS ("
            "SELECT operation_ref FROM Schedule WHERE version = ? "
            "UNION SELECT operation_ref FROM Schedule WHERE version = ?)",
            [int(base_version), int(selected_version)],
        )
    start_us, end_us = window.bounds_us
    b_sql, b_params = _window_ops_select(base_version, start_us, end_us)
    s_sql, s_params = _window_ops_select(selected_version, start_us, end_us)
    extra = list(dict.fromkeys((*base_extra_ops, *selected_extra_ops)))
    params: List[Any] = [*b_params, *s_params]
    extra_sql = ""
    if extra:
        extra_sql = " UNION SELECT value FROM json_each(?)"
        params.append(json.dumps(extra))
    return f"WITH visible_ops(operation_ref) AS ({b_sql} UNION {s_sql}{extra_sql})", params


class SchedulePlanQueryRepository(BaseRepository):
    """按正式排产版本读取结构化排产头与自足明细。"""

    def latest_version(self) -> Optional[int]:
        return self.fetchvalue("SELECT MAX(version) FROM ScheduleHistory WHERE version > 0", default=None)

    def latest_history_row(self) -> Optional[Dict[str, Any]]:
        return self.fetchone(
            f"SELECT {HISTORY_HEADER_COLUMNS} FROM ScheduleHistory WHERE version > 0 ORDER BY version DESC LIMIT 1"
        )

    def get_history_row(self, version: int) -> Optional[Dict[str, Any]]:
        return self.fetchone(
            f"SELECT {HISTORY_HEADER_COLUMNS} FROM ScheduleHistory WHERE version = ?",
            (int(version),),
        )

    def get_history_document_column(self, version: int, column: str) -> Optional[str]:
        if column not in _HISTORY_DOCUMENT_COLUMNS:
            raise ValueError(f"Unknown ScheduleHistory document column: {column}")
        row = self.fetchone(
            f"SELECT {column} FROM ScheduleHistory WHERE version = ?",
            (int(version),),
        )
        if row is None:
            raise KeyError(f"ScheduleHistory version {version} not found")
        return row[column]

    def count_scoped_gantt_nodes(self, version: int, scoped_batch_ids: Collection[str]) -> int:
        """窄时间窗工作区首屏节点计数：按 ``scoped_batch_ids`` 覆盖索引计数并与 ``ScheduleCriticalChain`` 关键链任务号取并集去重。"""
        ver = int(version)
        row = self.conn.execute(
            """
            WITH scoped_batches(batch_id) AS (
                SELECT value FROM json_each(?)
            ),
            critical_tasks(task_ref) AS (
                SELECT c.value
                FROM ScheduleCriticalChain cc
                CROSS JOIN json_each(cc.critical_task_refs_json) AS c
                WHERE cc.version = ?
            )
            SELECT COUNT(*)
            FROM (
                SELECT s.task_ref
                FROM Schedule s
                WHERE s.version = ? AND s.batch_id IN (SELECT batch_id FROM scoped_batches)
                UNION
                SELECT s.task_ref
                FROM critical_tasks ct
                CROSS JOIN Schedule s ON s.task_ref = ct.task_ref AND s.version = ?
            )
            """,
            (json.dumps(list(scoped_batch_ids)), ver, ver, ver),
        ).fetchone()
        return int(row[0])

    def list_gantt_graph_rows(
        self,
        version: int,
        *,
        scoped_batch_ids: Optional[Collection[str]] = None,
        critical_task_refs: Collection[str],
        include_reservations: bool = False,
    ) -> List[Dict[str, Any]]:
        """按发布行序（``s.id ASC``）读取正式版 ``version`` 甘特关系图节点列；指定 ``scoped_batch_ids`` 时仅读命中批次与关键链并集。"""
        ver = int(version)
        columns = _GANTT_NODE_RESERVATION_COLUMNS if include_reservations else _GANTT_NODE_COLUMNS
        if scoped_batch_ids is None:
            return self.fetchall(
                f"SELECT {columns} FROM Schedule s WHERE s.version = ? ORDER BY s.id ASC",
                (ver,),
            )
        batches = list(dict.fromkeys(scoped_batch_ids))
        critical = list(dict.fromkeys(critical_task_refs))
        return self.fetchall(
            f"""
            WITH target_ids(id) AS (
                SELECT s.id
                FROM Schedule s
                WHERE s.version = ? AND s.batch_id IN (SELECT value FROM json_each(?))
                UNION
                SELECT s.id
                FROM json_each(?) AS ct
                CROSS JOIN Schedule s ON s.task_ref = ct.value AND s.version = ?
            )
            SELECT {columns}
            FROM target_ids t
            CROSS JOIN Schedule s ON s.id = t.id
            ORDER BY s.id ASC
            """,
            (ver, json.dumps(batches), json.dumps(critical), ver),
        )

    def list_schedule_window_seed_rows(
        self,
        *,
        version: int,
        window: LocalWindow,
        extra_operation_refs: Collection[str] = (),
    ) -> List[Dict[str, Any]]:
        """窗口内计划行仅需计总数、起止跨度与续页游标的 6 个窄列，不联设备与人员表。"""
        if extra_operation_refs:
            cte_sql, cte_params = _window_matched_ops_cte(version, window, extra_operation_refs)
            return self.fetchall(
                f"{cte_sql} SELECT {_WINDOW_SEED_COLUMNS} FROM matched_ops mo "
                "CROSS JOIN Schedule s ON s.version = ? AND s.operation_ref = mo.operation_ref "
                "ORDER BY s.start_us ASC, s.id ASC",
                (*cte_params, int(version)),
            )
        where_sql, params = _range_where(version, window)
        return self.fetchall(
            f"SELECT {_WINDOW_SEED_COLUMNS} FROM Schedule s WHERE {where_sql} ORDER BY s.start_us ASC, s.id ASC",
            tuple(params),
        )

    def list_schedule_rows(
        self,
        *,
        version: int,
        window: Optional[LocalWindow] = None,
        page: Optional[Tuple[Tuple[int, int], int]] = None,
        extra_operation_refs: Collection[str] = (),
    ) -> List[Dict[str, Any]]:
        if window is not None and extra_operation_refs:
            cte_sql, params = _window_matched_ops_cte(version, window, extra_operation_refs)
            params.append(int(version))
            where_sql, limit_sql = "", ""
            if page is not None:
                (start_us, row_id), limit = page
                where_sql, limit_sql = "WHERE (s.start_us, s.id) >= (?, ?)", "LIMIT ?"
                params.extend((int(start_us), int(row_id), int(limit)))
            return self.fetchall(
                f"{cte_sql} SELECT {_SCHEDULE_SELF_CONTAINED_COLUMNS} FROM matched_ops mo "
                "CROSS JOIN Schedule s ON s.version = ? AND s.operation_ref = mo.operation_ref "
                f"{where_sql} ORDER BY s.start_us ASC, s.id ASC {limit_sql}",
                tuple(params),
            )
        where_sql, params = _range_where(version, window)
        limit_sql = ""
        if page is not None:
            (start_us, row_id), limit = page
            where_sql += " AND (s.start_us, s.id) >= (?, ?)"
            params.extend((int(start_us), int(row_id), int(limit)))
            limit_sql = "LIMIT ?"
        return self.fetchall(
            f"SELECT {_SCHEDULE_SELF_CONTAINED_COLUMNS} FROM Schedule s "
            f"WHERE {where_sql} ORDER BY s.start_us ASC, s.id ASC {limit_sql}",
            tuple(params),
        )

    def get_schedule_page_anchor(
        self,
        *,
        version: int,
        offset: int,
    ) -> Tuple[int, int]:
        """无时间窗整版分页：沿覆盖索引 idx_schedule_version_page(version, start_us, id) 单行定位当页锚点。"""
        row = self.conn.execute(
            "SELECT start_us, id FROM Schedule WHERE version = ? ORDER BY start_us ASC, id ASC LIMIT 1 OFFSET ?",
            (int(version), int(offset)),
        ).fetchone()
        assert row is not None
        return (int(row[0]), int(row[1]))

    def list_schedule_resource_labels(self, *, version: int) -> List[Dict[str, Any]]:
        """正式版本 ``version`` 每条排程行的任务身份与这一版记下的设备、人员名称，只读 Schedule 三列，不联活表。"""
        return self.fetchall(
            "SELECT task_ref, machine_label, operator_label FROM Schedule WHERE version = ?", (version,)
        )

    def window_count_and_batch_ids(
        self,
        *,
        version: int,
        window: LocalWindow,
        extra_operation_refs: Collection[str] = (),
    ) -> Tuple[int, Set[str]]:
        """窄窗甘特仅需窗口内去重工序行数与批次集合，按批次聚合计数。"""
        if extra_operation_refs:
            cte_sql, cte_params = _window_matched_ops_cte(version, window, extra_operation_refs)
            rows = self.conn.execute(
                f"""
                {cte_sql}
                SELECT s.batch_id, COUNT(*)
                FROM matched_ops mo
                CROSS JOIN Schedule s ON s.version = ? AND s.operation_ref = mo.operation_ref
                GROUP BY s.batch_id
                """,
                (*cte_params, int(version)),
            ).fetchall()
            return sum(row[1] for row in rows), {row[0] for row in rows}
        start_us, end_us = window.bounds_us
        rows = self.conn.execute(
            """
            SELECT batch_id, COUNT(*)
            FROM (
                SELECT batch_id FROM Schedule
                WHERE version = ? AND is_point_event = 0 AND start_us < ? AND end_us > ?
                UNION ALL
                SELECT batch_id FROM Schedule
                WHERE version = ? AND is_point_event = 1 AND start_us >= ? AND start_us < ?
            )
            GROUP BY batch_id
            """,
            (int(version), end_us, start_us, int(version), start_us, end_us),
        ).fetchall()
        return sum(row[1] for row in rows), {row[0] for row in rows}

    def read_baseline_summary(
        self,
        *,
        base_version: int,
        selected_version: int,
        window: Optional[LocalWindow],
        base_extra_ops: Collection[str] = (),
        selected_extra_ops: Collection[str] = (),
    ) -> Tuple[int, List[Dict[str, Any]], List[Dict[str, Any]]]:
        """原安排对照窄摘要：单条 ``WITH visible_ops`` SQL 直接关联两侧并返回 ``(可见工序对总数, 窗外当前侧资源行, 可见原安排冻结资源行)``。"""
        cte_sql, cte_params = _visible_ops_cte(
            base_version,
            selected_version,
            window,
            base_extra_ops=base_extra_ops,
            selected_extra_ops=selected_extra_ops,
        )
        if window is None:
            raw_rows = self.conn.execute(
                f"""
                {cte_sql}
                SELECT b.id IS NOT NULL,
                       b.machine_id, b.machine_ref, b.machine_label,
                       b.operator_id, b.operator_ref, b.operator_label,
                       b.supplier_id, b.supplier_ref, b.supplier_label
                FROM visible_ops v
                LEFT JOIN Schedule b ON b.version = ? AND b.operation_ref = v.operation_ref
                ORDER BY v.operation_ref ASC
                """,
                (*cte_params, int(base_version)),
            ).fetchall()
            before_rows = [dict(zip(_RESOURCE_SUMMARY_KEYS, row[1:10])) for row in raw_rows if row[0]]
            return len(raw_rows), [], before_rows
        start_us, end_us = window.bounds_us
        extra_exclude_sql = " AND a.operation_ref NOT IN (SELECT value FROM json_each(?))" if selected_extra_ops else ""
        params: List[Any] = [
            *cte_params,
            int(base_version),
            int(selected_version),
            end_us,
            start_us,
            start_us,
            end_us,
        ]
        if selected_extra_ops:
            params.append(json.dumps(list(selected_extra_ops)))
        raw_rows = self.conn.execute(
            f"""
            {cte_sql}
            SELECT b.id IS NOT NULL,
                   b.machine_id, b.machine_ref, b.machine_label,
                   b.operator_id, b.operator_ref, b.operator_label,
                   b.supplier_id, b.supplier_ref, b.supplier_label,
                   a.id IS NOT NULL,
                   a.machine_id, a.machine_ref, a.machine_label,
                   a.operator_id, a.operator_ref, a.operator_label,
                   a.supplier_id, a.supplier_ref, a.supplier_label
            FROM visible_ops v
            LEFT JOIN Schedule b ON b.version = ? AND b.operation_ref = v.operation_ref
            LEFT JOIN Schedule a ON a.version = ? AND a.operation_ref = v.operation_ref
                AND NOT {range_overlap_sql("a")}{extra_exclude_sql}
            ORDER BY v.operation_ref ASC
            """,
            tuple(params),
        ).fetchall()
        before_rows = [dict(zip(_RESOURCE_SUMMARY_KEYS, row[1:10])) for row in raw_rows if row[0]]
        out_of_scope_after_rows = [dict(zip(_RESOURCE_SUMMARY_KEYS, row[11:20])) for row in raw_rows if row[10]]
        return len(raw_rows), out_of_scope_after_rows, before_rows

    def page_baseline_pairs(
        self,
        *,
        base_version: int,
        selected_version: int,
        window: Optional[LocalWindow],
        offset: int,
        limit: int,
        base_extra_ops: Collection[str] = (),
        selected_extra_ops: Collection[str] = (),
    ) -> Tuple[int, List[str], Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
        """按 ``operation_ref ASC`` 下推原安排对比分页，仅对当页工序按 ``(operation_ref, version)`` 无窗回连两侧行。"""
        cte_sql, cte_params = _visible_ops_cte(
            base_version,
            selected_version,
            window,
            base_extra_ops=base_extra_ops,
            selected_extra_ops=selected_extra_ops,
        )
        total = int(
            self.conn.execute(
                cte_sql + " SELECT COUNT(*) FROM visible_ops",
                tuple(cte_params),
            ).fetchone()[0]
        )
        if total == 0 or offset >= total:
            return total, [], {}, {}
        paged_refs = [
            row[0]
            for row in self.conn.execute(
                cte_sql + " SELECT operation_ref FROM visible_ops ORDER BY operation_ref ASC LIMIT ? OFFSET ?",
                (*cte_params, int(limit), int(offset)),
            ).fetchall()
        ]
        ops_json = json.dumps(paged_refs)
        before_rows = self.fetchall(
            f"""
            SELECT {_SCHEDULE_SELF_CONTAINED_COLUMNS}
            FROM json_each(?) AS p
            CROSS JOIN Schedule s ON s.operation_ref = p.value AND s.version = ?
            """,
            (ops_json, int(base_version)),
        )
        after_rows = self.fetchall(
            f"""
            SELECT {_SCHEDULE_SELF_CONTAINED_COLUMNS}
            FROM json_each(?) AS p
            CROSS JOIN Schedule s ON s.operation_ref = p.value AND s.version = ?
            """,
            (ops_json, int(selected_version)),
        )
        return (
            total,
            paged_refs,
            {row["operation_ref"]: row for row in before_rows},
            {row["operation_ref"]: row for row in after_rows},
        )

    def get_schedule_row_by_task_ref(
        self,
        version: int,
        task_ref: str,
    ) -> Optional[Dict[str, Any]]:
        return self.fetchone(
            f"""
            SELECT {_SCHEDULE_SELF_CONTAINED_COLUMNS}
            FROM Schedule s
            WHERE s.version = ? AND s.task_ref = ?
            LIMIT 1
            """,
            (version, task_ref),
        )

    def list_planned_machine_spans_between(
        self,
        *,
        version: int,
        machine_ids: Iterable[str],
        start: datetime,
        end: datetime,
        limit: int,
    ) -> List[Dict[str, Any]]:
        """当前版本 ``basis_kind = 'planned'`` 的在用计划行里排在 ``machine_ids``（调用方已去重的设备编号集合）上、
        与半开时间窗 ``[start, end)`` 两端严格交叠的正时长行：只读 Schedule 自己的设备与起止微秒，不连人员、批次与批次工序。
        零时长点事件与已退出在用的行在 SQL 里即排除，不读出也不计入 ``limit``；最多返回 ``limit + 1`` 行供调用方判超限。"""
        start_us, end_us = datetime_to_us(start), datetime_to_us(end)
        return self.fetchall(
            "SELECT s.machine_id, s.start_us, s.end_us "
            "FROM json_each(?) AS m "
            "CROSS JOIN Schedule s ON s.version = ? AND s.machine_id = m.value "
            "AND " + planned_machine_span_predicate("s.") + " "
            "AND s.end_us > ? AND s.start_us < ? "
            "AND " + in_use_schedule_row_sql("s") + " "
            "LIMIT ?",
            (json.dumps(list(machine_ids)), version, start_us, end_us, limit + 1),
        )

    def list_utilization_operation_rows(
        self,
        *,
        version: int,
        start: datetime,
        end: datetime,
        limit: int,
    ) -> List[Dict[str, Any]]:
        """当前版本在用自制工序里，非执行种子正时长计划区间与半开窗 ``[start, end)`` 相交或存在冻结历史段与窗口
        正交的排程行（按 ``operation_ref`` 去重，外协、点事件与已退出在用的行在 SQL 层即排除，不计入 ``limit``）；
        最多返回 ``limit + 1`` 行供调用方按工序数判超限。"""
        normalized = int(version)
        start_us, end_us = datetime_to_us(start), datetime_to_us(end)
        in_use = in_use_schedule_row_sql("s")
        return self.fetchall(
            "WITH matched_ops(operation_ref) AS ("
            "SELECT s.operation_ref FROM Schedule s "
            "WHERE s.version = ? AND s.source = 'internal' "
            "AND s.basis_kind <> 'execution_seed' AND s.is_point_event = 0 "
            "AND s.start_us < ? AND s.end_us > ? "
            f"AND {in_use} "
            "UNION "
            "SELECT f.operation_ref FROM ScheduleFrozenSegments f "
            "JOIN Schedule s ON s.version = f.version AND s.operation_ref = f.operation_ref "
            "WHERE f.version = ? AND f.end_us > ? AND f.start_us < ? "
            f"AND s.source = 'internal' AND {in_use}"
            ") "
            "SELECT s.operation_ref, s.source, s.retention_reason, "
            "s.start_us, s.end_us, "
            "s.machine_id, s.machine_ref, s.machine_label, "
            "s.operator_id, s.operator_ref, s.operator_label "
            "FROM matched_ops mo "
            "CROSS JOIN Schedule s ON s.version = ? AND s.operation_ref = mo.operation_ref "
            "ORDER BY s.start_us ASC, s.id ASC "
            "LIMIT ?",
            (normalized, end_us, start_us, normalized, start_us, end_us, normalized, limit + 1),
        )

    def _list_live_batch_delivery_facts(
        self,
        *,
        version: int,
        where_sql: str,
        where_params: Sequence[Any],
        order_by: str,
    ) -> List[Dict[str, Any]]:
        """共享的逐批实时交付事实读取原语（超期报表与值班台交期风险同源）。

        每条返回活表当前批次头（含永久 ``batch_ref`` 与当前 ``due_date``）、在用底盘标志、当下活表工序数与
        当前正式版已排工序数、版本待料工序数、部分最晚计划结束微秒，以及整批完工时刻 ``finish_us`` 与依据
        ``finish_basis``（整批有效实绩完工优先于在用底盘全部活工序排齐的计划完工）。"""
        ver = int(version)
        sql = f"""
            WITH planned AS (
              SELECT
                r_batch.ref AS batch_ref,
                b.batch_id AS batch_id,
                b.part_no AS part_no,
                b.part_name AS part_name,
                b.quantity AS quantity,
                b.priority AS priority,
                CAST(b.due_date AS TEXT) AS due_date,
                CASE
                  WHEN b.batch_id IN ({ACTIVE_CHASSIS_BATCH_IDS_SQL}) THEN 1
                  ELSE 0
                END AS in_active_chassis,
                COUNT(bo.id) AS operation_count,
                COUNT(s.id) AS scheduled_operation_count,
                MAX(s.end_us) AS partial_finish_us,
                (
                  SELECT COUNT(*)
                  FROM ScheduleDeferredOperations d
                  WHERE d.version = ? AND d.batch_ref = r_batch.ref
                ) AS deferred_operation_count,
                CASE
                  WHEN COUNT(bo.id) > 0 AND COUNT(s.id) = COUNT(bo.id)
                  THEN MAX(s.end_us)
                END AS raw_max_end_us
              FROM Batches b
              JOIN WorkbenchEntityRefs r_batch
                ON r_batch.kind = 'batch' AND r_batch.active = 1 AND r_batch.entity_key = b.batch_id
              LEFT JOIN BatchOperations bo ON bo.batch_id = b.batch_id
              LEFT JOIN WorkbenchPlanSourceRefs r ON r.active = 1 AND r.source_key = CAST(bo.id AS TEXT)
              LEFT JOIN Schedule s ON s.version = ? AND s.operation_ref = r.ref
              WHERE {where_sql}
              GROUP BY b.batch_id
            )
            SELECT p.batch_ref, p.batch_id, p.part_no, p.part_name, p.quantity, p.priority, p.due_date,
                   p.in_active_chassis, p.operation_count, p.scheduled_operation_count,
                   p.deferred_operation_count,
                   CASE WHEN p.in_active_chassis = 1 THEN p.partial_finish_us END AS partial_finish_us,
                   CASE WHEN p.in_active_chassis = 1 THEN p.raw_max_end_us END AS max_end_us,
                   CASE WHEN ex.op_cnt = ex.done_cnt
                        THEN ex.last_actual_end END AS actual_end
            FROM planned p
            LEFT JOIN ({
            batch_execution_summary_sql("o.batch_id IN (SELECT batch_id FROM planned)")
        }) ex ON ex.batch_id = p.batch_id
            ORDER BY {order_by}
        """
        rows = self.fetchall(sql, (ver, ver, ver, *where_params))
        for row in rows:
            row["in_active_chassis"] = bool(row["in_active_chassis"])
            max_end_us, actual_end = row.pop("max_end_us"), row.pop("actual_end")
            if actual_end is not None:
                row["finish_us"], row["finish_basis"] = datetime_to_us(datetime.fromisoformat(actual_end)), "actual"
            elif max_end_us is not None:
                row["finish_us"], row["finish_basis"] = max_end_us, "planned"
            else:
                row["finish_us"], row["finish_basis"] = None, None
        return rows

    def list_overdue_base_rows(
        self,
        *,
        version: int,
    ) -> List[Dict[str, Any]]:
        """当前正式计划 ``version`` 的超期底稿：全部填了交期的活批次（含已结案实绩与范围外未排程超期）。"""
        return self._list_live_batch_delivery_facts(
            version=version,
            where_sql="b.due_date IS NOT NULL",
            where_params=(),
            order_by="p.due_date ASC, p.batch_id ASC",
        )

    def list_active_chassis_delivery_facts(
        self,
        *,
        version: int,
    ) -> List[Dict[str, Any]]:
        """当前正式计划 ``version`` 在用底盘批次的逐批实时交付事实（含未填交期与整批待料，不含已删/已撤出批次）。"""
        ver = int(version)
        return self._list_live_batch_delivery_facts(
            version=ver,
            where_sql=f"b.batch_id IN ({ACTIVE_CHASSIS_BATCH_IDS_SQL})",
            where_params=(ver,),
            order_by="p.batch_id ASC",
        )

    def get_active_chassis_delivery_fact(
        self,
        *,
        version: int,
        batch_ref: str,
    ) -> Optional[Dict[str, Any]]:
        """单批在用底盘实时交付事实（批次已删除、已撤出或不在当前正式计划在用底盘时返回 None）。"""
        ver = int(version)
        rows = self._list_live_batch_delivery_facts(
            version=ver,
            where_sql=f"r_batch.ref = ? AND b.batch_id IN ({ACTIVE_CHASSIS_BATCH_IDS_SQL})",
            where_params=(batch_ref, ver),
            order_by="p.batch_id ASC",
        )
        return rows[0] if rows else None
