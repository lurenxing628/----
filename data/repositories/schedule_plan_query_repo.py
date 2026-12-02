from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Collection, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from core.models.schedule_plan_resolution import ScheduleTimeSpanRow
from core.shared.local_datetime import LocalWindow, datetime_to_us, us_to_datetime

from .base_repo import BaseRepository
from .sqlite_rows import batch_execution_summary_sql

HISTORY_HEADER_COLUMNS = (
    "version, plan_ref, +schedule_time AS schedule_time, adopted_at, "
    "batch_count, op_count, request_key, declared_operator, "
    "application_operator, reason, source_kind, source_ref, source_label, run_ref, "
    "draft_ref, accepted_at, finished_at, baseline_version, baseline_ref, "
    "baseline_kind, baseline_captured_at, baseline_captured_task_count, "
    "plan_start_time, plan_end_time, end_includes_point, gantt_node_count"
)

_ADOPTION_AUDIT_H_COLUMNS = (
    "h.version, h.plan_ref, h.adopted_at, h.declared_operator, h.application_operator, h.reason"
)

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
    """Official adoption entry joined to ScheduleHistory and WorkbenchCommandReceipts via plan_version/receipt_ref.

    Frozen-baseline checks in candidate and trial adoption together with monotonic official version advancement
    guarantee at most 1 row per candidate_ref / scenario_ref on the official timeline. ``source_kind`` is emitted
    as a SQL literal from the static map so SQLite matches the partial adoption indexes.
    """
    ref_column, history_columns_sql = _ADOPTION_ENTRY_SPEC[source_kind]
    row = conn.execute(
        f"SELECT e.receipt_ref, e.request_key, r.committed_at_utc, "
        f"{history_columns_sql} "
        f"FROM WorkbenchHistoryEntries e "
        f"JOIN ScheduleHistory h ON h.version = e.plan_version "
        f"JOIN WorkbenchCommandReceipts r ON r.receipt_ref = e.receipt_ref "
        f"WHERE e.timeline = 'official' AND e.source_kind = '{source_kind}' AND e.{ref_column} = ? "
        f"LIMIT 1",
        (ref_value,),
    ).fetchone()
    return None if row is None else dict(row)

_HISTORY_DOCUMENT_COLUMNS = frozenset({
    "algorithm_json",
    "material_policy_json",
    "deferred_operation_ids_json",
    "operation_effort_json",
})


def schedule_row_columns(plan_alias: str) -> str:
    """计划读取的 Schedule 行列清单：任务身份与工序属性取任务行 ``s``；计划安排（起止、点事件与设备、人员、外协）
    取 ``plan_alias`` 那一行，现用名称取按它联出的 ``m`` / ``op``（``live_name_joins``）。"""
    p = plan_alias
    return (
        "s.id, s.id AS schedule_id, s.version, s.task_ref, s.op_id, s.operation_ref, "
        f"{p}.start_time, {p}.end_time, {p}.start_us, {p}.end_us, {p}.is_point_event, "
        "s.batch_id, s.batch_priority, s.piece_id, s.seq, "
        "s.op_type_name, s.op_type_ref, s.op_type_label, s.source, "
        "s.setup_hours, s.unit_hours, s.quantity, s.remaining_quantity, s.batch_quantity, "
        "s.quantity_basis, s.quantity_reason, "
        f"{p}.machine_id, {p}.machine_ref, {p}.machine_label, "
        f"{p}.operator_id, {p}.operator_ref, {p}.operator_label, "
        f"{p}.supplier_id, {p}.supplier_ref, {p}.supplier_label, "
        "s.lock_status, s.basis_kind, +s.created_at AS created_at, "
        "m.name AS machine_name, op.name AS operator_name"
    )


def live_name_joins(plan_alias: str) -> str:
    """按 ``plan_alias`` 那一行的设备、人员联出现用名称（``schedule_row_columns`` 的 ``m`` / ``op``）。"""
    return (
        f"LEFT JOIN Machines m ON m.machine_id = {plan_alias}.machine_id "
        f"LEFT JOIN Operators op ON op.operator_id = {plan_alias}.operator_id"
    )


_SCHEDULE_SELF_CONTAINED_COLUMNS = schedule_row_columns("s")

