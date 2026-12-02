"""批次事实读仓储：两段式 SQL 真分页、按需闭包读取与单条原始行。"""

from __future__ import annotations

import json
from typing import Any, Collection, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from core.models.enums import BATCH_PRIORITY_RANKS, BATCH_STATUS_RANKS, READY_STATUS_LABELS
from core.models.workbench_identity import WorkbenchEntityIdentity
from core.shared.strict_parse import JS_SAFE_INT_MAX

from .base_repo import BaseRepository
from .sql_ranks import rank_sql
from .sqlite_rows import batch_execution_summary_sql, raw_table_columns_sql, raw_table_select_sql

BATCH_FACT_TABLES = (
    "Batches", "BatchOperations", "Parts", "PartOperations", "ExternalGroups",
    "BatchMaterials", "BatchMaterialStages", "BatchMaterialArrivals",
    "BatchQuantitySplits", "Materials",
    "Machines", "MachineOpTypes", "Operators", "OperatorMachine", "OperatorSkill",
    "OpTypes", "Suppliers", "WorkbenchSupplierOpTypes", "WorkbenchOperatorProfiles",
    "WorkbenchEntityRefs", "BatchExternalContexts",
)
_CHOICE_JOIN_TABLES = (
    ("Parts", "part", "part_no"),
    ("Machines", "machine", "machine_id"),
    ("Operators", "operator", "operator_id"),
    ("Suppliers", "supplier", "supplier_id"),
)
#: 一道工序的候选资源在建批目录之外，还要按这些能力与资格表逐项判断是否适用（不读无消费者的 OpTypes）。
OPERATION_CAPABILITY_TABLES = ("MachineOpTypes", "OperatorSkill", "WorkbenchSupplierOpTypes", "WorkbenchOperatorProfiles")


