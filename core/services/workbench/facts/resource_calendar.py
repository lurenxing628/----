"""One resource's saved calendar geometry over a window's natural days, normalized once and shared by task indexes.

Unknown calendar days stay unknown and never become zero capacity.
"""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import datetime, time, timedelta
from typing import Any, Dict, List, NamedTuple, Tuple

from core.services.capacity.plan_calendar_intervals import intersection, union


def natural_days(low, high):
    if low == high:
        yield low, high
    while low < high:
        end = min(high, datetime.combine(low.date() + timedelta(days=1), time.min))
        yield low, end
        low = end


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
    windows: List[Tuple[datetime, datetime]]
    shifts: List[Tuple[datetime, datetime, str]]
    issues: List[Dict[str, Any]]


class ResourceCalendar:
    """One resource's calendar geometry, shared by all compared task indexes.

    ``day_rows`` are the index window's natural days in order, as ``ArchivedCalendar.iter_resources`` projects them:
    each ``{date, start, end, state, windows, issues}``, an unknown day with no ``windows``. Every work window
    carries the ``policy_date`` whose shift it belongs to, so a night shift keeps its own date past midnight.
    """

    def __init__(self, day_rows, *, extra_calendar=None):
        self.days = []
        for row in day_rows:
            available = row["state"] == "available"
            shifts = [(window["start"], window["end"], window["policy_date"]) for window in row["windows"]
                      if window["allow_normal"] or window["allow_urgent"]] if available else []
            self.days.append(CalendarDay(row["date"], row["start"], row["end"], available,
                                         union((start, end) for start, end, _ in shifts), shifts, row["issues"]))
        self.starts = [day.low for day in self.days]
        self.ends = [day.high for day in self.days]
        self._periods = {}
        self.known_days = [day for day in self.days if day.available]
        self.windows = union(value for day in self.known_days for value in day.windows)
        self.known_coverage = union((day.low, day.high) for day in self.known_days)
        self.extra_calendar = extra_calendar

    def days_in(self, low, high):
        """Days overlapping [low, high], clipped to it; a point keeps the days it touches."""
        if low == high:
            first, last = bisect_left(self.ends, low), bisect_right(self.starts, high)
        else:
            first, last = bisect_right(self.ends, low), bisect_left(self.starts, high)
        return [day if low <= day.low and day.high <= high else day._replace(low=max(low, day.low), high=min(high, day.high))
                for day in self.days[first:last]]

    def periods_between(self, grain, low, high):
        """Cached period buckets: shifts group by policy date; rest and unknown days stay whole."""
        key = grain, low, high
        if key in self._periods:
            return self._periods[key]
        bounds = []
        if grain == "shift":
            groups = defaultdict(list)
            for day in self.days_in(low, high):
                for start, end, policy_date in day.shifts:
                    first, last = max(low, day.low, start), min(high, day.high, end)
                    if first < last:
                        groups[policy_date].append((first, last))
                if not day.available or not intersection(day.windows, [(day.low, day.high)]):
                    bounds.append((day.low, day.high, day.date, "rest" if day.available else "unknown"))
            bounds.extend((first, last, policy_date, None)
                          for policy_date, values in groups.items() for first, last in union(values))
            bounds.sort(key=lambda row: (row[0], row[1]))
        else:
            bounds = [(first, last, first.date().isoformat(), None) for first, last in resource_period_bounds(low, high, grain)]
        self._periods[key] = bounds
        return bounds
