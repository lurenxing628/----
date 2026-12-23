from __future__ import annotations

from typing import Iterable

from core.models.calendar import OperatorCalendar

from .base_repo import BaseRepository


class OperatorCalendarRepository(BaseRepository):
    """人员专属工作日历仓库（OperatorCalendar）。"""

    def upsert_many(self, calendars: Iterable[OperatorCalendar]) -> None:
        self.executemany(
            """
            INSERT INTO OperatorCalendar (operator_id, date, day_type, efficiency_bp, allow_normal, allow_urgent, remark, periods_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(operator_id, date) DO UPDATE SET
              day_type=excluded.day_type,
              efficiency_bp=excluded.efficiency_bp,
              allow_normal=excluded.allow_normal,
              allow_urgent=excluded.allow_urgent,
              remark=excluded.remark,
              periods_json=excluded.periods_json
            """,
            (
                (
                    c.operator_id,
                    c.date,
                    c.day_type,
                    c.efficiency_bp,
                    c.allow_normal,
                    c.allow_urgent,
                    c.remark,
                    c.periods_json,
                )
                for c in calendars
            ),
        )

    def delete_many(self, keys) -> None:
        self.executemany("DELETE FROM OperatorCalendar WHERE operator_id = ? AND date = ?", keys)
