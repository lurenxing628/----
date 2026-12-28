"""批次列表读取：两段式 SQL 第一阶段（真分页、计数、导出编号、列筛选候选值与候选行）、列表判“工序缺项”的读取、
批次三态，以及批次清单导出与批量生成工序的窄读。"""

from __future__ import annotations

import json
from typing import Any, Collection, Dict, List, Mapping, Optional, Sequence, Tuple

from core.models.enums import BATCH_PRIORITY_RANKS, BATCH_STATUS_RANKS
from core.shared.strict_parse import JS_SAFE_INT_MAX

from .schedule_version_archive_repo import active_chassis_batch_ids_sql
from .sql_ranks import rank_sql
from .sqlite_rows import batch_execution_summary_sql
from .workbench_batch_fact_reads import BatchFactReads, resource_owner_keys

_SORT_EXPRESSIONS = {
    "business_code": "bd.batch_id",
    "plan_code": "bd.plan_code",
    "part_no": "bd.part_no",
    "quantity": "bd.quantity",
    "due_date": "bd.norm_due",
    "priority": rank_sql("bd.priority", BATCH_PRIORITY_RANKS),
    "status": rank_sql("bd.derived_status", BATCH_STATUS_RANKS),
}
_FACET_COLUMNS = {
    "business_code": "batch_id",
    "plan_code": "plan_code",
    "part_no": "part_no",
    "quantity": "quantity",
    "due_date": "norm_due",
    "priority": "priority",
    "status": "derived_status",
}
# 已完工批次仍在最新正式计划的在用底盘里（与结案退出 ``closed_out_batches_sql`` 同一条底盘规则），且最晚实际完工晚于
# 排产起点（参数）或存在合并外协组实际周期不一致：尚未结案，仍须留在选批池中。底盘批次按最新版的版本批次头一次取出，
# 不按版本整版扫计划行。
_UNCLOSED_COMPLETED_SQL = (
    "bd.derived_status='completed'"
    " AND bd.batch_id IN (" + active_chassis_batch_ids_sql('(SELECT MAX(version) FROM "ScheduleHistory")') + ")"
    " AND (bd.last_actual_end > ? OR EXISTS ("
    ' SELECT 1 FROM "BatchOperations" o'
    " JOIN \"BatchExternalContexts\" c ON c.operation_id = o.id AND c.merge_mode = 'merged'"
    " AND c.group_id IS NOT NULL AND c.group_ref IS NOT NULL AND c.part_no = bd.part_no AND c.sequence = o.seq"
    ' JOIN "WorkbenchPlanSourceRefs" r ON r.active = 1'
    " AND r.source_key = CAST(o.id AS TEXT)"
    ' JOIN "OperationExecutionStates" e ON e.operation_ref = r.ref'
    " WHERE o.batch_id = bd.batch_id AND o.source = 'external'"
    " GROUP BY c.group_ref"
    " HAVING MIN(e.first_actual_start) IS NOT MAX(e.first_actual_start)"
    " OR MIN(e.max_actual_end) IS NOT MAX(e.max_actual_end)"
    "))"
)
# 批次三态，与 batch_progress（core/services/workbench/batch/execution.py）同构，只由工序台账归约：``oa`` 是按批次左连接的
# batch_execution_summary_sql，有工序且全部台账完工为 completed，任一工序已有报工为 processing，其余（含没有工序的空批）为
# pending。列表筛选、排序、整批完工数与批次清单导出都读这一处。
_DERIVED_STATUS_SQL = (
    "CASE WHEN COALESCE(oa.op_cnt,0)>0 AND COALESCE(oa.done_cnt,0)=COALESCE(oa.op_cnt,0) THEN 'completed'"
    " WHEN COALESCE(oa.started_flag,0)=1 THEN 'processing' ELSE 'pending' END"
)


def _in_clause(expr: str, values: List[Any], params: List[Any]) -> Optional[str]:
    if not values:
        return None
    params.append(json.dumps(values))
    return f"({expr} IN (SELECT value FROM json_each(?)))"


