from __future__ import annotations

from typing import Any, Dict, Mapping

from .base_repo import BaseRepository


class OpTypeRepository(BaseRepository):
    """工种仓库（OpTypes）。"""

    def create(self, op_type_id: str, fields: Mapping[str, Any]) -> None:
        """新增工种：写 ``fields`` 给出的列，没给的列取表结构声明的默认值。"""
        columns = ["op_type_id", *fields]
        sql = f"INSERT INTO OpTypes ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})"
        self.execute(sql, (op_type_id, *fields.values()))

    def update(self, op_type_id: str, updates: Dict[str, Any]) -> None:
        set_parts = [f"{k} = ?" for k in updates]
        params = [*updates.values(), op_type_id]
        sql = f"UPDATE OpTypes SET {', '.join(set_parts)} WHERE op_type_id = ?"
        self.execute(sql, tuple(params))

    def delete(self, op_type_id: str) -> None:
        self.execute("DELETE FROM OpTypes WHERE op_type_id = ?", (op_type_id,))

