"""Shared fixed dependency catalog for single and bulk resource deletion."""

from typing import NamedTuple


class Dependency(NamedTuple):
    """删除前要数的一类引用：``name`` 是公开计数名（详情里 ``relationships.counts`` 的键），``table.column`` 指向这条资源。"""

    name: str
    table: str
    column: str


DEPENDENCIES = {
    "op_type": (Dependency("machine_capabilities", "MachineOpTypes", "op_type_id"),
                Dependency("skills", "OperatorSkill", "op_type_id"),
                Dependency("supplier_capabilities", "WorkbenchSupplierOpTypes", "op_type_id"),
                Dependency("part_operations", "PartOperations", "op_type_id"),
                Dependency("batch_operations", "BatchOperations", "op_type_id")),
    "machine": (Dependency("batch_operations", "BatchOperations", "machine_id"),
                Dependency("schedule", "Schedule", "machine_id"),
                Dependency("OperatorMachine.machine_id", "OperatorMachine", "machine_id"),
                Dependency("MachineDowntimes.machine_id", "MachineDowntimes", "machine_id"),
                Dependency("WorkbenchProductionReportRevisions.actual_machine_ref",
                           "WorkbenchProductionReportRevisions", "actual_machine_ref")),
    "operator": (Dependency("batch_operations", "BatchOperations", "operator_id"),
                 Dependency("schedule", "Schedule", "operator_id"),
                 Dependency("OperatorMachine.operator_id", "OperatorMachine", "operator_id"),
                 Dependency("OperatorCalendar.operator_id", "OperatorCalendar", "operator_id"),
                 Dependency("WorkbenchProductionReportRevisions.actual_operator_ref",
                            "WorkbenchProductionReportRevisions", "actual_operator_ref")),
    "supplier": (Dependency("part_operations", "PartOperations", "supplier_id"),
                 Dependency("batch_operations", "BatchOperations", "supplier_id"),
                 Dependency("external_groups", "ExternalGroups", "supplier_id")),
}


def report_reference_counts(conn, kind, key, codes_json):
    rows = conn.execute(
        f"""SELECT e.entity_key AS code, COUNT(*) AS amount
            FROM WorkbenchEntityRefs e
            JOIN WorkbenchProductionReports p
              ON p.voided = 0 AND p.{key} IS NOT NULL AND p.{key} = e.ref
            WHERE e.active = 1 AND e.kind = ?
              AND e.entity_key IN (SELECT value FROM json_each(?))
            GROUP BY e.entity_key""",
        (kind, codes_json),
    ).fetchall()
    return {row["code"]: row["amount"] for row in rows}
