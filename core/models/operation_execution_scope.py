from __future__ import annotations

from datetime import datetime
from typing import Any

EXECUTION_STATUS_NOT_STARTED = "not_started"
EXECUTION_STATUS_COMPLETED = "completed"

_EVENT_TIME_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d")


def _event_time_text(value: Any) -> str:
    return str(value or "").strip().replace("/", "-").replace("T", " ").replace("：", ":")


def parse_operation_event_time(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value.replace(microsecond=0)
    text = _event_time_text(value)
    if not text:
        raise ValueError("event_time is required")
    for fmt in _EVENT_TIME_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise ValueError(f"event_time must be a valid datetime: {value!r}")


__all__ = [
    "EXECUTION_STATUS_COMPLETED",
    "EXECUTION_STATUS_NOT_STARTED",
    "parse_operation_event_time",
]
