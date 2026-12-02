from __future__ import annotations

from typing import Any, Dict, Mapping

from .base_repo import BaseRepository


class MachineRepository(BaseRepository):
    """设备仓库（Machines）；设备能做的工种由 MachineOpTypes 单独存。"""

    def create(self, machine_id: str, fields: Mapping[str, Any]) -> None:
        """新增设备：写 ``fields`` 给出的列，没给的列取表结构声明的默认值。"""
        columns = ["machine_id", *fields]
        sql = f"INSERT INTO Machines ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})"
        self.execute(sql, (machine_id, *fields.values()))

    def update(self, machine_id: str, updates: Dict[str, Any]) -> None:
        """
        更新设备信息。

        说明：
        - 只更新 updates 中出现的字段
        - 允许把 remark 显式清空为 NULL（updates['remark']=None）
        """
        set_parts = [f"{k} = ?" for k in updates] + ["updated_at = CURRENT_TIMESTAMP"]
        params = [*updates.values(), machine_id]
        sql = f"UPDATE Machines SET {', '.join(set_parts)} WHERE machine_id = ?"
        self.execute(sql, tuple(params))

    def delete(self, machine_id: str) -> None:
        self.execute("DELETE FROM Machines WHERE machine_id = ?", (machine_id,))