def _in_or_null_clause(expr: str, values: List[Any], has_none: bool, params: List[Any]) -> Optional[str]:
    if not values and not has_none:
        return None
    parts = [f"{expr} IS NULL"] if has_none else []
    if values:
        parts.append(f"({expr} IN (SELECT value FROM json_each(?)))")
        params.append(json.dumps(values))
    return "(" + " OR ".join(parts) + ")"


def _scalar_filter_clauses(
    column_filters: Mapping[str, Any], norm_due_sql: str, params: List[Any]
) -> Optional[List[str]]:
    if any(not items for items in column_filters.values()):
        return None
    clauses: List[str] = []
    for key, expr in (
        ("business_code", "b.batch_id"),
        ("part_no", "b.part_no"),
        ("priority", "b.priority"),
    ):
        if key in column_filters:
            items = column_filters[key]
            clause = _in_clause(expr, sorted({v for v in items if type(v) is str}), params)
            if clause is None:
                return None
            clauses.append(clause)
    for key, expr in (("plan_code", "b.plan_code"), ("due_date", norm_due_sql)):
        if key in column_filters:
            items = column_filters[key]
            clause = _in_or_null_clause(
                expr,
                sorted({v for v in items if type(v) is str}),
                any(v is None for v in items),
                params,
            )
            if clause is None:
                return None
            clauses.append(clause)
    if "quantity" in column_filters:
        items = column_filters["quantity"]
        ints = sorted(
            {
                int(v)
                for v in items
                if (type(v) is int or (type(v) is float and v.is_integer())) and 0 <= v <= JS_SAFE_INT_MAX
            }
        )
        clause = _in_clause("b.quantity", ints, params)
        if clause is None:
            return None
        clauses.append(clause)
    return clauses


def _build_candidate_batches_cte(
    query_filter: Mapping[str, Any],
) -> Optional[Tuple[str, List[str], List[Any]]]:
    params: List[Any] = []
    base_clauses: List[str] = []
    if query_filter["batch_ids"] is not None:
        if not query_filter["batch_ids"]:
            return None
        base_clauses.append("b.batch_id IN (SELECT value FROM json_each(?))")
        params.append(json.dumps(query_filter["batch_ids"]))
    # 批次数量由 Batches 的 CHECK 定为 1..2**53-1 的整数，直接用库里的值。
    norm_due_sql = "CAST(b.due_date AS TEXT)"
    column_filters = query_filter["column_filters"]
    scalar_clauses = _scalar_filter_clauses(column_filters, norm_due_sql, params)
    if scalar_clauses is None:
        return None
    base_clauses.extend(scalar_clauses)
    if query_filter["query"]:
        needle = query_filter["query"].casefold()
        base_clauses.append(
            "(INSTR(aps_casefold(b.batch_id), ?)>0 OR INSTR(aps_casefold(b.part_no), ?)>0 "
            "OR INSTR(aps_casefold(b.plan_code), ?)>0 "
            "OR (p.part_name IS NOT NULL AND INSTR(aps_casefold(p.part_name), ?)>0))"
        )
        params.extend((needle, needle, needle, needle))
    base_where = " WHERE " + " AND ".join(base_clauses) if base_clauses else ""
    derived_clauses: List[str] = []
    if query_filter["status"]:
        derived_clauses.append("bd.derived_status = ?")
        params.append(query_filter["status"])
    if "status" in column_filters:
        items = column_filters["status"]
        clause = _in_clause("bd.derived_status", sorted({v for v in items if type(v) is str}), params)
        if clause is None:
            return None
        start_day = query_filter["active_for_start_date"]
        if start_day is not None and "completed" not in items:
            clause = f"({clause} OR ({_UNCLOSED_COMPLETED_SQL}))"
            params.append(start_day + "T00:00:00")
        derived_clauses.append(clause)
    candidate_cte = (
        "WITH candidate_batches AS ("
        " SELECT b.batch_id, r.ref AS batch_ref, b.plan_code, b.part_no,"
        f" b.quantity, {norm_due_sql} AS norm_due, b.priority, b.ready_status"
        ' FROM "Batches" b JOIN "Parts" p ON p.part_no = b.part_no'
        f" CROSS JOIN \"WorkbenchEntityRefs\" r ON r.kind='batch' AND r.active=1 AND r.entity_key=b.batch_id{base_where})"
    )
    return candidate_cte, derived_clauses, params