_SORT_EXPRESSIONS = {
    "business_code": "bd.batch_id", "part_no": "bd.part_no", "quantity": "bd.quantity", "due_date": "bd.norm_due",
    "priority": rank_sql("bd.priority", BATCH_PRIORITY_RANKS), "status": rank_sql("bd.derived_status", BATCH_STATUS_RANKS),
}
_FACET_COLUMNS = {
    "business_code": "batch_id",
    "part_no": "part_no",
    "quantity": "quantity",
    "due_date": "norm_due",
    "priority": "priority",
    "status": "derived_status",
}
# 已完工批次的工序仍在当前正式计划里，且最晚实际完工晚于排产起点（参数）或存在合并外协组实际周期不一致：
# 尚未结案，仍须留在选批池中。CROSS JOIN 固定先按批次找工序、再按 (version, op_id) 唯一索引点查，不按版本整版扫计划行。
_UNCLOSED_COMPLETED_SQL = (
    "bd.derived_status='completed'"
    ' AND EXISTS (SELECT 1 FROM "BatchOperations" po CROSS JOIN "Schedule" s WHERE po.batch_id = bd.batch_id'
    ' AND s.version = (SELECT MAX(version) FROM "ScheduleHistory") AND s.op_id = po.id)'
    " AND (bd.last_actual_end > ? OR EXISTS ("
    ' SELECT 1 FROM "BatchOperations" o'
    ' JOIN "BatchExternalContexts" c ON c.operation_id = o.id AND c.merge_mode = \'merged\''
    " AND c.group_id IS NOT NULL AND c.group_ref IS NOT NULL AND c.part_no = bd.part_no AND c.sequence = o.seq"
    ' JOIN "WorkbenchPlanSourceRefs" r ON r.active = 1'
    " AND r.source_key = CAST(o.id AS TEXT)"
    ' JOIN "OperationExecutionStates" e ON e.operation_ref = r.ref'
    " WHERE o.batch_id = bd.batch_id AND o.source = 'external'"
    " GROUP BY o.piece_id, c.group_ref"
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
#: ``gap_check_tables`` 的工序行在原表各列之外多读的台账读数，只供列表“工序缺项”判定用。
_EXECUTION_GAP_COLUMNS = ("rep_cnt", "known_qty", "records_complete")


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
    if "due_date" in column_filters:
        items = column_filters["due_date"]
        clause = _in_or_null_clause(
            norm_due_sql,
            sorted({v for v in items if type(v) is str}),
            any(v is None for v in items),
            params,
        )
        if clause is None:
            return None
        clauses.append(clause)
    if "quantity" in column_filters:
        items = column_filters["quantity"]
        ints = sorted({int(v) for v in items if (type(v) is int or (type(v) is float and v.is_integer())) and 0 <= v <= JS_SAFE_INT_MAX})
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
    norm_due_sql = "CAST(+b.due_date AS TEXT)"
    column_filters = query_filter["column_filters"]
    scalar_clauses = _scalar_filter_clauses(column_filters, norm_due_sql, params)
    if scalar_clauses is None:
        return None
    base_clauses.extend(scalar_clauses)
    if query_filter["query"]:
        needle = query_filter["query"].casefold()
        base_clauses.append(
            "(INSTR(aps_casefold(b.batch_id), ?)>0 OR INSTR(aps_casefold(b.part_no), ?)>0 "
            "OR (p.part_name IS NOT NULL AND INSTR(aps_casefold(p.part_name), ?)>0))"
        )
        params.extend((needle, needle, needle))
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
        " SELECT b.batch_id, r.ref AS batch_ref, b.part_no,"
        f" b.quantity, {norm_due_sql} AS norm_due, b.priority, b.ready_status"
        ' FROM "Batches" b JOIN "Parts" p ON p.part_no = b.part_no'
        f' CROSS JOIN "WorkbenchEntityRefs" r ON r.kind=\'batch\' AND r.active=1 AND r.entity_key=b.batch_id{base_where})'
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


def _resource_owner_keys(
    operations: Sequence[Mapping[str, Any]],
    external_contexts: Sequence[Mapping[str, Any]],
    *,
    part_operations: Sequence[Mapping[str, Any]] = (),
    external_groups: Sequence[Mapping[str, Any]] = (),
    extra_ref_rows: Sequence[Mapping[str, Any]] = (),
) -> Tuple[Set[str], Set[str], Set[str], Set[str]]:
    machine_ids = {op["machine_id"] for op in operations if op["machine_id"] is not None} | {
        row["entity_key"] for row in extra_ref_rows if row["kind"] == "machine"
    }
    operator_ids = {op["operator_id"] for op in operations if op["operator_id"] is not None} | {
        row["entity_key"] for row in extra_ref_rows if row["kind"] == "operator"
    }
    supplier_ids = (
        {op["supplier_id"] for op in operations if op["supplier_id"] is not None}
        | {ctx["supplier_id"] for ctx in external_contexts if ctx["supplier_id"] is not None}
        | {op["supplier_id"] for op in part_operations if op["supplier_id"] is not None}
        | {grp["supplier_id"] for grp in external_groups if grp["supplier_id"] is not None}
        | {row["entity_key"] for row in extra_ref_rows if row["kind"] == "supplier"}
    )
    op_type_ids = (
        {op["op_type_id"] for op in operations if op["op_type_id"] is not None}
        | {op["op_type_id"] for op in part_operations if op["op_type_id"] is not None}
        | {row["entity_key"] for row in extra_ref_rows if row["kind"] == "op_type"}
    )
    return machine_ids, operator_ids, supplier_ids, op_type_ids


def _inspection_subset(
    inspected: Mapping[str, Any], batch_ids: Collection[str]
) -> Tuple[Dict[str, Any], Tuple[Set[str], Set[str], Set[str], Set[str]]]:
    """``inspected`` 是同一读事务里 ``gap_check_tables`` 读出的检查输入，覆盖 ``batch_ids`` 这些批次的全部工序（没有工序的
    批次不在其中）：从中切出它们的工序（去掉缺项判定多读的台账读数）、外协上下文及按实际所有者收窄的资源能力子集（均保 rowid 序），
    与按闭包直接读库得到的行完全一致。"""
    wanted = set(batch_ids)
    operations = [
        {key: value for key, value in row.items() if key not in _EXECUTION_GAP_COLUMNS}
        for row in inspected["BatchOperations"]
        if row["batch_id"] in wanted
    ]
    op_ids = {row["id"] for row in operations}
    external_contexts = [row for row in inspected["BatchExternalContexts"] if row["operation_id"] in op_ids]
    owner_keys = _resource_owner_keys(operations, external_contexts)
    machine_ids, operator_ids, supplier_ids, op_type_ids = owner_keys
    return (
        {
            "BatchOperations": operations,
            "BatchExternalContexts": external_contexts,
            "Machines": [row for row in inspected["Machines"] if row["machine_id"] in machine_ids],
            "MachineOpTypes": [row for row in inspected["MachineOpTypes"] if row["machine_id"] in machine_ids],
            "Operators": [row for row in inspected["Operators"] if row["operator_id"] in operator_ids],
            "OperatorMachine": [
                row
                for row in inspected["OperatorMachine"]
                if row["operator_id"] in operator_ids and row["machine_id"] in machine_ids
            ],
            "OperatorSkill": [row for row in inspected["OperatorSkill"] if row["operator_id"] in operator_ids],
            "WorkbenchOperatorProfiles": [
                row for row in inspected["WorkbenchOperatorProfiles"] if row["operator_id"] in operator_ids
            ],
            "OpTypes": [row for row in inspected["OpTypes"] if row["op_type_id"] in op_type_ids],
            "Suppliers": [row for row in inspected["Suppliers"] if row["supplier_id"] in supplier_ids],
            "WorkbenchSupplierOpTypes": [
                row for row in inspected["WorkbenchSupplierOpTypes"] if row["supplier_id"] in supplier_ids
            ],
        },
        owner_keys,
    )


def _readiness_subset(readiness: Mapping[str, Any], batch_ids: Collection[str]) -> Dict[str, Any]:
    """``readiness`` 是同一读事务里判有效齐套读出的 ``material_readiness_tables``，覆盖 ``batch_ids`` 这些批次的全部物料需求
    （没挂需求的批次不在其中）：从中取出它们的需求与到料（仍按 rowid 先后），与直接读这些批次得到的行完全相同。"""
    wanted = set(batch_ids)
    materials = [row for row in readiness["BatchMaterials"] if row["batch_id"] in wanted]
    req_ids = {row["id"] for row in materials}
    return {
        "BatchMaterials": materials,
        "BatchMaterialArrivals": [row for row in readiness["BatchMaterialArrivals"] if row["requirement_id"] in req_ids],
    }


class WorkbenchBatchFactsRepository(BaseRepository):
    def _count_stage1_built(
        self, candidate_cte: str, derived_clauses: Sequence[str], params: Sequence[Any]
    ) -> int:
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
                f"ORDER BY ({sort_expr} IS NULL) {direction}, {sort_expr} {direction}, cb.batch_id ASC LIMIT ? OFFSET ?",
                tuple(params) + (query_filter["size"], offset),
            )
        else:
            sort_expr = _SORT_EXPRESSIONS[query_filter["sort"]]
            page_rows = self.fetchall(
                f"{cte_sql} SELECT bd.batch_ref FROM batch_derived bd{derived_where} "
                f"ORDER BY ({sort_expr} IS NULL) {direction}, {sort_expr} {direction}, bd.batch_id ASC LIMIT ? OFFSET ?",
                tuple(params) + (query_filter["size"], offset),
            )
        return {**stats, "page_refs": [row["batch_ref"] for row in page_rows]}

    def count_stage1(self, query_filter: Mapping[str, Any]) -> int:
        built = _build_candidate_batches_cte(query_filter)
        if built is None:
            return 0
        candidate_cte, derived_clauses, params = built
        return self._count_stage1_built(candidate_cte, derived_clauses, params)

    def query_export_refs_stage1(
        self, query_filter: Mapping[str, Any], *, max_rows: int
    ) -> Tuple[int, List[str]]:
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
                f"ORDER BY ({sort_expr} IS NULL) {direction}, {sort_expr} {direction}, cb.batch_id ASC",
                tuple(params),
            )
        else:
            cte_sql, derived_where = _stage1_derived_sql(candidate_cte, derived_clauses)
            sort_expr = _SORT_EXPRESSIONS[query_filter["sort"]]
            rows = self.fetchall(
                f"{cte_sql} SELECT bd.batch_ref FROM batch_derived bd{derived_where} "
                f"ORDER BY ({sort_expr} IS NULL) {direction}, {sort_expr} {direction}, bd.batch_id ASC",
                tuple(params),
            )
        return total, [item["batch_ref"] for item in rows]

    def query_facet_values_stage1(
        self, query_filter: Mapping[str, Any], field: str, *, max_values: int
    ) -> List[Any]:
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
                f"{candidate_cte} SELECT cb.batch_id, cb.batch_ref, cb.part_no, cb.quantity, "
                "cb.norm_due, cb.priority, cb.ready_status, "
                'EXISTS (SELECT 1 FROM "BatchMaterials" bm WHERE bm.batch_id=cb.batch_id) AS has_materials '
                "FROM candidate_batches cb",
                tuple(params),
            )
        cte_sql, derived_where = _stage1_derived_sql(candidate_cte, derived_clauses)
        return self.fetchall(
            f"{cte_sql} SELECT bd.batch_id, bd.batch_ref, bd.part_no, bd.quantity, "
            "bd.norm_due, bd.priority, bd.ready_status, bd.derived_status, "
            f"bd.op_cnt, bd.has_materials FROM batch_derived bd{derived_where}",
            tuple(params),
        )

    def material_readiness_tables(
        self, batch_ids: Collection[str], *, ordered: bool = True
    ) -> Dict[str, List[Dict[str, Any]]]:
        """``batch_ids`` 这些批次的物料齐套两表：需求（含三态复核列）与分批到料（``ordered=True`` 时按 rowid 先后）。"""
        materials = self._fetch_union_by_rowid(
            "BatchMaterials", (), [("batch_id IN (SELECT value FROM json_each(?))", batch_ids)], ordered=ordered
        )
        req_ids = [row["id"] for row in materials]
        return {
            "BatchMaterials": materials,
            "BatchMaterialArrivals": self._fetch_union_by_rowid(
                "BatchMaterialArrivals",
                (),
                [("requirement_id IN (SELECT value FROM json_each(?))", req_ids)],
                ordered=ordered,
            ),
        }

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
        machine_ids, operator_ids, supplier_ids, op_type_ids = _resource_owner_keys(operations, external_contexts)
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
            'SELECT o.*, COALESCE(oes.active_report_count,0) AS rep_cnt, '
            'COALESCE(oes.known_completed_quantity,0) AS known_qty, '
            "CASE WHEN o.source='external' THEN COALESCE(oes.external_complete_flag,0) "
            'ELSE COALESCE(oes.internal_complete_flag,0) END AS records_complete FROM "BatchOperations" o '
            'CROSS JOIN "WorkbenchPlanSourceRefs" psr ON psr.active=1 AND psr.source_key=CAST(o.id AS TEXT) '
            'LEFT JOIN "OperationExecutionStates" oes ON oes.operation_ref = psr.ref '
            "WHERE o.batch_id IN (SELECT value FROM json_each(?)) ORDER BY o.rowid",
            (json.dumps(list(batch_ids)),),
        )
        return {"BatchOperations": operations, **self._inspection_tables(operations)}

    def plan_reference_counts(self, op_ids: Optional[Sequence[int]] = None) -> Dict[int, int]:
        if op_ids is not None:
            if not op_ids:
                return {}
            rows = self.fetchall(
                "SELECT p.op_id, COUNT(*) AS reference_count FROM Schedule p "
                "WHERE p.op_id IN (SELECT value FROM json_each(?)) GROUP BY p.op_id ORDER BY p.op_id",
                (json.dumps(list(op_ids)),),
            )
            return {row["op_id"]: row["reference_count"] for row in rows}
        rows = self.fetchall("SELECT p.op_id, COUNT(*) AS reference_count FROM Schedule p JOIN BatchOperations o ON o.id=p.op_id GROUP BY p.op_id ORDER BY p.op_id")
        return {row["op_id"]: row["reference_count"] for row in rows}

    def _all_outsourcing_receipt_counts(self) -> Dict[str, int]:
        rows = self.fetchall(
            'SELECT batch_ref, COUNT(*) AS cnt FROM "WorkbenchOutsourcingReceipts" GROUP BY batch_ref'
        )
        return {row["batch_ref"]: row["cnt"] for row in rows}

    def _outsourcing_receipt_counts(self, batch_refs: Sequence[str]) -> Dict[str, int]:
        if not batch_refs:
            return {}
        rows = self.fetchall(
            'SELECT batch_ref, COUNT(*) AS cnt FROM "WorkbenchOutsourcingReceipts" '
            "WHERE batch_ref IN (SELECT value FROM json_each(?)) GROUP BY batch_ref",
            (json.dumps(list(batch_refs)),),
        )
        return {row["batch_ref"]: row["cnt"] for row in rows}

    def whole_tables(self) -> Dict[str, Any]:
        tables: Dict[str, Any] = {
            table: self.fetchall(raw_table_select_sql(table) + " ORDER BY rowid") for table in BATCH_FACT_TABLES
        }
        tables["outsourcing_receipt_counts"] = self._all_outsourcing_receipt_counts()
        return tables

    def _fetch_union_by_rowid(
        self,
        table: str,
        fixed_clauses: Sequence[str],
        in_clauses: Sequence[Tuple[str, Collection[Any]]],
        *,
        ordered: bool = True,
    ) -> List[Dict[str, Any]]:
        active_in = [(clause, vals) for clause, vals in in_clauses if vals]
        if not fixed_clauses and not active_in:
            return []
        parts = list(fixed_clauses) + [clause for clause, _vals in active_in]
        params = tuple(json.dumps(list(vals)) for _clause, vals in active_in)
        order_sql = " ORDER BY rowid" if ordered else ""
        return self.fetchall(
            f"{raw_table_select_sql(table)} WHERE " + " OR ".join(f"({p})" for p in parts) + order_sql,
            params,
        )

    def _scoped_static_resource_tables(
        self,
        *,
        machine_ids: Collection[str],
        operator_ids: Collection[str],
        supplier_ids: Collection[str],
        op_type_ids: Collection[str],
        ordered: bool = True,
    ) -> Dict[str, List[Dict[str, Any]]]:
        order_sql = " ORDER BY rowid" if ordered else ""
        operator_machines = (
            self.fetchall(
                f"{raw_table_select_sql('OperatorMachine')} "
                "WHERE operator_id IN (SELECT value FROM json_each(?)) "
                f"AND machine_id IN (SELECT value FROM json_each(?)){order_sql}",
                (json.dumps(list(operator_ids)), json.dumps(list(machine_ids))),
            )
            if operator_ids and machine_ids
            else []
        )
        return {
            "Machines": self._fetch_union_by_rowid("Machines", (), [("machine_id IN (SELECT value FROM json_each(?))", machine_ids)], ordered=ordered),
            "MachineOpTypes": self._fetch_union_by_rowid("MachineOpTypes", (), [("machine_id IN (SELECT value FROM json_each(?))", machine_ids)], ordered=ordered),
            "Operators": self._fetch_union_by_rowid("Operators", (), [("operator_id IN (SELECT value FROM json_each(?))", operator_ids)], ordered=ordered),
            "OperatorMachine": operator_machines,
            "OperatorSkill": self._fetch_union_by_rowid("OperatorSkill", (), [("operator_id IN (SELECT value FROM json_each(?))", operator_ids)], ordered=ordered),
            "WorkbenchOperatorProfiles": self._fetch_union_by_rowid("WorkbenchOperatorProfiles", (), [("operator_id IN (SELECT value FROM json_each(?))", operator_ids)], ordered=ordered),
            "OpTypes": self._fetch_union_by_rowid("OpTypes", (), [("op_type_id IN (SELECT value FROM json_each(?))", op_type_ids)], ordered=ordered),
            "Suppliers": self._fetch_union_by_rowid("Suppliers", (), [("supplier_id IN (SELECT value FROM json_each(?))", supplier_ids)], ordered=ordered),
            "WorkbenchSupplierOpTypes": self._fetch_union_by_rowid("WorkbenchSupplierOpTypes", (), [("supplier_id IN (SELECT value FROM json_each(?))", supplier_ids)], ordered=ordered),
        }

    def _fetch_entity_refs_by_refs(
        self,
        refs: Iterable[str],
        *,
        kind: Optional[str] = None,
        active_only: bool = False,
    ) -> List[Dict[str, Any]]:
        ref_list = list(refs)
        if not ref_list:
            return []
        clauses = ["r.ref = j.value"]
        params: List[Any] = [json.dumps(ref_list)]
        if kind is not None:
            clauses.append("r.kind = ?")
            params.append(kind)
        if active_only:
            clauses.append("r.active = 1")
        return self.fetchall(
            'SELECT r.* FROM json_each(?) AS j '
            'CROSS JOIN "WorkbenchEntityRefs" AS r '
            f"ON {' AND '.join(clauses)} "
            "ORDER BY r.rowid",
            tuple(params),
        )

    def _fetch_active_entity_refs_by_pairs(
        self,
        pairs: Iterable[Tuple[str, Any]],
        *,
        seed_rows: Sequence[Dict[str, Any]] = (),
    ) -> List[Dict[str, Any]]:
        seeded_active = {
            (row["kind"], row["entity_key"]) for row in seed_rows if row["active"]
        }
        unique_pairs = sorted(
            {
                pair
                for kind, key in pairs
                if key is not None
                for pair in ((kind, str(key)),)
                if pair not in seeded_active
            }
        )
        fetched = (
            self.fetchall(
                'SELECT r.* FROM json_each(?) AS p '
                'CROSS JOIN "WorkbenchEntityRefs" AS r '
                "ON r.kind = json_extract(p.value, '$[0]') "
                "AND r.entity_key = json_extract(p.value, '$[1]') "
                "AND r.active = 1 "
                "ORDER BY r.rowid",
                (json.dumps(unique_pairs),),
            )
            if unique_pairs
            else []
        )
        return [*seed_rows, *fetched] if seed_rows else fetched

    def _scoped_relation_tables(
        self,
        batches: List[Dict[str, Any]],
        batch_ids: List[str],
        part_nos: Collection[str],
        seed_entity_refs: Sequence[Dict[str, Any]],
        *,
        readiness: Optional[Mapping[str, Any]] = None,
        inspected: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        batch_id_set = set(batch_ids)
        if inspected is None:
            operations = self._fetch_union_by_rowid(
                "BatchOperations", (), [("batch_id IN (SELECT value FROM json_each(?))", batch_ids)]
            )
            op_ids = [row["id"] for row in operations]
            external_contexts = self._fetch_union_by_rowid(
                "BatchExternalContexts", (), [("operation_id IN (SELECT value FROM json_each(?))", op_ids)]
            )
            owner_keys = _resource_owner_keys(operations, external_contexts)
            machine_ids, operator_ids, supplier_ids, op_type_ids = owner_keys
            inspection = {
                "BatchOperations": operations,
                "BatchExternalContexts": external_contexts,
                **self._scoped_static_resource_tables(
                    machine_ids=machine_ids,
                    operator_ids=operator_ids,
                    supplier_ids=supplier_ids,
                    op_type_ids=op_type_ids,
                ),
            }
        else:
            inspection, owner_keys = _inspection_subset(inspected, batch_ids)
            machine_ids, operator_ids, supplier_ids, op_type_ids = owner_keys
        op_ids = [row["id"] for row in inspection["BatchOperations"]]
        material_tables = (
            self.material_readiness_tables(batch_ids)
            if readiness is None
            else _readiness_subset(readiness, batch_ids)
        )
        req_ids = [row["id"] for row in material_tables["BatchMaterials"]]
        material_ids = {row["material_id"] for row in material_tables["BatchMaterials"]}
        pairs: List[Tuple[str, Any]] = [
            *(("batch", bid) for bid in (row["batch_id"] for row in batches)),
            *(("part", pno) for pno in part_nos),
            *(("machine", mid) for mid in machine_ids),
            *(("operator", oid) for oid in operator_ids),
            *(("supplier", sid) for sid in supplier_ids),
            *(("op_type", otid) for otid in op_type_ids),
            *(("material", mat_id) for mat_id in material_ids),
        ]
        entity_refs = self._fetch_active_entity_refs_by_pairs(pairs, seed_rows=seed_entity_refs)
        active_batch_refs = [
            row["ref"]
            for row in entity_refs
            if row["kind"] == "batch" and row["active"] and row["entity_key"] in batch_id_set
        ]
        return {
            "Batches": batches,
            "Parts": self._fetch_union_by_rowid("Parts", (), [("part_no IN (SELECT value FROM json_each(?))", part_nos)]),
            "PartOperations": [],
            "ExternalGroups": [],
            **material_tables,
            "BatchMaterialStages": self._fetch_union_by_rowid(
                "BatchMaterialStages",
                (),
                [
                    ("requirement_id IN (SELECT value FROM json_each(?))", req_ids),
                    ("operation_id IN (SELECT value FROM json_each(?))", op_ids),
                ],
            ),
            "BatchQuantitySplits": self._fetch_union_by_rowid(
                "BatchQuantitySplits",
                (),
                [
                    ("source_batch_id IN (SELECT value FROM json_each(?))", batch_ids),
                    ("child_batch_id IN (SELECT value FROM json_each(?))", batch_ids),
                ],
            ),
            "Materials": self._fetch_union_by_rowid(
                "Materials", (), [("material_id IN (SELECT value FROM json_each(?))", material_ids)]
            ),
            "WorkbenchEntityRefs": entity_refs,
            "outsourcing_receipt_counts": self._outsourcing_receipt_counts(active_batch_refs),
            **inspection,
        }

    def _active_batches_with_refs(
        self, target_refs: Sequence[str]
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        unique_refs = list(dict.fromkeys(target_refs))
        if not unique_refs:
            return [], []
        joined = self.fetchall(
            "SELECT r.ref AS _ref, r.kind AS _kind, r.entity_key AS _entity_key, "
            "r.revision AS _revision, r.active AS _active, "
            f"{raw_table_columns_sql('Batches', alias='b')} "
            "FROM json_each(?) AS j "
            'CROSS JOIN "WorkbenchEntityRefs" AS r '
            "ON r.ref = j.value AND r.kind = 'batch' AND r.active = 1 "
            'CROSS JOIN "Batches" AS b ON b.batch_id = r.entity_key '
            "ORDER BY b.rowid",
            (json.dumps(unique_refs),),
        )
        entity_refs: List[Dict[str, Any]] = []
        batches: List[Dict[str, Any]] = []
        for row in joined:
            entity_refs.append(
                {
                    "ref": row.pop("_ref"),
                    "kind": row.pop("_kind"),
                    "entity_key": row.pop("_entity_key"),
                    "revision": row.pop("_revision"),
                    "active": row.pop("_active"),
                }
            )
            batches.append(row)
        return batches, entity_refs

    def closure_batch_tables(
        self, target_refs: Sequence[str], *, include_batch_codes: bool = False,
        readiness: Optional[Mapping[str, Any]] = None, inspected: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """``target_refs`` 这些批次的完整关联闭包。``readiness`` 与 ``inspected`` 是同一读事务里列表判有效齐套与“工序缺项”
        已读出的 ``material_readiness_tables`` 与 ``gap_check_tables``，覆盖这些批次；给了哪份就从中切出这些批次的物料齐套
        两表，或工序、外协上下文与按实际引用收窄的资源目录，不再读第二遍。"""
        batches, batch_refs = self._active_batches_with_refs(target_refs)
        if not batches:
            empty_tables: Dict[str, Any] = {table: [] for table in BATCH_FACT_TABLES}
            empty_tables["WorkbenchEntityRefs"] = batch_refs
            empty_tables["outsourcing_receipt_counts"] = {}
            if include_batch_codes:
                empty_tables["batch_codes"] = self.batch_codes()
            return empty_tables
        batch_ids = [row["batch_id"] for row in batches]
        part_nos = {row["part_no"] for row in batches}
        tables = self._scoped_relation_tables(
            batches, batch_ids, part_nos, batch_refs, readiness=readiness, inspected=inspected
        )
        if include_batch_codes:
            tables["batch_codes"] = self.batch_codes()
        return tables

    def import_preview_tables(
        self,
        batch_codes: Sequence[str],
        part_nos: Sequence[str],
        *,
        import_mode: str,
        quantity_values_by_code: Mapping[str, int],
        ready_values_by_code: Mapping[str, Any],
    ) -> Dict[str, Any]:
        batches = self.fetchall(
            f"{raw_table_select_sql('Batches')} WHERE batch_id IN (SELECT value FROM json_each(?)) ORDER BY rowid",
            (json.dumps(list(batch_codes)),),
        ) if batch_codes else []
        matched_ids = [row["batch_id"] for row in batches]
        all_parts = set(part_nos) | {row["part_no"] for row in batches}
        if not batches or import_mode == "append":
            light: Dict[str, Any] = {table: [] for table in BATCH_FACT_TABLES}
            light["Batches"] = batches
            light["Parts"] = self._fetch_union_by_rowid("Parts", (), [("part_no IN (SELECT value FROM json_each(?))", all_parts)])
            light["WorkbenchEntityRefs"] = self._fetch_active_entity_refs_by_pairs(
                [*(("part", pno) for pno in all_parts), *(("batch", bid) for bid in matched_ids)]
            )
            light["outsourcing_receipt_counts"] = {}
            light["material_batch_ids"] = set()
            return light
        full_ids: List[str] = []
        material_only_ids: List[str] = []
        for row in batches:
            code = row["batch_id"]
            if code in quantity_values_by_code and quantity_values_by_code[code] != row["quantity"]:
                full_ids.append(code)
            elif code in ready_values_by_code and ready_values_by_code[code] != READY_STATUS_LABELS[row["ready_status"]]:
                material_only_ids.append(code)
        if not full_ids:
            light = {table: [] for table in BATCH_FACT_TABLES}
            light["Batches"] = batches
            light["Parts"] = self._fetch_union_by_rowid("Parts", (), [("part_no IN (SELECT value FROM json_each(?))", all_parts)])
            light["WorkbenchEntityRefs"] = self._fetch_active_entity_refs_by_pairs(
                [*(("part", pno) for pno in all_parts), *(("batch", bid) for bid in matched_ids)]
            )
            light["outsourcing_receipt_counts"] = {}
            light["material_batch_ids"] = self.batch_ids_with_materials(material_only_ids)
            return light
        tables = self._scoped_relation_tables(batches, full_ids, all_parts, ())
        material_ids = {row["batch_id"] for row in tables["BatchMaterials"]}
        if material_only_ids:
            material_ids |= self.batch_ids_with_materials(material_only_ids)
        tables["material_batch_ids"] = material_ids
        return tables

    def batch_ids_with_materials(self, batch_ids: Collection[str]) -> Set[str]:
        """返回 ``batch_ids`` 中挂有至少一条物料需求的批次号集合（轻量存在性查询，不读工序/台账/外协）。"""
        if not batch_ids:
            return set()
        rows = self.fetchall(
            'SELECT DISTINCT batch_id FROM "BatchMaterials" WHERE batch_id IN (SELECT value FROM json_each(?))',
            (json.dumps(list(batch_ids)),),
        )
        return {row["batch_id"] for row in rows}

    def batch_has_materials(self, batch_id: str) -> bool:
        """单批是否挂有物料需求（仅用于只改齐套状态时的轻量判断）。"""
        return self.fetchone('SELECT 1 AS present FROM "BatchMaterials" WHERE batch_id=? LIMIT 1', (batch_id,)) is not None

    def import_apply_tables(self, *, batch_refs: Sequence[str], part_refs: Sequence[str], create_codes: Sequence[str]) -> Dict[str, Any]:
        unique_refs = list(dict.fromkeys((*batch_refs, *part_refs)))
        joined = (
            self.fetchall(
                "SELECT r.ref AS _ref, r.kind AS _kind, r.entity_key AS _entity_key, "
                "r.revision AS _revision, r.active AS _active, "
                f"{raw_table_columns_sql('Batches', alias='b')} "
                "FROM json_each(?) AS j "
                'CROSS JOIN "WorkbenchEntityRefs" AS r '
                "ON r.ref = j.value AND r.kind IN ('batch', 'part') "
                'LEFT JOIN "Batches" AS b '
                "ON r.kind = 'batch' AND r.active = 1 AND b.batch_id = r.entity_key "
                "ORDER BY r.rowid",
                (json.dumps(unique_refs),),
            )
            if unique_refs
            else []
        )
        entity_refs: List[Dict[str, Any]] = []
        batches: List[Dict[str, Any]] = []
        for row in joined:
            entity_refs.append(
                {
                    "ref": row.pop("_ref"),
                    "kind": row.pop("_kind"),
                    "entity_key": row.pop("_entity_key"),
                    "revision": row.pop("_revision"),
                    "active": row.pop("_active"),
                }
            )
            if row["batch_id"] is not None:
                batches.append(row)
        part_nos = {row["part_no"] for row in batches} | {row["entity_key"] for row in entity_refs if row["kind"] == "part" and row["active"]}
        parts = self._fetch_union_by_rowid("Parts", (), [("part_no IN (SELECT value FROM json_each(?))", part_nos)])
        existing_codes = {
            row["batch_id"] for row in self.fetchall(
                'SELECT batch_id FROM "Batches" WHERE batch_id IN (SELECT value FROM json_each(?))',
                (json.dumps(list(create_codes)),),
            )
        } if create_codes else set()
        return {"Batches": batches, "Parts": parts, "WorkbenchEntityRefs": entity_refs, "batch_codes": existing_codes | {row["batch_id"] for row in batches}}

    def _fetch_batch_refs(self, target_refs: Sequence[str]) -> List[Dict[str, Any]]:
        return self._fetch_entity_refs_by_refs(target_refs, kind="batch")

    def scoped_batch_refs(self, target_refs: Sequence[str]) -> Dict[str, List[Dict[str, Any]]]:
        """仅按永久编号查询所选批次身份（``WorkbenchEntityRefs``），不读 ``Batches`` 与 ``Parts``。"""
        return {"WorkbenchEntityRefs": self._fetch_batch_refs(target_refs)}

    def _scoped_batch_headers(self, target_refs: Sequence[str]) -> Dict[str, List[Dict[str, Any]]]:
        batches, entity_refs = self._active_batches_with_refs(target_refs)
        return {"Batches": batches, "WorkbenchEntityRefs": entity_refs}

    def scoped_entity_tables(self, target_refs: Sequence[str]) -> Dict[str, List[Dict[str, Any]]]:
        tables = self._scoped_batch_headers(target_refs)
        return {**tables, "Parts": self._fetch_union_by_rowid("Parts", (), [("part_no IN (SELECT value FROM json_each(?))", {row["part_no"] for row in tables["Batches"]})])}

    def export_tables(self, target_refs: Sequence[str]) -> Dict[str, Any]:
        """批次清单导出（``BatchExportProjection.export_entity``）读的全部事实：批次身份、批次头、三态 ``batch_statuses`` 与物料齐套两表，不读 ``Parts``、工序行与台账明细。"""
        tables = self._scoped_batch_headers(target_refs)
        batch_ids = [row["batch_id"] for row in tables["Batches"]]
        return {**tables, "batch_statuses": self.batch_statuses(batch_ids), **self.material_readiness_tables(batch_ids, ordered=False)}

    def batch_codes(self) -> Set[str]:
        return {row["batch_id"] for row in self.fetchall('SELECT batch_id FROM "Batches"')}

    def batch_exists(self, batch_id: str) -> bool:
        return self.fetchone('SELECT 1 AS present FROM "Batches" WHERE batch_id=? LIMIT 1', (batch_id,)) is not None

    def active_batch_with_identity_by_ref(
        self, ref: str
    ) -> Optional[Tuple[WorkbenchEntityIdentity, Dict[str, Any]]]:
        row = self.fetchone(
            f"SELECT ref AS _ref, revision AS _revision, {raw_table_columns_sql('Batches', alias='b')} "
            'FROM "WorkbenchEntityRefs" '
            'CROSS JOIN "Batches" AS b ON b.batch_id = entity_key '
            "WHERE ref = ? AND kind = 'batch' AND active = 1",
            (ref,),
        )
        if row is None:
            return None
        ref_val = row.pop("_ref")
        revision = row.pop("_revision")
        return WorkbenchEntityIdentity(ref_val, "batch", row["batch_id"], revision, True), row

    def active_part_by_ref(self, ref: str) -> Optional[Dict[str, Any]]:
        return self.fetchone(
            f"SELECT {raw_table_columns_sql('Parts', alias='p')} "
            'FROM "WorkbenchEntityRefs" AS r '
            'CROSS JOIN "Parts" AS p ON p.part_no = r.entity_key '
            "WHERE r.ref = ? AND r.kind = 'part' AND r.active = 1",
            (ref,),
        )

    def single_batch_tables(
        self,
        batch_row: Dict[str, Any],
        batch_identity: WorkbenchEntityIdentity,
        *,
        include_template: bool = False,
        include_batch_codes: bool = False,
        extra_refs: Sequence[str] = (),
    ) -> Dict[str, Any]:
        batch_id, part_no = batch_row["batch_id"], batch_row["part_no"]
        batch_ref = batch_identity.ref
        operations = self.fetchall(f"{raw_table_select_sql('BatchOperations')} WHERE batch_id=? ORDER BY rowid", (batch_id,))
        op_sub, req_sub = 'SELECT id FROM "BatchOperations" WHERE batch_id=?', 'SELECT id FROM "BatchMaterials" WHERE batch_id=?'
        external_contexts = self.fetchall(f"{raw_table_select_sql('BatchExternalContexts')} WHERE operation_id IN ({op_sub}) ORDER BY rowid", (batch_id,))
        batch_materials = self.fetchall(f"{raw_table_select_sql('BatchMaterials')} WHERE batch_id=? ORDER BY rowid", (batch_id,))
        arrivals = self.fetchall(f"{raw_table_select_sql('BatchMaterialArrivals')} WHERE requirement_id IN ({req_sub}) ORDER BY rowid", (batch_id,))
        stages = self.fetchall(f"{raw_table_select_sql('BatchMaterialStages')} WHERE requirement_id IN ({req_sub}) OR operation_id IN ({op_sub}) ORDER BY rowid", (batch_id, batch_id))
        splits = self.fetchall(f"{raw_table_select_sql('BatchQuantitySplits')} WHERE source_batch_id=? OR child_batch_id=? ORDER BY rowid", (batch_id, batch_id))
        receipt_cnt = int(
            self.fetchvalue(
                'SELECT COUNT(*) FROM "WorkbenchOutsourcingReceipts" WHERE batch_ref=?',
                (batch_ref,),
            )
        )
        parts = self.fetchall(raw_table_select_sql("Parts") + " WHERE part_no=? ORDER BY rowid", (part_no,))
        part_operations = (
            self.fetchall(
                f"{raw_table_select_sql('PartOperations')} WHERE part_no=? AND status='active' ORDER BY rowid",
                (part_no,),
            )
            if include_template
            else []
        )
        external_groups = (
            self.fetchall(f"{raw_table_select_sql('ExternalGroups')} WHERE part_no=? ORDER BY rowid", (part_no,))
            if include_template
            else []
        )
        extra_ref_rows = self._fetch_entity_refs_by_refs(
            (ref for ref in extra_refs if ref != batch_ref),
            active_only=True,
        )
        machine_ids, operator_ids, supplier_ids, op_type_ids = _resource_owner_keys(
            operations,
            external_contexts,
            part_operations=part_operations,
            external_groups=external_groups,
            extra_ref_rows=extra_ref_rows,
        )
        material_ids = {row["material_id"] for row in batch_materials} | {
            row["entity_key"] for row in extra_ref_rows if row["kind"] == "material"
        }
        seed_rows = [
            {
                "ref": batch_ref,
                "kind": batch_identity.kind,
                "entity_key": batch_identity.entity_key,
                "revision": batch_identity.revision,
                "active": int(batch_identity.active),
            },
            *extra_ref_rows,
        ]
        pairs: List[Tuple[str, Any]] = [
            ("part", part_no),
            *(("machine", mid) for mid in machine_ids),
            *(("operator", oid) for oid in operator_ids),
            *(("supplier", sid) for sid in supplier_ids),
            *(("op_type", otid) for otid in op_type_ids),
            *(("material", mat_id) for mat_id in material_ids),
        ]
        if include_template:
            pairs.extend(("template_operation", op["id"]) for op in part_operations)
            pairs.extend(("template_external_group", grp["group_id"]) for grp in external_groups)
        entity_refs = self._fetch_active_entity_refs_by_pairs(pairs, seed_rows=seed_rows)
        tables: Dict[str, Any] = {
            "Batches": [batch_row],
            "BatchOperations": operations,
            "Parts": parts,
            "PartOperations": part_operations,
            "ExternalGroups": external_groups,
            "BatchMaterials": batch_materials,
            "BatchMaterialStages": stages,
            "BatchMaterialArrivals": arrivals,
            "BatchQuantitySplits": splits,
            "outsourcing_receipt_counts": {batch_ref: receipt_cnt} if receipt_cnt else {},
            "BatchExternalContexts": external_contexts,
            **self._scoped_static_resource_tables(
                machine_ids=machine_ids,
                operator_ids=operator_ids,
                supplier_ids=supplier_ids,
                op_type_ids=op_type_ids,
            ),
            "Materials": self._fetch_union_by_rowid(
                "Materials", (), [("material_id IN (SELECT value FROM json_each(?))", material_ids)]
            ),
            "WorkbenchSupplierProfiles": (
                self._fetch_union_by_rowid(
                    "WorkbenchSupplierProfiles",
                    (),
                    [("supplier_id IN (SELECT value FROM json_each(?))", supplier_ids)],
                )
                if include_template
                else []
            ),
            "WorkbenchEntityRefs": entity_refs,
        }
        if include_batch_codes:
            tables["batch_codes"] = self.batch_codes()
        return tables

    def choice_tables(self) -> Dict[str, List[Dict[str, Any]]]:
        tables = {
            table: self.fetchall(
                f'SELECT t.*, r.ref FROM "{table}" AS t '
                'CROSS JOIN "WorkbenchEntityRefs" AS r '
                f"ON r.kind = '{kind}' AND r.active = 1 AND r.entity_key = t.{key} "
                "ORDER BY t.rowid"
            )
            for table, kind, key in _CHOICE_JOIN_TABLES
        }
        tables["OperatorMachine"] = self.fetchall('SELECT * FROM "OperatorMachine" ORDER BY rowid')
        return tables

    def operation_choice_tables(self) -> Dict[str, List[Dict[str, Any]]]:
        """The creation catalog with the capability tables one operation's resource choices are judged against."""
        tables = self.choice_tables()
        tables.update({table: self.fetchall(raw_table_select_sql(table) + " ORDER BY rowid") for table in OPERATION_CAPABILITY_TABLES})
        return tables

    def operation_choice_row(self, batch_ref: str, operation_ref: str) -> Optional[Dict[str, Any]]:
        """The source and work type of the operation ``operation_ref`` names, only while it belongs to the active
        batch ``batch_ref`` names; one point lookup over the two permanent refs."""
        return self.fetchone(
            'SELECT bo.source, bo.op_type_id '
            'FROM "WorkbenchPlanSourceRefs" o '
            'CROSS JOIN "BatchOperations" bo ON bo.id = CAST(o.source_key AS INTEGER) '
            'CROSS JOIN "WorkbenchEntityRefs" b '
            "ON b.kind = 'batch' AND b.active = 1 AND b.entity_key = bo.batch_id "
            "WHERE o.ref = ? AND o.active = 1 AND b.ref = ?",
            (operation_ref, batch_ref),
        )
