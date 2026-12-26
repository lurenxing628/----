"""Raw supplier state and explicit relationships; queries never repair metadata."""

from __future__ import annotations

from typing import Set

from .base_repo import BaseRepository


class WorkbenchSupplierStateRepository(BaseRepository):
    def active_available_supplier_ids(self) -> Set[str]:
        """全厂当前启用的供应商编号集合。"""
        rows = self.fetchall("SELECT supplier_id FROM Suppliers WHERE status = 'active'")
        return {row["supplier_id"] for row in rows}

    def replace_op_types(self, code, existing, desired):
        removed = [(code, op_type_id) for op_type_id in sorted(set(existing) - set(desired))]
        if removed:
            self.executemany("DELETE FROM WorkbenchSupplierOpTypes WHERE supplier_id = ? AND op_type_id = ?", removed)
        added = [(code, op_type_id) for op_type_id in sorted(set(desired) - set(existing))]
        if added:
            self.executemany("INSERT INTO WorkbenchSupplierOpTypes(supplier_id, op_type_id) VALUES (?, ?)", added)