_SCHEDULE_FROZEN_COLUMNS = (
    "s.id, s.id AS schedule_id, s.version, s.task_ref, s.op_id, s.operation_ref, "
    "s.start_time, s.end_time, s.start_us, s.end_us, s.is_point_event, "
    "s.batch_id, s.batch_priority, s.piece_id, s.seq, "
    "s.op_type_name, s.op_type_ref, s.op_type_label, s.source, "
    "s.setup_hours, s.unit_hours, s.quantity, s.remaining_quantity, s.batch_quantity, "
    "s.quantity_basis, s.quantity_reason, "
    "s.machine_id, s.machine_ref, s.machine_label, "
    "s.operator_id, s.operator_ref, s.operator_label, "
    "s.supplier_id, s.supplier_ref, s.supplier_label, "
    "s.lock_status, s.basis_kind, +s.created_at AS created_at"
)

_WINDOW_SEED_COLUMNS = "s.id, s.operation_ref, s.source, s.basis_kind, s.start_us, s.end_us"

_SCHEDULE_LIVE_JOINS = "FROM Schedule s " + live_name_joins("s")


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


def _visible_ops_cte(
    base_version: int, selected_version: int, window: Optional[LocalWindow]
) -> Tuple[str, List[Any]]:
    """两版之间至少一侧落在请求时间窗内的去重 ``operation_ref`` 集合（无窗时为两版全集）。

    有时间窗时拆为单版本正区间与点事件分路 ``UNION``，命中 ``idx_schedule_version_span`` /
    ``idx_schedule_version_page`` 并在 ``UNION`` 中按 ``operation_ref`` 去重。
    """
    if window is None:
        return (
            "WITH visible_ops(operation_ref) AS ("
            "SELECT operation_ref FROM Schedule WHERE version = ? "
            "UNION "
            "SELECT operation_ref FROM Schedule WHERE version = ?"
            ")",
            [int(base_version), int(selected_version)],
        )
    start_us, end_us = window.bounds_us
    return (
        "WITH visible_ops(operation_ref) AS ("
        "SELECT operation_ref FROM Schedule "
        "WHERE version = ? AND is_point_event = 0 AND start_us < ? AND end_us > ? "
        "UNION "
        "SELECT operation_ref FROM Schedule "
        "WHERE version = ? AND is_point_event = 1 AND start_us >= ? AND start_us < ? "
        "UNION "
        "SELECT operation_ref FROM Schedule "
        "WHERE version = ? AND is_point_event = 0 AND start_us < ? AND end_us > ? "
        "UNION "
        "SELECT operation_ref FROM Schedule "
        "WHERE version = ? AND is_point_event = 1 AND start_us >= ? AND start_us < ?"
        ")",
        [
            int(base_version), end_us, start_us,
            int(base_version), start_us, end_us,
            int(selected_version), end_us, start_us,
            int(selected_version), start_us, end_us,
        ],
    )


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

    def get_gantt_graph_json(self, version: int) -> Optional[str]:
        return self.fetchvalue(
            "SELECT gantt_graph_json FROM ScheduleHistory WHERE version = ?",
            (int(version),),
            default=None,
        )

    def count_scoped_gantt_nodes(self, version: int, scoped_batch_ids: Collection[str]) -> int:
        """窄时间窗工作区首屏节点计数：仅展开 ``critical_task_refs`` 走 ``Schedule(task_ref)`` 唯一索引并入关键链批次，
        与 ``scoped_batch_ids`` 做 ``UNION`` 去重后经 ``BatchOperations(batch_id)`` 与 ``Schedule(version, op_id)``
        唯一覆盖索引统计工序节点数，免拉取并解码整列 ``gantt_graph_json``。"""
        ver = int(version)
        row = self.conn.execute(
            """
            WITH target_batches(batch_id) AS (
                SELECT value FROM json_each(?)
                UNION
                SELECT s.batch_id
                FROM ScheduleHistory h
                CROSS JOIN json_each(h.gantt_graph_json, '$.critical_task_refs') AS c
                CROSS JOIN Schedule s ON s.task_ref = c.value AND s.version = h.version
                WHERE h.version = ?
            )
            SELECT COUNT(*)
            FROM target_batches tb
            CROSS JOIN BatchOperations bo ON bo.batch_id = tb.batch_id
            CROSS JOIN Schedule s ON s.version = ? AND s.op_id = bo.id
            """,
            (json.dumps(list(scoped_batch_ids)), ver, ver),
        ).fetchone()
        return int(row[0])

    def list_schedule_window_seed_rows(
        self,
        *,
        version: int,
        window: Optional[LocalWindow],
    ) -> List[Dict[str, Any]]:
        """窗口内计划行仅需计总数、起止跨度、续页游标与执行种子扫描的 6 个窄列，不联设备与人员表。"""
        where_sql, params = _range_where(version, window)
        return self.fetchall(
            f"""
            SELECT {_WINDOW_SEED_COLUMNS}
            FROM Schedule s
            WHERE {where_sql}
            ORDER BY s.start_us ASC, s.id ASC
            """,
            tuple(params),
        )

    def list_schedule_rows(
        self,
        *,
        version: int,
        window: Optional[LocalWindow] = None,
        page: Optional[Tuple[Tuple[int, int], int]] = None,
    ) -> List[Dict[str, Any]]:
        where_sql, params = _range_where(version, window)
        limit_sql = ""
        if page is not None:
            (start_us, row_id), limit = page
            where_sql += " AND (s.start_us, s.id) >= (?, ?)"
            params.extend((int(start_us), int(row_id), int(limit)))
            limit_sql = "LIMIT ?"
        return self.fetchall(
            f"""
            SELECT {_SCHEDULE_SELF_CONTAINED_COLUMNS}
            {_SCHEDULE_LIVE_JOINS}
            WHERE {where_sql}
            ORDER BY s.start_us ASC, s.id ASC
            {limit_sql}
            """,
            tuple(params),
        )

    def window_count_and_batch_ids(
        self, *, version: int, window: LocalWindow
    ) -> Tuple[int, Set[str]]:
        """窄窗甘特仅需窗口内工序行数与去重批次集合，分路 ``UNION ALL`` 走索引并在 SQL 按批次聚合计数。"""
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
    ) -> Tuple[int, List[Dict[str, Any]], List[Dict[str, Any]]]:
        """原安排对照窄摘要：单条 ``WITH visible_ops`` SQL 直接关联两侧并返回 ``(可见工序对总数, 窗外当前侧资源行, 可见原安排冻结资源行)``。"""
        cte_sql, cte_params = _visible_ops_cte(base_version, selected_version, window)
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
            before_rows = [
                {
                    "machine_id": row[1],
                    "machine_ref": row[2],
                    "machine_label": row[3],
                    "operator_id": row[4],
                    "operator_ref": row[5],
                    "operator_label": row[6],
                    "supplier_id": row[7],
                    "supplier_ref": row[8],
                    "supplier_label": row[9],
                }
                for row in raw_rows
                if row[0]
            ]
            return len(raw_rows), [], before_rows
        start_us, end_us = window.bounds_us
        raw_rows = self.conn.execute(
            f"""
            {cte_sql}
            SELECT b.id IS NOT NULL,
                   b.machine_id, b.machine_ref, b.machine_label,
                   b.operator_id, b.operator_ref, b.operator_label,
                   b.supplier_id, b.supplier_ref, b.supplier_label,
                   a.id IS NOT NULL,
                   a.machine_id, m.name,
                   a.operator_id, op.name,
                   a.supplier_id, a.supplier_ref, a.supplier_label
            FROM visible_ops v
            LEFT JOIN Schedule b ON b.version = ? AND b.operation_ref = v.operation_ref
            LEFT JOIN Schedule a ON a.version = ? AND a.operation_ref = v.operation_ref
                AND NOT {range_overlap_sql("a")}
            {live_name_joins("a")}
            ORDER BY v.operation_ref ASC
            """,
            (*cte_params, int(base_version), int(selected_version), end_us, start_us, start_us, end_us),
        ).fetchall()
        before_rows = []
        out_of_scope_after_rows = []
        for row in raw_rows:
            if row[0]:
                before_rows.append(
                    {
                        "machine_id": row[1],
                        "machine_ref": row[2],
                        "machine_label": row[3],
                        "operator_id": row[4],
                        "operator_ref": row[5],
                        "operator_label": row[6],
                        "supplier_id": row[7],
                        "supplier_ref": row[8],
                        "supplier_label": row[9],
                    }
                )
            if row[10]:
                out_of_scope_after_rows.append(
                    {
                        "machine_id": row[11],
                        "machine_name": row[12],
                        "operator_id": row[13],
                        "operator_name": row[14],
                        "supplier_id": row[15],
                        "supplier_ref": row[16],
                        "supplier_label": row[17],
                    }
                )
        return len(raw_rows), out_of_scope_after_rows, before_rows

    def page_baseline_pairs(
        self,
        *,
        base_version: int,
        selected_version: int,
        window: Optional[LocalWindow],
        offset: int,
        limit: int,
    ) -> Tuple[int, List[str], Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
        """按 ``operation_ref ASC`` 下推原安排对比分页，仅对当页工序按 ``(operation_ref, version)`` 无窗回连两侧行。"""
        cte_sql, cte_params = _visible_ops_cte(base_version, selected_version, window)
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
            SELECT {_SCHEDULE_FROZEN_COLUMNS}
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
            {live_name_joins("s")}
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
            {_SCHEDULE_LIVE_JOINS}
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
        """当前版本 ``basis_kind = 'planned'`` 的计划行里排在 ``machine_ids``（调用方已去重的设备编号集合）上、
        与半开时间窗 ``[start, end)`` 两端严格交叠的正时长行：只读 Schedule 自己的设备与起止微秒，不连人员、批次与批次工序。
        零时长点事件不占设备时长，在 SQL 里就排除，不读出也不计入 ``limit``；最多返回 ``limit + 1`` 行供调用方判超限。"""
        start_us, end_us = datetime_to_us(start), datetime_to_us(end)
        return self.fetchall(
            "SELECT s.machine_id, s.start_us, s.end_us "
            "FROM json_each(?) AS m "
            "CROSS JOIN Schedule s ON s.version = ? AND s.machine_id = m.value "
            "AND s.basis_kind = 'planned' AND s.is_point_event = 0 "
            "AND s.end_us > ? AND s.start_us < ? "
            "LIMIT ?",
            (json.dumps(list(machine_ids)), version, start_us, end_us, limit + 1),
        )

    def list_overdue_base_rows(
        self,
        *,
        version: int,
    ) -> List[Dict[str, Any]]:
        """填了交期的批次，各带 ``finish_dt`` 与它的依据 ``finish_basis``：凡按台账整批有效完工（无论是否仍排在该版本内
        或已结案退出）均优先取最晚实际完工，依据是 ``"actual"``；否则批次全部工序都在该版本排齐时取最晚结束时刻即计划
        完工（零工时点事件开工即完工，照样计入），依据是 ``"planned"``；其余（未排程，或仅部分工序已排、仍有待料/未排
        工序）两者都是 None，过交期后按未排程超期单列。"""
        sql = f"""
            WITH planned AS (
              SELECT
                b.batch_id AS batch_id,
                b.part_no AS part_no,
                b.part_name AS part_name,
                b.quantity AS quantity,
                CAST(b.due_date AS TEXT) AS due_date,
                CASE
                  WHEN COUNT(bo.id) > 0 AND COUNT(s.op_id) = COUNT(bo.id)
                  THEN MAX(s.end_us)
                END AS max_end_us
              FROM Batches b
              LEFT JOIN BatchOperations bo ON bo.batch_id = b.batch_id
              LEFT JOIN Schedule s ON s.op_id = bo.id AND s.version = ?
              WHERE b.due_date IS NOT NULL AND TRIM(CAST(b.due_date AS TEXT)) <> ''
              GROUP BY b.batch_id
            )
            SELECT p.batch_id, p.part_no, p.part_name, p.quantity, p.due_date, p.max_end_us,
                   CASE WHEN ex.op_cnt = ex.done_cnt
                        THEN ex.last_actual_end END AS actual_end
            FROM planned p
            LEFT JOIN ({batch_execution_summary_sql(
                "o.batch_id IN (SELECT batch_id FROM planned)"
            )}) ex ON ex.batch_id = p.batch_id
            ORDER BY p.due_date ASC, p.batch_id ASC
        """
        rows = self.fetchall(sql, (int(version),))
        for row in rows:
            max_end_us, actual_end = row.pop("max_end_us"), row.pop("actual_end")
            if actual_end is not None:
                row["finish_dt"], row["finish_basis"] = datetime.fromisoformat(actual_end), "actual"
            elif max_end_us is not None:
                row["finish_dt"], row["finish_basis"] = us_to_datetime(max_end_us), "planned"
            else:
                row["finish_dt"], row["finish_basis"] = None, None
        return rows
