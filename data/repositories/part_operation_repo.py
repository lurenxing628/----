from __future__ import annotations

import json
from typing import Any, Collection, Dict, List, Mapping, Optional, cast

from .base_repo import BaseRepository


class PartOperationRepository(BaseRepository):
    """零件工序模板仓库（PartOperations）及关联工艺确认读写。"""

    def mark_deleted_by_id(self, op_id: int) -> None:
        self.execute(
            "UPDATE PartOperations SET status='deleted' WHERE id=?",
            (op_id,),
        )

    def restore_with_op_type_name(self, op_id: int, op_type_name: str) -> None:
        self.execute(
            "UPDATE PartOperations SET op_type_name=?, status='active' WHERE id=?",
            (op_type_name, op_id),
        )

    def insert_route_operation(
        self,
        *,
        part_no: str,
        seq: int,
        op_type_name: str,
        source: Any,
        op_type_id: Any,
        supplier_id: Any,
        ext_days: Any,
    ) -> int:
        """路线确认新增的工序行：工时留空、状态 active；返回新行的 id。"""
        cursor = self.execute(
            """INSERT INTO PartOperations(part_no,seq,op_type_name,source,op_type_id,
            supplier_id,ext_days,setup_hours,unit_hours,status)
            VALUES (?,?,?,?,?,?,?,NULL,NULL,'active')""",
            (part_no, seq, op_type_name, source, op_type_id, supplier_id, ext_days),
        )
        return cast(int, cursor.lastrowid)

    def update_fields_by_id(self, op_id: int, fields: Dict[str, Any]) -> None:
        """按 id 更新指定列。"""
        set_parts = [f"{k} = ?" for k in fields]
        self.execute(
            f"UPDATE PartOperations SET {', '.join(set_parts)} WHERE id = ?",
            (*fields.values(), op_id),
        )

    def write_confirmations(self, stamps_by_id: Mapping[int, Mapping[str, Optional[str]]]) -> None:
        """工艺结算器写工序确认章的原语：按工序 id 给出两枚章（键是列名）写后的值，一条语句写定每道工序的两枚章，
        表上“工时章依赖归属章”的 CHECK 只看写后的整行。"""
        if not stamps_by_id:
            return
        self.executemany(
            "UPDATE PartOperations SET source_confirmed_at=?, hours_confirmed_at=? WHERE id=?",
            (
                (stamps["source_confirmed_at"], stamps["hours_confirmed_at"], op_id)
                for op_id, stamps in stamps_by_id.items()
            ),
        )

    def part_nos_using_suppliers(self, supplier_ids: Collection[str]) -> List[str]:
        """活跃工序自己的供应商是这些供应商之一的零件号（不重复）。

        合并外协段的段头供应商不必另查：段头改供应商时 ``update_merged_group_header`` 同步全部活跃成员，挂接新成员时
        ``attach_merged_group_members`` 把成员改成段头供应商，归属页提交与段头不一致的供应商时 ``source_group_changes``
        直接拒绝，所以合并段活跃成员的供应商恒与段头一致。"""
        rows = self.fetchall(
            "SELECT DISTINCT part_no FROM PartOperations "
            "WHERE status='active' AND supplier_id IN (SELECT value FROM json_each(?))",
            (json.dumps(list(supplier_ids)),),
        )
        return [row["part_no"] for row in rows]

    def part_nos_using_op_types(self, op_type_ids: Collection[str]) -> List[str]:
        """活跃工序用到这些工种的零件号（不重复）。"""
        rows = self.fetchall(
            "SELECT DISTINCT part_no FROM PartOperations "
            "WHERE status='active' AND op_type_id IN (SELECT value FROM json_each(?))",
            (json.dumps(list(op_type_ids)),),
        )
        return [row["part_no"] for row in rows]
