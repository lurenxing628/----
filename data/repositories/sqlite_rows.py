"""Read SQLite storage classes independently of connection date converters, and the SQL forms of shared
execution rules."""


from typing import Any, Dict, Tuple

RAW_TABLE_COLUMNS: Dict[str, Tuple[str, ...]] = {
    "Batches": (
        "batch_id", "part_no", "part_name", "quantity", "+due_date", "priority",
        "ready_status", "+ready_date", "remark", "created_at", "updated_at", "plan_code", "pinned",
    ),
    "WorkCalendar": ("+date", "day_type", "efficiency", "allow_normal", "allow_urgent", "remark", "periods_json"),
}


def raw_table_columns_sql(table: str, *, alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    specs = RAW_TABLE_COLUMNS.get(table)
    if specs is None:
        return f"{prefix}*"
    parts = []
    for spec in specs:
        if spec.startswith("+"):
            col = spec[1:]
            parts.append(f'+{prefix}"{col}" AS "{col}"')
        else:
            parts.append(f"{prefix}{spec}")
    return ", ".join(parts)


RAW_SELECTABLE_TABLES: Tuple[str, ...] = (
    "BatchExternalContexts",
    "BatchMaterialArrivals",
    "BatchMaterialStages",
    "BatchMaterials",
    "BatchOperations",
    "BatchQuantitySplits",
    "Batches",
    "ExternalGroups",
    "MachineDowntimes",
    "MachineOpTypes",
    "Machines",
    "Materials",
    "OpTypes",
    "OperatorMachine",
    "OperatorSkill",
    "Operators",
    "PartOperations",
    "Parts",
    "SchemaVersion",
    "Suppliers",
    "WorkCalendar",
    "WorkbenchDashboardDowntimeRefs",
    "WorkbenchEntityRefs",
    "WorkbenchMachineGroupMembers",
    "WorkbenchMachineGroups",
    "WorkbenchOpTypePolicies",
    "WorkbenchOperatorProfiles",
    "WorkbenchShiftProfiles",
    "WorkbenchSupplierOpTypes",
    "WorkbenchSupplierProfiles",
)

_RAW_TABLE_SELECTS: Dict[str, str] = {
    name: f'SELECT {raw_table_columns_sql(name)} FROM "{name}"'
    for name in RAW_SELECTABLE_TABLES
}


def raw_table_select_sql(table: str) -> str:
    return _RAW_TABLE_SELECTS[table]


def sql_order(value: Any) -> Tuple[int, Any]:
    """SQLite ORDER BY 的存储类顺序：NULL < 数值 < 文本 < BLOB，同类再比原值。"""
    if value is None:
        return (0, "")
    if type(value) in (int, float):
        return (1, value)
    if isinstance(value, str):
        return (2, value)
    if isinstance(value, (bytes, bytearray)):
        return (3, bytes(value))
    raise TypeError("Unsupported SQLite storage value: " + type(value).__name__)


def sql_target_quantity_expr(*, piece_id_sql: str, batch_quantity_sql: str) -> str:
    """工序目标数量的 SQL 写法，与 ``core.models.target_quantity.target_quantity`` 同构；实参是仓储常量拼出的列名。"""
    return f"(CASE WHEN {piece_id_sql} IS NOT NULL THEN 1 ELSE {batch_quantity_sql} END)"


def sql_execution_state_expr(*, target_sql: str, rep_cnt_sql: str, known_qty_sql: str, unk_qty_sql: str,
                             records_complete_sql: str, any_end_sql: str) -> str:
    """工序台账四态的 SQL 写法，与 ``classify_execution_state`` 逐条件同构；实参是仓储常量拼出的 SQL 片段。"""
    return (
        f"(CASE WHEN {rep_cnt_sql} > 0 AND {target_sql} IS NOT NULL AND {known_qty_sql} = {target_sql}"
        f" AND {unk_qty_sql} = 0 AND {records_complete_sql} = 1 THEN 'complete'"
        f" WHEN {known_qty_sql} > 0 OR {any_end_sql} = 1 THEN 'partial'"
        f" WHEN {rep_cnt_sql} > 0 THEN 'started' ELSE 'unreported' END)"
    )


def batch_execution_summary_sql(batch_where: str) -> str:
    """每个批次的工序数 ``op_cnt``、台账完工工序数 ``done_cnt``、是否有工序已开工 ``started_flag`` 与最晚实际完工
    ``last_actual_end``（报工原文）。批次三态（列表筛选、排序与批次清单导出）与 ``batch_progress`` 同构地由前三项得出，
    写法只在 ``workbench_batch_list_repo._DERIVED_STATUS_SQL`` 一处。

    ``batch_where`` 是限定 ``o.batch_id`` 的 SQL 条件（仓储常量拼出，参数由调用方按序给出）。GROUP BY 只产出
    至少有一道工序的批次，``op_cnt = done_cnt`` 即整批台账完工：在批次的有效工序上与
    ``plan_closeout.batch_execution_complete`` 同口径（有效工序台账完工时数量恰为目标，不会是无效数据）。
    """
    exec_state = sql_execution_state_expr(
        target_sql=sql_target_quantity_expr(piece_id_sql="o.piece_id", batch_quantity_sql="b.quantity"),
        rep_cnt_sql="COALESCE(oes.active_report_count,0)",
        known_qty_sql="COALESCE(oes.known_completed_quantity,0)",
        unk_qty_sql="COALESCE(oes.unknown_quantity_count,0)",
        records_complete_sql=(
            "(CASE WHEN o.source='external' THEN COALESCE(oes.external_complete_flag,0)"
            " ELSE COALESCE(oes.internal_complete_flag,0) END)"
        ),
        any_end_sql="COALESCE(oes.any_actual_end,0)",
    )
    return (
        "SELECT batch_id, COUNT(*) AS op_cnt,"
        " SUM(CASE WHEN exec_state = 'complete' THEN 1 ELSE 0 END) AS done_cnt,"
        " MAX(CASE WHEN exec_state != 'unreported' THEN 1 ELSE 0 END) AS started_flag,"
        " MAX(actual_end) AS last_actual_end"
        f" FROM (SELECT o.batch_id, {exec_state} AS exec_state, oes.max_actual_end AS actual_end"
        ' FROM "BatchOperations" o JOIN "Batches" b ON b.batch_id = o.batch_id'
        ' CROSS JOIN "WorkbenchPlanSourceRefs" psr'
        " ON psr.active=1 AND psr.source_key=CAST(o.id AS TEXT)"
        ' LEFT JOIN "OperationExecutionStates" oes ON oes.operation_ref = psr.ref'
        f" WHERE {batch_where}) GROUP BY batch_id"
    )
