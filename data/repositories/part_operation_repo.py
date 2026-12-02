from __future__ import annotations

from typing import Any, Dict, Optional, Tuple, cast

from .base_repo import BaseRepository

_SUPPLIER_BASE_WHERE = """status='active' AND source='external' AND (
    supplier_id=?
    OR EXISTS (
        SELECT 1 FROM ExternalGroups g
        WHERE g.group_id=PartOperations.ext_group_id
          AND g.merge_mode='merged'
          AND g.supplier_id=?
    )
)"""


class PartOperationRepository(BaseRepository):
    """零件工序模板仓库（PartOperations）及关联工艺确认读写。"""

    def mark_deleted_by_id(self, op_id: int) -> None:
        self.execute(
            "UPDATE PartOperations SET status='deleted', source_confirmed_at=NULL, hours_confirmed_at=NULL WHERE id=?",
            (op_id,),
        )

    def restore_with_op_type_name(self, op_id: int, op_type_name: str) -> None:
        self.execute(
            "UPDATE PartOperations SET op_type_name=?, status='active', source_confirmed_at=NULL, hours_confirmed_at=NULL WHERE id=?",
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

    def set_stage_confirmed_at(self, part_no: str, stage: str, stamp: str) -> None:
        if stage == "source":
            self.execute(
                "UPDATE PartOperations SET source_confirmed_at=? "
                "WHERE part_no=? AND status='active' AND source_confirmed_at IS NULL",
                (stamp, part_no),
            )
        elif stage == "hours":
            self.execute(
                "UPDATE PartOperations SET hours_confirmed_at=? "
                "WHERE part_no=? AND status='active' AND hours_confirmed_at IS NULL",
                (stamp, part_no),
            )
        else:
            raise ValueError(f"Unsupported operation stage: {stage}")

    def reset_confirmations_by_ids(self, ids_json: str) -> None:
        """清空这些工序的归属与工时确认。"""
        self.execute(
            """UPDATE PartOperations
               SET source_confirmed_at=NULL, hours_confirmed_at=NULL
               WHERE id IN (SELECT value FROM json_each(?))
                 AND (source_confirmed_at IS NOT NULL OR hours_confirmed_at IS NOT NULL)""",
            (ids_json,),
        )

    def reset_group_hours_confirmations(
        self, groups_json: str, *, part_nos_json: Optional[str]
    ) -> None:
        if part_nos_json is not None:
            self.execute(
                """UPDATE Parts
                   SET hours_confirmed_at=NULL
                   WHERE hours_confirmed_at IS NOT NULL
                     AND part_no IN (SELECT value FROM json_each(?))""",
                (part_nos_json,),
            )
        self.execute(
            """UPDATE PartOperations
               SET hours_confirmed_at=NULL
               WHERE status='active'
                 AND ext_group_id IN (SELECT value FROM json_each(?))
                 AND hours_confirmed_at IS NOT NULL""",
            (groups_json,),
        )

    def invalidate_op_type_confirmations(self, op_type_id: str) -> None:
        self.execute(
            "UPDATE Parts SET source_confirmed_at=NULL, hours_confirmed_at=NULL "
            "WHERE part_no IN (SELECT part_no FROM PartOperations WHERE op_type_id=? AND status='active') "
            "AND (source_confirmed_at IS NOT NULL OR hours_confirmed_at IS NOT NULL)",
            (op_type_id,),
        )
        self.execute(
            "UPDATE PartOperations SET source_confirmed_at=NULL, hours_confirmed_at=NULL "
            "WHERE op_type_id=? AND status='active' "
            "AND (source_confirmed_at IS NOT NULL OR hours_confirmed_at IS NOT NULL)",
            (op_type_id,),
        )

    def invalidate_supplier_confirmations(
        self, supplier_id: str, *, became_unavailable: bool, removed_op_types_json: Optional[str]
    ) -> None:
        if became_unavailable:
            where = _SUPPLIER_BASE_WHERE
            params: Tuple[Any, ...] = (supplier_id, supplier_id)
        elif removed_op_types_json is not None:
            where = _SUPPLIER_BASE_WHERE + " AND op_type_id IN (SELECT value FROM json_each(?))"
            params = (supplier_id, supplier_id, removed_op_types_json)
        else:
            return
        self.execute(
            "UPDATE Parts SET source_confirmed_at=NULL, hours_confirmed_at=NULL "
            "WHERE part_no IN (SELECT part_no FROM PartOperations WHERE " + where + ") "
            "AND (source_confirmed_at IS NOT NULL OR hours_confirmed_at IS NOT NULL)",
            params,
        )
        self.execute(
            "UPDATE PartOperations SET source_confirmed_at=NULL, hours_confirmed_at=NULL "
            "WHERE " + where + " AND (source_confirmed_at IS NOT NULL OR hours_confirmed_at IS NOT NULL)",
            params,
        )
