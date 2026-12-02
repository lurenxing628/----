from __future__ import annotations

from dataclasses import dataclass
from typing import TypedDict


class ScheduleTimeSpanRow(TypedDict):
    start_time: str
    end_time: str
    end_includes_point: bool


@dataclass(frozen=True)
class SchedulePlanResolution:
    version: int
    is_current_official: bool
    time_span: ScheduleTimeSpanRow


__all__ = ["SchedulePlanResolution", "ScheduleTimeSpanRow"]
