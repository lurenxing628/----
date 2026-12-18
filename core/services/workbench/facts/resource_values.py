"""One kernel occupancy cell's public values over the calendar days it covers, and a span's statistics over its days.

A cell's 17 integer measures (``OccCellRow`` / ``OccDayCellRow``) become hour facts published as exact microseconds
beside hours (``put_hours``), exact ratios on positive capacity and the tri-state signals. Complete facts need every
calendar day of the cell known; known subtotals need known coverage: a known day, or the proven coverage the cell
reaches (``has_known_coverage``, such as a night shift's tail on an unknown day). ``window_statistics`` folds a span's
calendar days into its peak, pressure and day-filter facts, independently of any page.
"""

from datetime import datetime
from fractions import Fraction
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

from .resource_calendar import CalendarDay
from .resource_pressure import pressure_signal, pressure_threshold
from .resource_summary import put_hours


def unique_issues(values):
    """Issues once each, by code, field and message."""
    result, seen = [], set()
    for item in values:
        value = {key: item[key] for key in ("code", "message", "field") if key in item}
        key = (value["code"], value.get("field"), value.get("message"))
        if key not in seen:
            result.append(value)
            seen.add(key)
    return result


def ratio_float(value: Optional[Fraction]) -> Optional[float]:
    return None if value is None else float(value)


def cell_measures(cell) -> Dict[str, int]:
    """A kernel cell's measures in microseconds, keyed by the hour field each publishes."""
    return {
        "available_hours": cell.cap_us,
        "occupied_hours": cell.occupied_us,
        "summed_load_hours": cell.load_us,
        "outside_calendar_hours": cell.known_span_us - cell.occupied_us,
        "overlap_hours": cell.conflict_load_us - cell.conflict_avail_occupied_us,
        "span_occupied_hours": cell.span_occupied_us,
        "span_summed_hours": cell.span_summed_us,
        "span_overlap_hours": cell.conflict_summed_us - cell.conflict_occupied_us,
        "overlap_span_hours": cell.conflict_overlap_span_us,
    }


class DaySpan(NamedTuple):
    """The calendar days a cell covers: how many, how many of them are known whole days, and their issues."""

    count: int
    known: int
    issues: List[Dict[str, Any]]


class CellValues(NamedTuple):
    measures: Dict[str, int]
    calendar_complete: bool
    known_coverage: bool
    ratio: Optional[Fraction]
    demand: Optional[Fraction]
    known_ratio: Optional[Fraction]
    known_demand: Optional[Fraction]
    signal_unknown: bool
    off_shift_actual_work: Optional[bool]
    zero_capacity_reservation: Optional[bool]
    conflict: Optional[bool]
    demand_overload: Optional[bool]
    actual_work_state: str

    @property
    def capacity_us(self) -> Optional[int]:
        return self.measures["available_hours"] if self.calendar_complete else None

    @property
    def known_capacity_us(self) -> Optional[int]:
        return self.measures["available_hours"] if self.known_coverage else None


def cell_values(cell, days: DaySpan, work_available: bool, *, potential_work: bool) -> CellValues:
    """One cell's facts over the calendar days ``days``: exact ratios on positive capacity, the tri-state signals
    (unknown when work could be measured but the calendar or the arrangements are incomplete) and the actual-work
    evidence.

    Non-working-time actual work (A) reads only saved actual fragments: a positive part inside the proven coverage but
    off its work windows is True, one outside it is None. A whole-reservation zero-capacity planned reservation (B) is
    judged on the full span first, then clipped to the cell."""
    complete = days.known == days.count
    known_coverage = bool(days.known) or cell.has_known_coverage
    measures = cell_measures(cell)
    cap_us = cell.cap_us
    known_ratio, known_demand = ((Fraction(cell.occupied_us, cap_us), Fraction(cell.load_us, cap_us))
                                 if known_coverage and work_available and cap_us > 0 else (None, None))
    ratio, demand = (known_ratio, known_demand) if complete else (None, None)
    signal_unknown = potential_work and (not complete or not work_available)
    off_shift = (None if not work_available else True if cell.actual_outside_us > 0
                 else None if cell.actual_unknown_us > 0 else False)
    zero_capacity = (None if not work_available else True if cell.zero_cap_true_us > 0
                     else None if cell.zero_cap_unknown_us > 0 else False)
    return CellValues(
        measures, complete, known_coverage, ratio, demand, known_ratio, known_demand, signal_unknown,
        off_shift, zero_capacity,
        True if work_available and measures["overlap_hours"] > 0 else None if signal_unknown else False,
        True if demand is not None and demand > 1 else None if signal_unknown else False,
        "recorded" if work_available and cell.actual_us > 0 else "not_recorded",
    )


