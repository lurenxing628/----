"""Performance indexes owned by the single-pass workflow migration."""

from core.models.enums import RetentionReason, ScheduleBasisKind

_PLANNED = ScheduleBasisKind.PLANNED.value


def planned_basis_row_predicate(column_prefix: str) -> str:
    """排程行自身就是计划基准行的条件：计划行且不是在制续占。``column_prefix`` 是行别名加点，不起别名时为空。

    ``idx_schedule_planned_op_ver`` 的部分索引谓词和读取侧的条件（``schedule_lineage_sql``）都由它拼出，二者逐字一致，
    按工序点查计划基准行才命中这条部分索引。"""
    return (
        f"{column_prefix}basis_kind = '{_PLANNED}' "
        f"AND {column_prefix}retention_reason != '{RetentionReason.WIP_CONTINUATION.value}'"
    )


def planned_machine_span_predicate(column_prefix: str) -> str:
    """占设备时长的计划段：计划行且不是零时长点事件。``idx_schedule_planned_machine_spans`` 的部分索引谓词与设备跨度
    读取（``SchedulePlanQueryRepository.list_planned_machine_spans_between``）都由它拼出，读取才命中这条部分索引。"""
    return f"{column_prefix}basis_kind = '{_PLANNED}' AND {column_prefix}is_point_event = 0"


ADDED = {
    "idx_batch_materials_batch": "CREATE INDEX idx_batch_materials_batch ON BatchMaterials(batch_id)",
    "idx_batch_operations_supplier": "CREATE INDEX idx_batch_operations_supplier ON BatchOperations(supplier_id)",
    "idx_batch_operations_op_type": "CREATE INDEX idx_batch_operations_op_type ON BatchOperations(op_type_id)",
    "idx_batch_operations_machine": "CREATE INDEX idx_batch_operations_machine ON BatchOperations(machine_id)",
    "idx_batch_operations_operator": "CREATE INDEX idx_batch_operations_operator ON BatchOperations(operator_id)",
    "idx_part_operations_supplier": "CREATE INDEX idx_part_operations_supplier ON PartOperations(supplier_id)",
    "idx_part_operations_op_type": "CREATE INDEX idx_part_operations_op_type ON PartOperations(op_type_id)",
    "idx_schedule_planned_op_ver": "CREATE INDEX idx_schedule_planned_op_ver "
        "ON Schedule(operation_ref, version) WHERE " + planned_basis_row_predicate(""),
    "idx_schedule_planned_machine_spans": "CREATE INDEX idx_schedule_planned_machine_spans "
        "ON Schedule(version, machine_id, end_us, start_us) WHERE " + planned_machine_span_predicate(""),
    "idx_wb_exec_reports_active_end": "CREATE INDEX idx_wb_exec_reports_active_end "
        "ON WorkbenchProductionReports(actual_end, operation_ref) WHERE voided = 0",
}


def objects():
    return ADDED
