"""现场（报工文件 / 现场工作台）只读事实：可用设备人员索引、计划结合 OperationExecutionStates 的双口径汇总与索引真分页。

现场任务按两种范围读所选正式计划的任务行，调用方用 ``archived`` 选择：

- 在用（``archived=False``）：只认仍在用的任务行，工序身份有效（连到它的活表工序与批次），所在批次没有在这一版登记
  撤出。批次删除连带删工序，所以工序身份有效时批次身份必然有效；目标数量、来源与零件名都按活表工序所在批次读。
  查看当前正式计划、报工模板与报工文件导入都用它。
- 版本归档（``archived=True``）：这一版发布的全部任务行，不论工序身份是否已失效、所在批次是否已登记撤出；目标数量与
  来源取这一版排程行冻结的工作（与台账 ``project_archived_operation`` 读同几列），零件名取这一版的批次头，不联查活表。
  点选历史正式版本回看时的汇总、搜索、定位、分页、单条详情与普通报工导出用它。

两种范围的计划时段与计划资源筛选都按这道工序的计划基准行 ``p``，执行状态都按工序当下的台账。
"""

from __future__ import annotations

import json
from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Sequence, Tuple

from core.models.hours import HourTotals, public_hours, stored_exact_hours, sum_hours
from core.models.workbench_execution_input import EXTERNAL_EXCLUDED_FIELDS, required_report_fields

from .base_repo import BaseRepository
from .schedule_lineage_sql import last_appearance_row_id_sql, planned_basis_join_sql
from .schedule_plan_query_repo import range_overlap_sql, schedule_batch_in_sql
from .schedule_version_archive_repo import withdrawn_schedule_row_sql
from .sqlite_rows import sql_execution_state_expr, sql_target_quantity_expr
from .workbench_execution_repo import closed_out_batches_sql

STATES = ("unreported", "started", "partial", "complete")
_PLANNED_BASIS_JOIN = planned_basis_join_sql()
_PLANNED_RANGE_OVERLAP_SQL = range_overlap_sql("p")
# 两种范围的目标数量、来源与零件名：在用范围读活表工序与批次，版本归档读这一版的排程行（目标数量、来源）与批次头（零件名）。
_LIVE_TARGET_QTY_SQL = sql_target_quantity_expr(piece_id_sql="bo.piece_id", batch_quantity_sql="b.quantity")
_ARCHIVED_TARGET_QTY_SQL = sql_target_quantity_expr(piece_id_sql="s.piece_id", batch_quantity_sql="s.batch_quantity")
_LIVE_TASK_SOURCES = (
    "JOIN WorkbenchPlanSourceRefs o ON o.ref = s.operation_ref AND o.active = 1"
    " JOIN BatchOperations bo ON bo.id = CAST(o.source_key AS INTEGER)"
    " JOIN Batches b ON b.batch_id = bo.batch_id"
)
_ARCHIVED_TASK_SOURCES = "JOIN ScheduleVersionBatches vb ON vb.version = s.version AND vb.batch_id = s.batch_id"
_EXEC_STATE_SQL = sql_execution_state_expr(
    target_sql="ct.target_qty", rep_cnt_sql="ct.rep_cnt", known_qty_sql="ct.known_qty", unk_qty_sql="ct.unk_qty",
    records_complete_sql="ct.records_complete", any_end_sql="ct.any_end",
)


def _missing_report_fields_sql(external_sql: str) -> str:
    """有效报工 ``r`` 缺了它那道工序的必填项（``required_report_fields``）的条件；``external_sql`` 为真表示那道工序是外协。
    外协只看起止与数量，自制另要有效工时与实际设备人员。"""
    return (" OR ".join("r." + key + " IS NULL" for key in required_report_fields("external"))
            + " OR (NOT (" + external_sql + ") AND ("
            + " OR ".join("r." + key + " IS NULL" for key in EXTERNAL_EXCLUDED_FIELDS) + "))")


_TASK_MISSING_REPORT_FIELDS_SQL = _missing_report_fields_sql("evaluated_tasks.source = 'external'")
_TARGET_MISSING_REPORT_FIELDS_SQL = _missing_report_fields_sql("json_extract(j.value, '$[1]') = 1")