#: One calendar day of a span, its values, and how many days it stands for (an unread calendar's one span cell stands
#: for every day of the span, all unknown alike).
DayValues = Tuple[CalendarDay, CellValues, int]


def window_statistics(daily: Sequence[DayValues], work_available: bool, threshold):
    """Peak and pressure over every calendar day of a span (``daily``), and the day-filter facts over the same days."""
    complete = all(value.calendar_complete for _day, value, _count in daily) and work_available
    peak: Optional[Fraction] = None
    high_pressure, zero_days, limit = False, 0, pressure_threshold(threshold)
    high_periods: List[Dict[str, Any]] = []
    overload_count, conflict_count = 0, 0
    high_unknown = overload_unknown = conflict_unknown = False
    day_count, unknown_periods, unavailable_periods = 0, 0, 0
    for day, value, count in daily:
        day_complete = value.calendar_complete and work_available
        day_count += count
        unknown_periods += count * int(not day_complete)
        unavailable_periods += count * int(not day_complete and not value.known_coverage and not work_available)
        pressure = pressure_signal(value.ratio, value.signal_unknown, limit)
        if pressure is True:
            period: Dict[str, Any] = {"date": day.date, "start": day.low.isoformat(), "end": day.high.isoformat()}
            put_hours(period, "available_hours", value.capacity_us)
            put_hours(period, "occupied_hours", value.measures["occupied_hours"] if day_complete else None)
            put_hours(period, "summed_load_hours", value.measures["summed_load_hours"] if day_complete else None)
            period.update(utilization_ratio=ratio_float(value.ratio), demand_ratio=ratio_float(value.demand))
            high_periods.append(period)
        overload_count += count * int(value.demand_overload is True)
        conflict_count += count * int(value.conflict is True)
        high_unknown |= pressure is None
        overload_unknown |= value.demand_overload is None
        conflict_unknown |= value.conflict is None
        if value.known_ratio is not None:
            peak = value.known_ratio if peak is None else max(peak, value.known_ratio)
        if pressure is True or pressure is None and high_pressure is False:
            high_pressure = pressure
        zero_days += count * int(day.available and value.capacity_us == 0)
    peak_value = ratio_float(peak)
    result = {"known_peak_utilization": peak_value, "peak_utilization": peak_value if complete else None,
              "daily_peak_utilization": peak_value if complete else None,
              "high_pressure": high_pressure,
              "zero_capacity_days": zero_days,
              "demand_overload": True if overload_count else None if overload_unknown else False,
              "high_pressure_period_count": None if high_unknown else len(high_periods),
              "known_high_pressure_period_count": len(high_periods), "high_pressure_periods": high_periods,
              "demand_overload_period_count": None if overload_unknown else overload_count,
              "conflict_period_count": None if conflict_unknown else conflict_count, "pressure_threshold": threshold}
    summary = {"state": "complete" if not unknown_periods else
               "unavailable" if unavailable_periods == day_count else "partial",
               **{field: result[field] for field in (
                   "high_pressure", "demand_overload", "high_pressure_period_count",
                   "demand_overload_period_count", "conflict_period_count", "high_pressure_periods")},
               "conflict": True if conflict_count else None if conflict_unknown else False,
               "period_peak_utilization": result["daily_peak_utilization"], "unknown_period_count": unknown_periods}
    return result, summary


#: One period ``(start, end, group, placeholder)``: its group is the policy date it pages under.
PeriodBound = Tuple[datetime, datetime, str, Optional[str]]


def period_identity(first, last, group, placeholder, grain):
    """One period's public identity: its bucket key, the group it pages under (a shift's policy date) and bounds."""
    key = grain + ":" + first.isoformat() + "/" + last.isoformat()
    return {"key": key, "bucket_key": key, "group_key": group if grain == "shift" else key,
            "date": group, "grain": grain, "start": first.isoformat(), "end": last.isoformat(), "placeholder": placeholder}
