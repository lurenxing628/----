from __future__ import annotations

from typing import Any, Dict, Mapping

from .base_repo import BaseRepository


class OperatorRepository(BaseRepository):
    """人员仓库（Operators）。"""

    def create(self, operator_id: str, fields: Mapping[str, Any]) -> None:
        """新增人员：写 ``fields`` 给出的列，没给的列取表结构声明的默认值。"""
        columns = ["operator_id", *fields]
        sql = f"INSERT INTO Operators ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})"
        self.execute(sql, (operator_id, *fields.values()))

    def update(self, operator_id: str, updates: Dict[str, Any]) -> None:
        """
        更新人员信息。

        说明：
        - 只更新 updates 中出现的字段
        - 允许把 remark 显式清空为 NULL（updates['remark']=None）
        """
        set_parts = [f"{k} = ?" for k in updates] + ["updated_at = CURRENT_TIMESTAMP"]
        params = [*updates.values(), operator_id]
        sql = f"UPDATE Operators SET {', '.join(set_parts)} WHERE operator_id = ?"
        self.execute(sql, tuple(params))

    def delete(self, operator_id: str) -> None:
        self.execute("DELETE FROM Operators WHERE operator_id = ?", (operator_id,))

