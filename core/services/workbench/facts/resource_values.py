"""One kernel occupancy cell's public values over the calendar days it covers, and a span's statistics over its days.

A cell's 15 integer measures (``OccCellRow`` / ``OccDayCellRow``) become hour facts published as exact microseconds
beside hours (``put_hours``), exact ratios on positive capacity and the tri-state signals. Complete facts need every
calendar day of the cell known; known subtotals need known coverage: a known day, or the proven coverage the cell
reaches (``has_known_coverage``, such as a night shift's tail on an unknown day). ``window_statistics`` folds a span's
calendar days into its peak, pressure and day-filter facts, independently of any page.
"""

from datetime import datetime
from fractions import Fraction
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

from .resource_calendar import CalendarDay
from .resource_pressure import pressure_signal_us, pressure_threshold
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
        "overlap_hours": cell.avail_excess_us,
        "span_occupied_hours": cell.span_occupied_us,
        "span_summed_hours": cell.span_summed_us,
        "span_overlap_hours": cell.span_excess_us,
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


def cell_signals(
    cell, complete: bool, work_available: bool, *, potential_work: bool
) -> Tuple[bool, Optional[bool], Optional[bool], Optional[bool]]:
    """Tri-state signals of one cell: ``(signal_unknown, off_shift_actual_work, zero_capacity_reservation, conflict)``.

    Non-working-time actual work (A) reads only saved actual fragments: a positive part inside the proven coverage but
    off its work windows is True, one outside it is None. A whole-reservation zero-capacity planned reservation (B) is
    judged on the full span first, then clipped to the cell."""
    if not work_available:
        return True, None, None, None
    signal_unknown = potential_work and not complete
    off_shift = True if cell.actual_outside_us > 0 else None if cell.actual_unknown_us > 0 else False
    zero_capacity = True if cell.zero_cap_true_us > 0 else None if cell.zero_cap_unknown_us > 0 else False
    conflict = True if cell.avail_excess_us > 0 else None if signal_unknown else False
    return signal_unknown, off_shift, zero_capacity, conflict


def cell_values(cell, days: DaySpan, work_available: bool, *, potential_work: bool) -> CellValues:
    """One cell's facts over the calendar days ``days``: exact ratios on positive capacity, the tri-state signals
    (unknown when work could be measured but the calendar or the arrangements are incomplete) and the actual-work
    evidence."""
    complete = days.known == days.count
    known_coverage = bool(days.known) or cell.has_known_coverage
    measures = cell_measures(cell)
    cap_us = cell.cap_us
    known_ratio, known_demand = (
        (Fraction(cell.occupied_us, cap_us), Fraction(cell.load_us, cap_us))
        if known_coverage and work_available and cap_us > 0
        else (None, None)
    )
    ratio, demand = (known_ratio, known_demand) if complete else (None, None)
    signal_unknown, off_shift, zero_capacity, conflict = cell_signals(
        cell, complete, work_available, potential_work=potential_work
    )
    return CellValues(
        measures,
        complete,
        known_coverage,
        ratio,
        demand,
        known_ratio,
        known_demand,
        signal_unknown,
        off_shift,
        zero_capacity,
        conflict,
        True
        if complete and work_available and cap_us > 0 and cell.load_us > cap_us
        else None
        if signal_unknown
        else False,
        "recorded" if work_available and cell.actual_us > 0 else "not_recorded",
    )


#: One calendar day of a span, its measured kernel cell, and how many days it stands for (an unread calendar's one
#: span cell stands for every day of the span, all unknown alike).
DayCell = Tuple[CalendarDay, Any, int]


def _high_pressure_period(day: CalendarDay, cap_us: int, occ_us: int, load_us: int) -> Dict[str, Any]:
    period: Dict[str, Any] = {"date": day.date, "start": day.low.isoformat(), "end": day.high.isoformat()}
    put_hours(period, "available_hours", cap_us)
    put_hours(period, "occupied_hours", occ_us)
    put_hours(period, "summed_load_hours", load_us)
    period.update(
        utilization_ratio=float(Fraction(occ_us, cap_us)),
        demand_ratio=float(Fraction(load_us, cap_us)),
    )
    return period