def _stage1_derived_sql(candidate_cte: str, derived_clauses: Sequence[str]) -> Tuple[str, str]:
    derived_where = " WHERE " + " AND ".join(derived_clauses) if derived_clauses else ""
    cte_sql = (
        f"{candidate_cte},"
        f" op_agg AS ({batch_execution_summary_sql('o.batch_id IN (SELECT batch_id FROM candidate_batches)')}),"
        " batch_derived AS ("
        " SELECT cb.*, COALESCE(oa.op_cnt,0) AS op_cnt, oa.last_actual_end,"
        f" {_DERIVED_STATUS_SQL} AS derived_status,"
        ' EXISTS (SELECT 1 FROM "BatchMaterials" bm WHERE bm.batch_id=cb.batch_id) AS has_materials'
        " FROM candidate_batches cb LEFT JOIN op_agg oa ON oa.batch_id = cb.batch_id)"
    )
    return cte_sql, derived_where


class WorkbenchBatchListRepository(BatchFactReads):
    def _count_stage1_built(self, candidate_cte: str, derived_clauses: Sequence[str], params: Sequence[Any]) -> int:
        if not derived_clauses:
            return int(self.fetchvalue(f"{candidate_cte} SELECT COUNT(*) FROM candidate_batches", tuple(params)))
        cte_sql, derived_where = _stage1_derived_sql(candidate_cte, derived_clauses)
        return int(
            self.fetchvalue(
                f"{cte_sql} SELECT COUNT(*) AS total FROM batch_derived bd{derived_where}",
                tuple(params),
            )
        )

    def query_page_stage1(self, query_filter: Mapping[str, Any]) -> Dict[str, Any]:
        built = _build_candidate_batches_cte(query_filter)
        if built is None:
            return {"total": 0, "completed": 0, "page_refs": []}
        candidate_cte, derived_clauses, params = built
        cte_sql, derived_where = _stage1_derived_sql(candidate_cte, derived_clauses)
        stats = self.fetchall(
            f"{cte_sql} SELECT COUNT(*) AS total, COALESCE(SUM(bd.derived_status='completed'),0) AS completed"
            f" FROM batch_derived bd{derived_where}",
            tuple(params),
        )[0]
        total = stats["total"]
        offset = (query_filter["page"] - 1) * query_filter["size"]
        if total == 0 or offset >= total:
            return {**stats, "page_refs": []}
        direction = query_filter["direction"].upper()
        if not derived_clauses and query_filter["sort"] != "status":
            sort_expr = _SORT_EXPRESSIONS[query_filter["sort"]].replace("bd.", "cb.")
            page_rows = self.fetchall(
                f"{candidate_cte} SELECT cb.batch_ref FROM candidate_batches cb "
                f"ORDER BY ({sort_expr} IS NULL) ASC, {sort_expr} {direction}, cb.batch_id ASC LIMIT ? OFFSET ?",
                tuple(params) + (query_filter["size"], offset),
            )
        else:
            sort_expr = _SORT_EXPRESSIONS[query_filter["sort"]]
            page_rows = self.fetchall(
                f"{cte_sql} SELECT bd.batch_ref FROM batch_derived bd{derived_where} "
                f"ORDER BY ({sort_expr} IS NULL) ASC, {sort_expr} {direction}, bd.batch_id ASC LIMIT ? OFFSET ?",
                tuple(params) + (query_filter["size"], offset),
            )
        return {**stats, "page_refs": [row["batch_ref"] for row in page_rows]}

    def count_stage1(self, query_filter: Mapping[str, Any]) -> int:
        built = _build_candidate_batches_cte(query_filter)
        if built is None:
            return 0
        candidate_cte, derived_clauses, params = built
        return self._count_stage1_built(candidate_cte, derived_clauses, params)

    def query_export_refs_stage1(self, query_filter: Mapping[str, Any], *, max_rows: int) -> Tuple[int, List[str]]:
        built = _build_candidate_batches_cte(query_filter)
        if built is None:
            return 0, []
        candidate_cte, derived_clauses, params = built
        total = self._count_stage1_built(candidate_cte, derived_clauses, params)
        if total == 0 or total > max_rows:
            return total, []
        direction = query_filter["direction"].upper()
        if not derived_clauses and query_filter["sort"] != "status":
            sort_expr = _SORT_EXPRESSIONS[query_filter["sort"]].replace("bd.", "cb.")
            rows = self.fetchall(
                f"{candidate_cte} SELECT cb.batch_ref FROM candidate_batches cb "
                f"ORDER BY ({sort_expr} IS NULL) ASC, {sort_expr} {direction}, cb.batch_id ASC",
                tuple(params),
            )
        else:
            cte_sql, derived_where = _stage1_derived_sql(candidate_cte, derived_clauses)
            sort_expr = _SORT_EXPRESSIONS[query_filter["sort"]]
            rows = self.fetchall(
                f"{cte_sql} SELECT bd.batch_ref FROM batch_derived bd{derived_where} "
                f"ORDER BY ({sort_expr} IS NULL) ASC, {sort_expr} {direction}, bd.batch_id ASC",
                tuple(params),
            )
        return total, [item["batch_ref"] for item in rows]

    def query_facet_values_stage1(self, query_filter: Mapping[str, Any], field: str, *, max_values: int) -> List[Any]:
        built = _build_candidate_batches_cte(query_filter)
        if built is None:
            return []
        candidate_cte, derived_clauses, params = built
        col = _FACET_COLUMNS[field]
        limit = max_values + 1
        if not derived_clauses and field != "status":
            rows = self.fetchall(
                f"{candidate_cte} SELECT DISTINCT cb.{col} AS val FROM candidate_batches cb LIMIT ?",
                tuple(params) + (limit,),
            )
        else:
            cte_sql, derived_where = _stage1_derived_sql(candidate_cte, derived_clauses)
            rows = self.fetchall(
                f"{cte_sql} SELECT DISTINCT bd.{col} AS val FROM batch_derived bd{derived_where} LIMIT ?",
                tuple(params) + (limit,),
            )
        return [row["val"] for row in rows]

    def query_candidates_stage1(
        self, query_filter: Mapping[str, Any], *, need_derived: bool = True
    ) -> List[Dict[str, Any]]:
        built = _build_candidate_batches_cte(query_filter)
        if built is None:
            return []
        candidate_cte, derived_clauses, params = built
        if not derived_clauses and not need_derived:
            return self.fetchall(
                f"{candidate_cte} SELECT cb.batch_id, cb.batch_ref, cb.plan_code, cb.part_no, cb.quantity, "
                "cb.norm_due, cb.priority, cb.ready_status, "
                'EXISTS (SELECT 1 FROM "BatchMaterials" bm WHERE bm.batch_id=cb.batch_id) AS has_materials '
                "FROM candidate_batches cb",
                tuple(params),
            )
        cte_sql, derived_where = _stage1_derived_sql(candidate_cte, derived_clauses)
        return self.fetchall(
            f"{cte_sql} SELECT bd.batch_id, bd.batch_ref, bd.plan_code, bd.part_no, bd.quantity, "
            "bd.norm_due, bd.priority, bd.ready_status, bd.derived_status, "
            f"bd.op_cnt, bd.has_materials FROM batch_derived bd{derived_where}",
            tuple(params),
        )

    def batch_statuses(self, batch_ids: Collection[str]) -> Dict[str, str]:
        """``batch_ids`` 这些批次各自的三态（``_DERIVED_STATUS_SQL``），由工序台账读模型按批次归约，不读正式计划与逐条报工。"""
        encoded = json.dumps(list(batch_ids))
        rows = self.fetchall(
            f'SELECT b.batch_id, {_DERIVED_STATUS_SQL} AS derived_status FROM "Batches" b'
            f" LEFT JOIN ({batch_execution_summary_sql('o.batch_id IN (SELECT value FROM json_each(?))')}) oa"
            " ON oa.batch_id = b.batch_id WHERE b.batch_id IN (SELECT value FROM json_each(?))",
            (encoded, encoded),
        )
        return {row["batch_id"]: row["derived_status"] for row in rows}

    def _inspection_tables(self, operations: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        """工序缺项检查（``BatchOperationInspector``）在工序行之外要读的输入：这些工序的外协上下文与按实际引用收窄的静态资源目录。"""
        op_ids = [row["id"] for row in operations]
        external_contexts = self._fetch_union_by_rowid(
            "BatchExternalContexts",
            (),
            [("operation_id IN (SELECT value FROM json_each(?))", op_ids)],
            ordered=False,
        )
        machine_ids, operator_ids, supplier_ids, op_type_ids = resource_owner_keys(operations, external_contexts)
        return {
            "BatchExternalContexts": external_contexts,
            **self._scoped_static_resource_tables(
                machine_ids=machine_ids,
                operator_ids=operator_ids,
                supplier_ids=supplier_ids,
                op_type_ids=op_type_ids,
                ordered=False,
            ),
        }

    def gap_check_tables(self, batch_ids: Sequence[str]) -> Dict[str, Any]:
        operations = self.fetchall(
            "SELECT o.*, COALESCE(oes.active_report_count,0) AS rep_cnt, "
            "COALESCE(oes.known_completed_quantity,0) AS known_qty, "
            "CASE WHEN o.source='external' THEN COALESCE(oes.external_complete_flag,0) "
            'ELSE COALESCE(oes.internal_complete_flag,0) END AS records_complete FROM "BatchOperations" o '
            'CROSS JOIN "WorkbenchPlanSourceRefs" psr ON psr.active=1 AND psr.source_key=CAST(o.id AS TEXT) '
            'LEFT JOIN "OperationExecutionStates" oes ON oes.operation_ref = psr.ref '
            "WHERE o.batch_id IN (SELECT value FROM json_each(?)) ORDER BY o.rowid",
            (json.dumps(list(batch_ids)),),
        )
        return {"BatchOperations": operations, **self._inspection_tables(operations)}

    def export_tables(self, target_refs: Sequence[str]) -> Dict[str, Any]:
        """批次清单导出（``BatchExportProjection.export_entity``）读的全部事实：批次身份、批次头、三态 ``batch_statuses`` 与物料齐套两表，不读 ``Parts``、工序行与台账明细。"""
        tables = self._scoped_batch_headers(target_refs)
        batch_ids = [row["batch_id"] for row in tables["Batches"]]
        return {
            **tables,
            "batch_statuses": self.batch_statuses(batch_ids),
            **self.material_readiness_tables(batch_ids, ordered=False),
        }

    def generate_tables(self, target_refs: Sequence[str]) -> Dict[str, Any]:
        """批量生成工序（``batch_generate``）窄读：所选批次身份与批头、关联零件，以及已有工序的批次号集合。"""
        tables = self._scoped_batch_headers(target_refs)
        batch_ids = [row["batch_id"] for row in tables["Batches"]]
        part_nos = {row["part_no"] for row in tables["Batches"]}
        with_operations = (
            {
                row["batch_id"]
                for row in self.fetchall(
                    'SELECT DISTINCT batch_id FROM "BatchOperations" WHERE batch_id IN (SELECT value FROM json_each(?))',
                    (json.dumps(batch_ids),),
                )
            }
            if batch_ids
            else set()
        )
        return {
            **tables,
            "Parts": self._fetch_union_by_rowid(
                "Parts", (), [("part_no IN (SELECT value FROM json_each(?))", part_nos)]
            ),
            "operation_batch_ids": with_operations,
        }
