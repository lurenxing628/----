"""模板工序工时写入口：按 id 改工时列并清空该工序的工时确认位。

列名由调用方服务受控传入；调用方在同一写事务里刚读出这一行，判变更与回退零件确认都归调用方服务。
"""

from __future__ import annotations

from typing import Any, Dict

from .base_repo import BaseRepository


class WorkbenchProcessHoursRepository(BaseRepository):
    def update_operation_hours(self, op_id: int, values: Dict[str, Any]) -> None:
        """按 id 改工序工时列并清空工时确认位。"""
        assignments = ",".join(column + "=?" for column in values) + ",hours_confirmed_at=NULL"
        self.execute("UPDATE PartOperations SET " + assignments + " WHERE id=?", list(values.values()) + [op_id])
