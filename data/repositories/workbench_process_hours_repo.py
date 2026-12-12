"""模板工序工时写入口：按 id 改工时列，确认章由同事务内的唯一结算器统一判定。

列名由调用方服务受控传入；调用方在同一写事务里刚读出这一行，判变更与结算确认章都归调用方服务。
"""

from __future__ import annotations

from typing import Any, Dict

from .base_repo import BaseRepository


class WorkbenchProcessHoursRepository(BaseRepository):
    def update_operation_hours(self, op_id: int, values: Dict[str, Any]) -> None:
        """按 id 改工序工时列。"""
        assignments = ",".join(column + "=?" for column in values)
        self.execute("UPDATE PartOperations SET " + assignments + " WHERE id=?", list(values.values()) + [op_id])