# 现场记录的搜索词，与前端 ArrangementExecutor.searchWords 同一口径：计划执行主体按这一行列出的工序来源（``{source}``，
# 与任务行的 ``source`` 同一列）分支，外协只取计划基准行冻结的供应商名（没记供应商不出词，不把缺省说法写进搜索词），
# 自制取计划基准行的设备、人员；报工取报工单号与实际设备、人员。
_SEARCHABLE_SQL = """instr(
    aps_casefold(
        s.batch_id
        || ' ' || CAST(s.seq AS TEXT) || ' ' || s.op_type_name
        || ' ' || COALESCE({part_name}, '')
        || CASE WHEN s.piece_id IS NOT NULL THEN ' ' || s.piece_id ELSE '' END
        || CASE WHEN {source} = 'external'
            THEN CASE WHEN p.supplier_label IS NOT NULL THEN ' ' || p.supplier_label ELSE '' END
            ELSE CASE WHEN pm_ref.ref IS NOT NULL THEN ' ' || aps_resource_search(p.machine_id, pm.name) ELSE '' END
                || CASE WHEN po_ref.ref IS NOT NULL THEN ' ' || aps_resource_search(p.operator_id, po.name) ELSE '' END
        END
        || COALESCE((
            SELECT ' ' || group_concat(r_tok, ' ')
            FROM (
                SELECT r.report_no
                    || CASE WHEN am_ref.ref IS NOT NULL THEN ' ' || aps_resource_search(am_ref.entity_key, am.name) ELSE '' END
                    || CASE WHEN ao_ref.ref IS NOT NULL THEN ' ' || aps_resource_search(ao_ref.entity_key, ao.name) ELSE '' END
                    AS r_tok
                FROM WorkbenchProductionReports r
                LEFT JOIN WorkbenchEntityRefs am_ref ON am_ref.ref = r.actual_machine_ref
                LEFT JOIN Machines am ON am_ref.kind = 'machine' AND am_ref.active = 1 AND am.machine_id = am_ref.entity_key
                LEFT JOIN WorkbenchEntityRefs ao_ref ON ao_ref.ref = r.actual_operator_ref
                LEFT JOIN Operators ao ON ao_ref.kind = 'operator' AND ao_ref.active = 1 AND ao.operator_id = ao_ref.entity_key
                WHERE r.voided = 0 AND r.operation_ref = s.operation_ref
                ORDER BY r.recorded_at, r.report_no
            )
        ), '')
    ),
    ?
) > 0"""


def _range_clauses(
    version: int, range_bounds_us: Optional[Tuple[int, int]], *, archived: bool
) -> Tuple[List[str], List[Any]]:
    """``range_bounds_us`` is the scope's admitted half-open time range in microseconds, or None. The in-use scope
    drops rows whose batch is withdrawn from the version; the archived scope keeps every row."""
    clauses: List[str] = ["s.version = ?"]
    params: List[Any] = [version, version]
    if not archived:
        clauses.append("NOT " + withdrawn_schedule_row_sql("s"))
    if range_bounds_us is not None:
        start_us, end_us = range_bounds_us
        clauses.append(_PLANNED_RANGE_OVERLAP_SQL)
        params.extend([end_us, start_us, start_us, end_us])
    return clauses, params