def _fold_daily(daily: Sequence[DayCell], work_available: bool, threshold, *, include_details: bool):
    """Single daily fold core shared by ``window_statistics`` and ``window_cohort_statistics``: tracks peak via integer
    cross-multiplication, known coverage (including night-shift tails), and ``True > None > False`` high-pressure."""
    limit = pressure_threshold(threshold)
    limit_num, limit_den = limit.numerator, limit.denominator
    all_complete = work_available
    best_occ = best_cap = 0
    high_pressure: Optional[bool] = False
    zero_days = 0
    high_periods: List[Dict[str, Any]] = []
    overload_count = conflict_count = 0
    high_unknown = overload_unknown = conflict_unknown = False
    day_count = unknown_periods = unavailable_periods = 0
    for day, cell, count in daily:
        cal_complete = day.available
        if not cal_complete:
            all_complete = False
        known_coverage = cal_complete or cell.has_known_coverage
        day_complete = cal_complete and work_available
        cap_us, occ_us = cell.cap_us, cell.occupied_us
        if cap_us > 0 and work_available and known_coverage:
            if best_cap == 0 or occ_us * best_cap > best_occ * cap_us:
                best_occ, best_cap = occ_us, cap_us
        has_ratio = day_complete and cap_us > 0
        signal_unknown = (not day_complete) and (cell.span_occupied_us > 0 or not work_available)
        pressure: Optional[bool] = None
        if include_details or high_pressure is not True:
            pressure = pressure_signal_us(occ_us, cap_us, has_ratio, signal_unknown, limit_num, limit_den)
            if pressure is True or (pressure is None and high_pressure is False):
                high_pressure = pressure
        if not include_details:
            continue
        day_count += count
        if not day_complete:
            unknown_periods += count
            if not known_coverage and not work_available:
                unavailable_periods += count
        load_us = cell.load_us
        if pressure is True:
            high_periods.append(_high_pressure_period(day, cap_us, occ_us, load_us))
        elif pressure is None:
            high_unknown = True
        if has_ratio and load_us > cap_us:
            overload_count += count
        elif signal_unknown:
            overload_unknown = True
        if work_available and cell.avail_excess_us > 0:
            conflict_count += count
        elif signal_unknown:
            conflict_unknown = True
        if cal_complete and cap_us == 0:
            zero_days += count
    peak_value = None if best_cap == 0 else float(Fraction(best_occ, best_cap))
    return (
        high_pressure,
        peak_value,
        peak_value if all_complete else None,
        (
            day_count,
            unknown_periods,
            unavailable_periods,
            zero_days,
            high_periods,
            high_unknown,
            overload_count,
            overload_unknown,
            conflict_count,
            conflict_unknown,
        ),
    )


def window_cohort_statistics(
    daily: Sequence[DayCell], work_available: bool, threshold
) -> Tuple[Optional[bool], Optional[float], Optional[float]]:
    """Default-cohort daily fold: tri-state ``high_pressure`` and exact integer-tracked ``known_peak_utilization`` /
    ``peak_utilization``, skipping period lists and per-day ``Fraction`` / ``CellValues`` allocations."""
    high_pressure, known_peak, peak, _details = _fold_daily(daily, work_available, threshold, include_details=False)
    return high_pressure, known_peak, peak


def window_statistics(daily: Sequence[DayCell], work_available: bool, threshold):
    """Peak and pressure over every calendar day of a span (``daily``), and the day-filter facts over the same days."""
    high_pressure, peak_value, complete_peak, details = _fold_daily(
        daily, work_available, threshold, include_details=True
    )
    (
        day_count,
        unknown_periods,
        unavailable_periods,
        zero_days,
        high_periods,
        high_unknown,
        overload_count,
        overload_unknown,
        conflict_count,
        conflict_unknown,
    ) = details
    result = {
        "known_peak_utilization": peak_value,
        "peak_utilization": complete_peak,
        "daily_peak_utilization": complete_peak,
        "high_pressure": high_pressure,
        "zero_capacity_days": zero_days,
        "demand_overload": True if overload_count else None if overload_unknown else False,
        "high_pressure_period_count": None if high_unknown else len(high_periods),
        "known_high_pressure_period_count": len(high_periods),
        "high_pressure_periods": high_periods,
        "demand_overload_period_count": None if overload_unknown else overload_count,
        "conflict_period_count": None if conflict_unknown else conflict_count,
        "pressure_threshold": threshold,
    }
    summary = {
        "state": "complete"
        if not unknown_periods
        else "unavailable"
        if unavailable_periods == day_count
        else "partial",
        **{
            field: result[field]
            for field in (
                "high_pressure",
                "demand_overload",
                "high_pressure_period_count",
                "demand_overload_period_count",
                "conflict_period_count",
                "high_pressure_periods",
            )
        },
        "conflict": True if conflict_count else None if conflict_unknown else False,
        "period_peak_utilization": result["daily_peak_utilization"],
        "unknown_period_count": unknown_periods,
    }
    return result, summary


#: One period ``(start, end, group, placeholder)``: its group is the policy date it pages under.
PeriodBound = Tuple[datetime, datetime, str, Optional[str]]


def period_identity(first, last, group, placeholder, grain):
    """One period's public identity: its bucket key, the group it pages under (a shift's policy date) and bounds."""
    key = grain + ":" + first.isoformat() + "/" + last.isoformat()
    return {
        "key": key,
        "bucket_key": key,
        "group_key": group if grain == "shift" else key,
        "date": group,
        "grain": grain,
        "start": first.isoformat(),
        "end": last.isoformat(),
        "placeholder": placeholder,
    }
