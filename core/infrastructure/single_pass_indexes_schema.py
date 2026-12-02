"""Performance indexes owned by the single-pass workflow migration."""

ADDED = {
    "idx_batch_materials_batch": "CREATE INDEX idx_batch_materials_batch ON BatchMaterials(batch_id)",
    "idx_batch_operations_supplier": "CREATE INDEX idx_batch_operations_supplier ON BatchOperations(supplier_id)",
    "idx_batch_operations_op_type": "CREATE INDEX idx_batch_operations_op_type ON BatchOperations(op_type_id)",
    "idx_batch_operations_machine": "CREATE INDEX idx_batch_operations_machine ON BatchOperations(machine_id)",
    "idx_batch_operations_operator": "CREATE INDEX idx_batch_operations_operator ON BatchOperations(operator_id)",
    "idx_part_operations_supplier": "CREATE INDEX idx_part_operations_supplier ON PartOperations(supplier_id)",
    "idx_part_operations_op_type": "CREATE INDEX idx_part_operations_op_type ON PartOperations(op_type_id)",
    "idx_schedule_planned_op_ver": "CREATE INDEX idx_schedule_planned_op_ver "
        "ON Schedule(operation_ref, version) WHERE basis_kind = 'planned'",
    "idx_schedule_planned_machine_spans": "CREATE INDEX idx_schedule_planned_machine_spans "
        "ON Schedule(version, machine_id, end_us, start_us) WHERE basis_kind = 'planned' AND is_point_event = 0",
    "idx_wb_exec_reports_active_end": "CREATE INDEX idx_wb_exec_reports_active_end "
        "ON WorkbenchProductionReports(actual_end, operation_ref) WHERE voided = 0",
}


def objects():
    return ADDED