def _evaluated_cte_sql(
    version: int,
    scope: Mapping[str, Any],
    finish_bounds_us: Optional[Tuple[int, int]],
    range_bounds_us: Optional[Tuple[int, int]],
    *,
    archived: bool,
    include_page_columns: bool = False,
) -> Tuple[str, List[Any]]:
    """``finish_bounds_us`` is the scope's admitted planned-finish closed bounds in microseconds, or None;
    ``archived`` selects the version-archive scope instead of the in-use one."""
    clauses, params = _range_clauses(version, range_bounds_us, archived=archived)
    if archived:
        task_sources, source_sql, target_sql, part_name_sql, pinned_sql = (
            _ARCHIVED_TASK_SOURCES, "s.source", _ARCHIVED_TARGET_QTY_SQL, "vb.part_name", "0")
    else:
        task_sources, source_sql, target_sql, part_name_sql, pinned_sql = (
            _LIVE_TASK_SOURCES, "bo.source", _LIVE_TARGET_QTY_SQL, "pt.part_name", "b.pinned")
    if finish_bounds_us is not None:
        clauses.append("p.end_us >= ? AND p.end_us <= ?")
        params.extend(finish_bounds_us)
    if scope.get("batch_ids"):
        batch_sql, batch_params = schedule_batch_in_sql(scope["batch_ids"])
        clauses.append(batch_sql)
        params.extend(batch_params)
    if scope.get("resource_ref"):
        ref = scope["resource_ref"]
        if scope["resource_type"] == "machine":
            clauses.append(
                "(pm_ref.ref = ? OR EXISTS ("
                "SELECT 1 FROM WorkbenchProductionReports r "
                "WHERE r.voided = 0 AND r.actual_machine_ref = ? AND r.operation_ref = s.operation_ref))"
            )
        else:
            clauses.append(
                "(po_ref.ref = ? OR EXISTS ("
                "SELECT 1 FROM WorkbenchProductionReports r "
                "WHERE r.voided = 0 AND r.actual_operator_ref = ? AND r.operation_ref = s.operation_ref))"
            )
        params.extend([ref, ref])
    has_query = bool(scope.get("query"))
    if has_query:
        clauses.append(_SEARCHABLE_SQL.format(part_name=part_name_sql, source=source_sql))
        params.append(scope["query"].casefold())
    page_select_sql = (
        f"""p.end_us,
            p.is_point_event,
            s.quantity,
            s.quantity_basis,
            s.quantity_reason,
            p.supplier_ref AS planned_supplier_ref,
            p.supplier_label AS planned_supplier_label,
            {part_name_sql} AS part_name,
            {pinned_sql} AS batch_pinned,"""
        if include_page_columns
        else ""
    )
    part_joins = (
        "LEFT JOIN Parts pt ON pt.part_no = b.part_no" if not archived and (include_page_columns or has_query) else ""
    )
    resource_name_joins = (
        "LEFT JOIN Machines pm ON pm.machine_id = p.machine_id "
        "LEFT JOIN Operators po ON po.operator_id = p.operator_id"
        if has_query
        else ""
    )
    where_sql = " AND ".join(clauses)
    cte_sql = f"""
    WITH raw_tasks AS (
        SELECT
            s.task_ref,
            s.operation_ref,
            s.batch_id,
            s.piece_id,
            s.batch_quantity,
            s.seq,
            s.op_type_name,
            p.start_us,
            {page_select_sql}
            pm_ref.ref AS planned_machine_ref,
            po_ref.ref AS planned_operator_ref,
            {source_sql} AS source,
            {target_sql} AS target_qty,
            COALESCE(oes.active_report_count, 0) AS rep_cnt,
            COALESCE(oes.known_completed_quantity, 0) AS known_qty,
            COALESCE(oes.unknown_quantity_count, 0) AS unk_qty,
            CASE
                WHEN {source_sql} = 'external' THEN COALESCE(oes.external_complete_flag, 0)
                ELSE COALESCE(oes.internal_complete_flag, 0)
            END AS records_complete,
            COALESCE(oes.any_actual_end, 0) AS any_end,
            oes.known_effective_hours_text,
            COALESCE(oes.unknown_hour_count, 0) AS unk_hours
        FROM Schedule s
        {_PLANNED_BASIS_JOIN}
        {task_sources}
        {part_joins}
        LEFT JOIN WorkbenchEntityRefs pm_ref
          ON pm_ref.kind = 'machine' AND pm_ref.active = 1 AND pm_ref.entity_key = p.machine_id
        LEFT JOIN WorkbenchEntityRefs po_ref
          ON po_ref.kind = 'operator' AND po_ref.active = 1 AND po_ref.entity_key = p.operator_id
        {resource_name_joins}
        LEFT JOIN OperationExecutionStates oes ON oes.operation_ref = s.operation_ref
        WHERE {where_sql}
    ),
    evaluated_tasks AS (
        SELECT
            ct.*,
            {_EXEC_STATE_SQL} AS exec_state,
            CASE
                WHEN ct.rep_cnt > 0
                 AND ct.records_complete = 1
                 AND ct.known_qty <= ct.target_qty
                THEN 0
                ELSE 1
            END AS is_quality_incomplete
        FROM raw_tasks ct
    )
    """
    return cte_sql, params


