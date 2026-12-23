"""One resource's saved calendar over a window's natural days: which days are known and what each day reports.

Unknown calendar days stay unknown and never become zero capacity. The work windows themselves stay in the kernel's
calendar context, which intersects occupancy with them and cuts the shift buckets.
"""

from bisect import bisect_left, bisect_right
from datetime import datetime, time, timedelta
from typing import Any, Dict, List, NamedTuple, Tuple


def natural_days(low, high):
    if low == high:
        yield low, high
    while low < high:
        end = min(high, datetime.combine(low.date() + timedelta(days=1), time.min))
        yield low, end
        low = end


def natural_day_page(low: datetime, high: datetime, first: int, last: int) -> Tuple[datetime, datetime]:
    """The span of the natural days ``first``..``last`` (0-based, ``last`` exclusive) of ``[low, high]``, clipped to
    it; a point window's one day is the point itself."""
    midnight = datetime.combine(low.date(), time.min)
    return max(low, midnight + timedelta(days=first)), min(high, midnight + timedelta(days=last))


def resource_period_bounds(low: datetime, high: datetime, grain="day"):
    """Clip natural hours, days or Monday-based weeks to the selected window."""
    if grain == "day" or low == high:
        yield from natural_days(low, high)
        return
    while low < high:
        if grain == "hour":
            step = low.replace(minute=0, second=0, microsecond=0) - low + timedelta(hours=1)
        elif grain == "week":
            step = datetime.combine(low.date(), time.min) - low + timedelta(days=7 - low.weekday())
        else:
            raise ValueError("Expected hour, day or week resource grain")
        stop = low + min(high - low, step)
        yield low, stop
        low = stop


class CalendarDay(NamedTuple):
    date: str
    low: datetime
    high: datetime
    available: bool
    issues: List[Dict[str, Any]]


class ResourceCalendar:
    """``day_rows`` are the index window's natural days in order, as ``ArchivedProjection`` gives them: each
    ``{date, start, end, state, issues}``."""

    def __init__(self, day_rows):
        self.days = [
            CalendarDay(row["date"], row["start"], row["end"], row["state"] == "available", row["issues"])
            for row in day_rows
        ]
        self.starts = [day.low for day in self.days]
        self.ends = [day.high for day in self.days]

    def days_in(self, low, high):
        """Days overlapping [low, high], clipped to it; a point keeps the days it touches."""
        if low == high:
            first, last = bisect_left(self.ends, low), bisect_right(self.starts, high)
        else:
            first, last = bisect_right(self.ends, low), bisect_left(self.starts, high)
        return [
            day
            if low <= day.low and day.high <= high
            else day._replace(low=max(low, day.low), high=min(high, day.high))
            for day in self.days[first:last]
        ]
