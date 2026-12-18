from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Dict, Optional, Tuple

from core.shared.stored_dates import stored_day

from .enums import BatchPriority, DueState, ReadyStatus

RUSH_BATCH_PRIORITIES = frozenset((BatchPriority.URGENT.value, BatchPriority.CRITICAL.value))
DueDateRecord = Tuple[Optional[str], Optional[datetime], str, Optional[str]]


@dataclass
class Batch:
    batch_id: str
    part_no: str
    part_name: Optional[str] = None
    quantity: int = 0
    due_date: Optional[str] = None  # YYYY-MM-DD（SQLite DATE）
    priority: str = BatchPriority.NORMAL.value  # normal/urgent/critical
    ready_status: str = ReadyStatus.YES.value  # yes/no/partial
    ready_date: Optional[str] = None  # YYYY-MM-DD（SQLite DATE）；仅启用齐套检查时表示最早可开工日
    remark: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    plan_code: Optional[str] = None  # 计划号（可空）
    pinned: int = 0  # 1 表示批次被钉住

    def to_dict(self) -> Dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "part_no": self.part_no,
            "part_name": self.part_name,
            "quantity": self.quantity,
            "due_date": self.due_date,
            "priority": self.priority,
            "ready_status": self.ready_status,
            "ready_date": self.ready_date,
            "remark": self.remark,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "plan_code": self.plan_code,
            "pinned": self.pinned,
        }


def parse_stored_due_date(raw: Any) -> DueDateRecord:
    """A stored due date's raw text, under the same strict rule as scheduling admission (``stored_day``)."""
    day = stored_day(raw)
    if day is None:
        missing = raw is None or raw == ""
        return None, None, DueState.INVALID.value, "due_date_missing" if missing else "due_date_invalid"
    if day == date.max:
        return raw, None, DueState.UNSPECIFIED.value, None
    return raw, datetime(day.year, day.month, day.day, 0, 0, 0) + timedelta(days=1), DueState.SPECIFIED.value, None