def empty_field_summary() -> Dict[str, Any]:
    return {
        "tasks": 0,
        "reports": 0,
        "complete": 0,
        "incomplete": 0,
        "state_counts": dict.fromkeys(STATES, 0),
        "state_scope_tasks": 0,
        "effective_processing_hours": None,
        "known_effective_processing_hours": None,
        "unknown_hour_reports": 0,
        "processing_hours_applicable": None,
    }


class WorkbenchFieldQueryRepository(BaseRepository):
    def active_resource_index_rows(
        self,
        *,
        machine_terms: AbstractSet[str],
        operator_terms: AbstractSet[str],
    ) -> List[Dict[str, Any]]:
        """按待核对行实际出现的设备/人员词项（编码或名称）强关联读取有效资源（ref, kind, entity_key, label）。"""
        rows: List[Dict[str, Any]] = []
        if machine_terms:
            rows.extend(
                self.fetchall(
                    """WITH terms(term) AS (SELECT value FROM json_each(?))
                    SELECT e.ref, 'machine' AS kind, m.machine_id AS entity_key, m.name AS label
                    FROM Machines m
                    CROSS JOIN WorkbenchEntityRefs e
                      ON e.kind = 'machine' AND e.active = 1 AND e.entity_key = m.machine_id
                    WHERE m.machine_id IN (SELECT term FROM terms)
                       OR m.name IN (SELECT term FROM terms)""",
                    (json.dumps(list(machine_terms)),),
                )
            )
        if operator_terms:
            rows.extend(
                self.fetchall(
                    """WITH terms(term) AS (SELECT value FROM json_each(?))
                    SELECT e.ref, 'operator' AS kind, o.operator_id AS entity_key, o.name AS label
                    FROM Operators o
                    CROSS JOIN WorkbenchEntityRefs e
                      ON e.kind = 'operator' AND e.active = 1 AND e.entity_key = o.operator_id
                    WHERE o.operator_id IN (SELECT term FROM terms)
                       OR o.name IN (SELECT term FROM terms)""",
                    (json.dumps(list(operator_terms)),),
                )
            )
        return rows

    def field_summary(self, version: int, scope: Mapping[str, Any], *, finish_bounds_us: Optional[Tuple[int, int]],
                      range_bounds_us: Optional[Tuple[int, int]], archived: bool) -> Dict[str, Any]:
        cte_sql, params = _evaluated_cte_sql(version, scope, finish_bounds_us, range_bounds_us, archived=archived)
        grouped = self.fetchall(
            cte_sql
            + """
            SELECT
                exec_state,
                COUNT(*) AS task_cnt,
                SUM(rep_cnt) AS report_cnt,
                SUM(is_quality_incomplete) AS incomplete_cnt,
                -- 外协工序不计有效工时（与 processing_hours_apply 同口径）：工时与适用工序数只按自制工序累计。
                SUM(CASE WHEN source != 'external' THEN 1 ELSE 0 END) AS hour_task_cnt,
                SUM(CASE WHEN source != 'external' THEN rep_cnt ELSE 0 END) AS hour_report_cnt,
                SUM(CASE WHEN source != 'external' THEN unk_hours ELSE 0 END) AS unk_hour_cnt
            FROM evaluated_tasks
            GROUP BY exec_state
            """,
            params,
        )
        if not grouped:
            return empty_field_summary()
        state_counts = dict.fromkeys(STATES, 0)
        for row in grouped:
            state_counts[row["exec_state"]] = row["task_cnt"]
        state_scope_tasks = sum(state_counts.values())
        selected_state = scope.get("state")
        matched = [row for row in grouped if not selected_state or row["exec_state"] == selected_state]
        tasks_total = sum(row["task_cnt"] for row in matched)
        report_count = sum(row["report_cnt"] for row in matched)
        complete_count = sum(row["task_cnt"] for row in matched if row["exec_state"] == "complete")
        incomplete_count = sum(row["incomplete_cnt"] for row in matched)
        hour_tasks = sum(row["hour_task_cnt"] for row in matched)
        hour_reports = sum(row["hour_report_cnt"] for row in matched)
        unknown_hour_reports = sum(row["unk_hour_cnt"] for row in matched)
        # Each operation keeps its known hours as one exact total; the second scan runs only when some internal
        # report in the selected state has known hours. External operations record no hours (``processing_hours_apply``).
        if hour_reports > unknown_hour_reports:
            state_clause = ""
            if selected_state:
                state_clause = " AND exec_state = ?"
                params.append(selected_state)
            known_rows = self.fetchall(
                cte_sql
                + f"""
                SELECT known_effective_hours_text
                FROM evaluated_tasks
                WHERE source != 'external' AND known_effective_hours_text IS NOT NULL{state_clause}
                """,
                params,
            )
        else:
            known_rows = []
        hours = HourTotals(
            sum_hours(stored_exact_hours(row["known_effective_hours_text"]) for row in known_rows).known,
            unknown_hour_reports,
        )
        return {
            "tasks": tasks_total,
            "reports": report_count,
            "complete": complete_count,
            "incomplete": incomplete_count,
            "state_counts": state_counts,
            "state_scope_tasks": state_scope_tasks,
            "effective_processing_hours": public_hours(hours.total),
            "known_effective_processing_hours": public_hours(hours.known),
            "unknown_hour_reports": hours.unknown,
            "processing_hours_applicable": None if tasks_total == 0 else hour_tasks > 0,
        }

    def closed_out_batches(
        self, version: int, *, batch_ids: Optional[Sequence[str]], query: Optional[str], limit: int
    ) -> List[Dict[str, Any]]:
        """当前正式计划 ``version`` 下已结案退出的批次里，批次号在 ``batch_ids`` 之中、含搜索词 ``query``（不分大小写）
        的前 ``limit`` 批，按批次号。至少给一个条件；不给的条件和空搜索词不筛。每批带它最后一次排入的正式计划：
        (batch_id, last_version, last_plan_ref)。"""
        clauses: List[str] = []
        params: List[Any] = []
        if batch_ids is not None:
            clauses.append("o.batch_id IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(list(batch_ids)))
        if query:
            clauses.append("instr(aps_casefold(o.batch_id), ?) > 0")
            params.append(query.casefold())
        return self.fetchall(
            f"""WITH closed AS ({closed_out_batches_sql(" AND ".join(clauses))} ORDER BY sm.batch_id LIMIT ?),
            last_versions AS (
                SELECT bo.batch_id, MAX(s.version) AS last_version
                FROM closed
                JOIN BatchOperations bo ON bo.batch_id = closed.batch_id
                JOIN WorkbenchPlanSourceRefs r
                  ON r.active = 1 AND r.source_key = CAST(bo.id AS TEXT)
                JOIN Schedule s ON s.id = ({last_appearance_row_id_sql("r.ref")})
                GROUP BY bo.batch_id
            )
            SELECT lv.batch_id, lv.last_version, h.plan_ref AS last_plan_ref
            FROM last_versions lv
            JOIN ScheduleHistory h ON h.version = lv.last_version
            ORDER BY lv.batch_id""",
            (*params, version, limit, version),
        )

    def locate_task_index(
        self, version: int, scope: Mapping[str, Any], *, finish_bounds_us: Optional[Tuple[int, int]],
        range_bounds_us: Optional[Tuple[int, int]], task_ref: Optional[str], operation_ref: Optional[str],
        archived: bool,
    ) -> Optional[Tuple[int, str]]:
        """(0-based position in this scope's page order, operation_ref) of the task named by ``task_ref``, or
        without it of ``operation_ref``'s task; None outside the scope. A version schedules an operation at most
        once (``UNIQUE(version, operation_ref)``), so an operation names at most one task."""
        cte_sql, params = _evaluated_cte_sql(version, scope, finish_bounds_us, range_bounds_us, archived=archived)
        state_where = ""
        if scope.get("state"):
            state_where = "WHERE exec_state = ?"
            params.append(scope["state"])
        locator, ref = ("task_ref", task_ref) if task_ref is not None else ("operation_ref", operation_ref)
        params.append(ref)
        row = self.fetchone(
            cte_sql
            + f"""
            SELECT idx, operation_ref
            FROM (
                SELECT
                    ROW_NUMBER() OVER (ORDER BY batch_id ASC, seq ASC, start_us ASC, task_ref ASC) - 1 AS idx,
                    task_ref,
                    operation_ref
                FROM evaluated_tasks
                {state_where}
            )
            WHERE {locator} = ?
            """,
            params,
        )
        if row is None:
            return None
        return row["idx"], row["operation_ref"]

    def _export_scope_sql(
        self,
        version: int,
        scope: Mapping[str, Any],
        *,
        finish_bounds_us: Optional[Tuple[int, int]],
        range_bounds_us: Optional[Tuple[int, int]],
        archived: bool,
        incomplete_only: bool = False,
    ) -> Tuple[str, str, List[Any]]:
        cte_sql, params = _evaluated_cte_sql(
            version,
            scope,
            finish_bounds_us,
            range_bounds_us,
            archived=archived,
        )
        outer_clauses: List[str] = []
        if scope.get("state"):
            outer_clauses.append("exec_state = ?")
            params.append(scope["state"])
        if incomplete_only:
            outer_clauses.append("exec_state != 'complete'")
        outer_where = ("WHERE " + " AND ".join(outer_clauses)) if outer_clauses else ""
        return cte_sql, outer_where, params

    def export_report_counts(
        self,
        version: int,
        scope: Mapping[str, Any],
        *,
        finish_bounds_us: Optional[Tuple[int, int]],
        range_bounds_us: Optional[Tuple[int, int]],
        archived: bool,
    ) -> Tuple[int, int]:
        """无排序核对普通报工导出的任务数与有效报工总行数。"""
        cte_sql, outer_where, params = self._export_scope_sql(
            version,
            scope,
            finish_bounds_us=finish_bounds_us,
            range_bounds_us=range_bounds_us,
            archived=archived,
        )
        row = self.fetchall(
            cte_sql
            + f"""
            SELECT
                COUNT(*) AS task_cnt,
                COALESCE(SUM(rep_cnt), 0) AS rep_sum
            FROM evaluated_tasks
            {outer_where}
            """,
            params,
        )[0]
        return row["task_cnt"], row["rep_sum"]

    def export_template_counts(
        self,
        version: int,
        scope: Mapping[str, Any],
        *,
        finish_bounds_us: Optional[Tuple[int, int]],
        range_bounds_us: Optional[Tuple[int, int]],
    ) -> Tuple[int, int]:
        """无排序精确统计分次报工模板（只含在用任务）的未完工任务数与模板总行数。"""
        cte_sql, outer_where, params = self._export_scope_sql(
            version,
            scope,
            finish_bounds_us=finish_bounds_us,
            range_bounds_us=range_bounds_us,
            archived=False,
            incomplete_only=True,
        )
        row = self.fetchall(
            cte_sql
            + f"""
            SELECT
                COUNT(*) AS task_cnt,
                COALESCE(SUM(
                    CASE
                        WHEN rep_cnt = 0 OR records_complete = 1 THEN 1
                        ELSE (
                            SELECT COUNT(*)
                            FROM WorkbenchProductionReports r
                            WHERE r.voided = 0
                              AND r.operation_ref = evaluated_tasks.operation_ref
                              AND ({_TASK_MISSING_REPORT_FIELDS_SQL})
                        )
                    END
                ), 0) AS template_row_sum
            FROM evaluated_tasks
            {outer_where}
            """,
            params,
        )[0]
        return row["task_cnt"], row["template_row_sum"]

    def incomplete_template_reports(
        self, targets: Sequence[Tuple[str, int]]
    ) -> Dict[str, List[Dict[str, Any]]]:
        """按 idx_wb_exec_reports_active_op 精确读回待补齐有效报工，按 (recorded_at, report_no) 升序分组。"""
        if not targets:
            return {}
        rows = self.fetchall(
            f"""
            SELECT
                r.report_ref, r.report_no, r.operation_ref, r.recorded_against_task_ref,
                r.recorded_against_plan_ref, r.source, r.recorded_at,
                r.current_revision_ref, r.revision_count,
                r.actual_start, r.actual_end, r.completed_quantity, r.effective_processing_hours,
                r.actual_machine_ref, r.actual_operator_ref, r.remark, r.temporary_cover,
                r.current_local_operator, r.current_declared_operator
            FROM json_each(?) j
            CROSS JOIN WorkbenchProductionReports r
              ON r.operation_ref = json_extract(j.value, '$[0]')
            WHERE r.voided = 0
              AND ({_TARGET_MISSING_REPORT_FIELDS_SQL})
            """,
            (json.dumps(list(targets)),),
        )
        result: Dict[str, List[Dict[str, Any]]] = {}
        for row in rows:
            result.setdefault(row["operation_ref"], []).append(row)
        for group in result.values():
            group.sort(key=lambda item: (item["recorded_at"], item["report_no"]))
        return result

    def field_file_task_rows(
        self,
        version: int,
        scope: Mapping[str, Any],
        *,
        finish_bounds_us: Optional[Tuple[int, int]],
        range_bounds_us: Optional[Tuple[int, int]],
        archived: bool,
        incomplete_only: bool = False,
    ) -> List[Dict[str, Any]]:
        """报工文件导出与分次报工模板的窄列任务查询：保持与页面相同的范围/状态/关键字/排序语义，只读文件消费列。

        分次报工模板（``incomplete_only``）另读台账汇总，按来源挑待补齐报工；版本归档另读这一版排程行冻结的批次数量，
        普通导出按它和来源、单件编号投影执行（``project_archived_operation``）。"""
        cte_sql, outer_where, params = self._export_scope_sql(
            version,
            scope,
            finish_bounds_us=finish_bounds_us,
            range_bounds_us=range_bounds_us,
            archived=archived,
            incomplete_only=incomplete_only,
        )
        columns = ["task_ref", "operation_ref", "batch_id", "piece_id", "seq", "op_type_name",
                   "planned_machine_ref", "planned_operator_ref", "source"]
        if incomplete_only:
            columns += ["rep_cnt", "records_complete"]
        if archived:
            columns.append("batch_quantity")
        return self.fetchall(
            cte_sql
            + f"""
            SELECT {", ".join(columns)}
            FROM evaluated_tasks
            {outer_where}
            ORDER BY batch_id ASC, seq ASC, start_us ASC, task_ref ASC
            """,
            params,
        )

    def file_source_tasks(self, task_refs: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        """报工文件导入：文件里每个任务编号所在那一版冻结的排程行，按任务编号。任务编号全局唯一，不论是哪一版、
        工序是否仍在用都读得到；按 Schedule(task_ref) 唯一索引点查，只读核对文件身份的列，不存在的编号不在结果里。"""
        rows = self.fetchall(
            "SELECT task_ref, operation_ref, batch_id, seq, op_type_name, piece_id FROM Schedule"
            " WHERE task_ref IN (SELECT value FROM json_each(?))",
            (json.dumps(list(task_refs)),),
        )
        return {row["task_ref"]: row for row in rows}

    def field_task_rows(
        self,
        version: int,
        scope: Mapping[str, Any],
        *,
        finish_bounds_us: Optional[Tuple[int, int]],
        range_bounds_us: Optional[Tuple[int, int]],
        archived: bool,
        limit: Optional[int] = None,
        offset: int = 0,
        task_ref: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        cte_sql, params = _evaluated_cte_sql(
            version, scope, finish_bounds_us, range_bounds_us, archived=archived, include_page_columns=True
        )
        outer_clauses: List[str] = []
        if scope.get("state"):
            outer_clauses.append("exec_state = ?")
            params.append(scope["state"])
        if task_ref is not None:
            outer_clauses.append("task_ref = ?")
            params.append(task_ref)
        outer_where = ("WHERE " + " AND ".join(outer_clauses)) if outer_clauses else ""
        limit_sql = ""
        if limit is not None:
            limit_sql = "LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        return self.fetchall(
            cte_sql
            + f"""
            SELECT
                task_ref,
                operation_ref,
                batch_id,
                piece_id,
                seq,
                op_type_name,
                start_us,
                end_us,
                is_point_event,
                quantity,
                batch_quantity,
                quantity_basis,
                quantity_reason,
                part_name,
                batch_pinned,
                source,
                planned_machine_ref,
                planned_operator_ref,
                planned_supplier_ref,
                planned_supplier_label
            FROM evaluated_tasks
            {outer_where}
            ORDER BY batch_id ASC, seq ASC, start_us ASC, task_ref ASC
            {limit_sql}
            """,
            params,
        )
