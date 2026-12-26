from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, cast

from core.shared.local_datetime import datetime_to_us, format_local_datetime, us_to_datetime
from core.shared.refs import new_ref

from .base_repo import BaseRepository


def _display(us: int) -> str:
    """start_time/end_time 只作展示，由写入的微秒在这里一处生成。"""
    return format_local_datetime(us_to_datetime(us))


class MachineDowntimeRepository(BaseRepository):
    """设备停机时间段仓库（MachineDowntimes）。"""

    def list_active_overlaps_with_machine_names(
        self, start: datetime, end: datetime, *, limit: int
    ) -> List[Dict[str, Any]]:
        """最多多读一行：返回行数超过 ``limit`` 即表示超限，由调用方拒绝。"""
        return self.fetchall(
            """
            SELECT md.machine_id, m.name AS machine_name, md.start_us, md.end_us
            FROM MachineDowntimes md
            JOIN Machines m ON m.machine_id = md.machine_id
            WHERE md.status = 'active' AND md.start_us < ? AND md.end_us > ?
            LIMIT ?
            """,
            (datetime_to_us(end), datetime_to_us(start), limit + 1),
        )

    def create(self, payload: Dict[str, Any]) -> str:
        return cast(
            str,
            self.fetchvalue(
                """
                INSERT INTO MachineDowntimes
                (downtime_ref, machine_id, start_time, end_time, start_us, end_us, reason_code, reason_detail, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                RETURNING downtime_ref
                """,
                (
                    new_ref(),
                    payload["machine_id"],
                    _display(payload["start_us"]),
                    _display(payload["end_us"]),
                    payload["start_us"],
                    payload["end_us"],
                    payload["reason_code"],
                    payload["reason_detail"],
                    payload["status"],
                ),
            ),
        )

    def update(self, downtime_id: int, updates: Dict[str, Any]) -> None:
        self.execute(
            """
            UPDATE MachineDowntimes
            SET start_time = ?, end_time = ?, start_us = ?, end_us = ?, reason_code = ?, reason_detail = ?,
                revision = revision + 1, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                _display(updates["start_us"]),
                _display(updates["end_us"]),
                updates["start_us"],
                updates["end_us"],
                updates["reason_code"],
                updates["reason_detail"],
                downtime_id,
            ),
        )

    def cancel(self, downtime_id: int) -> None:
        self.execute(
            "UPDATE MachineDowntimes SET status='cancelled', revision=revision+1, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (downtime_id,),
        )
