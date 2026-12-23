"""批次表单的选择目录：建批目录（零件、设备、人员、供应商及其有效身份）与逐道改工序时的资源能力目录。"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .base_repo import BaseRepository
from .sqlite_rows import raw_table_select_sql

_CHOICE_JOIN_TABLES = (
    ("Parts", "part", "part_no"),
    ("Machines", "machine", "machine_id"),
    ("Operators", "operator", "operator_id"),
    ("Suppliers", "supplier", "supplier_id"),
)
#: 一道工序的候选资源在建批目录之外，还要按这些能力与资格表逐项判断是否适用（不读无消费者的 OpTypes）。
OPERATION_CAPABILITY_TABLES = (
    "MachineOpTypes",
    "OperatorSkill",
    "WorkbenchSupplierOpTypes",
    "WorkbenchOperatorProfiles",
)


class WorkbenchBatchChoiceRepository(BaseRepository):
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
        tables.update(
            {
                table: self.fetchall(raw_table_select_sql(table) + " ORDER BY rowid")
                for table in OPERATION_CAPABILITY_TABLES
            }
        )
        return tables

    def operation_choice_row(self, batch_ref: str, operation_ref: str) -> Optional[Dict[str, Any]]:
        """The source and work type of the operation ``operation_ref`` names, only while it belongs to the active
        batch ``batch_ref`` names; one point lookup over the two permanent refs."""
        return self.fetchone(
            "SELECT bo.source, bo.op_type_id "
            'FROM "WorkbenchPlanSourceRefs" o '
            'CROSS JOIN "BatchOperations" bo ON bo.id = CAST(o.source_key AS INTEGER) '
            'CROSS JOIN "WorkbenchEntityRefs" b '
            "ON b.kind = 'batch' AND b.active = 1 AND b.entity_key = bo.batch_id "
            "WHERE o.ref = ? AND o.active = 1 AND b.ref = ?",
            (operation_ref, batch_ref),
        )
