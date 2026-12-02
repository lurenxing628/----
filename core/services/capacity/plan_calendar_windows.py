"""Date-key policies projected to disjoint, priority-aware local windows."""

import math
from collections import defaultdict
from datetime import datetime, time, timedelta
from typing import Any, Dict, Optional

from core.errors import ValidationError
from core.services.scheduler.calendar.engine import (
    IncompleteCalendarSnapshotError,
    overlay_overnight_tail_windows,
)
from core.shared.local_datetime import row_interval

from .plan_calendar_intervals import (
    HOUR_MICROSECONDS,
    IntervalIndex,
    hours,
    interval_microseconds,
    union,
    union_sorted,
    wire,
)
from .plan_calendar_issues import issue

_MEASURES = ("available_hours", "effective_hours", "normal_available_hours", "normal_effective_hours",
             "urgent_available_hours", "urgent_effective_hours")


def unavailable(basis, code) -> Dict[str, Any]:
    return dict(state="unavailable", basis=basis, windows=None, issues=[issue(code)],
                **dict.fromkeys(_MEASURES))


def _overlay(windows):
    """Today owns overlap with yesterday, matching policy_for_datetime precedence."""
    return [
        row if (start, end) == (row["start"], row["end"]) else dict(row, start=start, end=end)
        for start, end, row in overlay_overnight_tail_windows(
            [(row["start"], row["end"], row["policy_date"], row) for row in windows]
        )
    ]


def measures(windows, durations):
    result: Dict[str, float] = dict.fromkeys(_MEASURES, 0.0)
    for row, duration in zip(windows, durations):
        for mode in ("", "normal_", "urgent_"):
            allowed = row["allow_normal"] or row["allow_urgent"] if not mode else row["allow_" + mode[:-1]]
            if allowed:
                result[mode + "available_hours"] += duration
                result[mode + "effective_hours"] += duration * row["efficiency"]
    if any(not math.isfinite(value) for value in result.values()):
        raise ValueError("Nonfinite calendar capacity")
    return {key: value / HOUR_MICROSECONDS for key, value in result.items()}


def policy_projection(engine, first_day, last_day, start, end, operator_id=None) -> Dict[str, Any]:
    windows, failures, day = [], [], first_day
    basis = "personal_or_operator_shift_calendar" if operator_id is not None else "global_calendar"
    while True:
        try:
            day_str = day.isoformat()
            policy = engine._policy_for_date(day_str, operator_id)
            for low, high in policy.work_windows():
                low, high = max(low, start), min(high, end)
                if low < high:
                    windows.append({"start": low, "end": high, "policy_date": day_str,
                                    "allow_normal": policy.is_priority_allowed("normal"),
                                    "allow_urgent": policy.is_priority_allowed("urgent"),
                                    "efficiency": policy.efficiency, "provenance": engine.provenance(day_str, operator_id)})
        except (ValidationError, ValueError, TypeError, OverflowError) as exc:
            failures.append((day, exc))
        if day == last_day:
            break
        day += timedelta(days=1)
    windows = _overlay(windows)
    for day, exc in failures:
        low = max(start, datetime.combine(day, time.min))
        high = min(end, datetime.combine(day, time.min) + timedelta(days=2))
        # A valid newer date policy owns its whole window even when yesterday's
        # profile is broken. Only uncovered, potentially affected time is unknown.
        overriding = IntervalIndex([(row["start"], row["end"]) for row in windows
                                    if row["policy_date"] > day.isoformat()])
        # Exact: whole microseconds over one divisor stay strictly ordered (1 µs ≫ float spacing).
        if low < high and overriding.hours_between(low, high) < interval_microseconds(low, high) / HOUR_MICROSECONDS:
            if isinstance(exc, IncompleteCalendarSnapshotError):
                result = unavailable(basis, "calendar_unavailable")
                result["issues"][0].update(missing_fact=exc.missing_fact, policy_date=exc.policy_date)
                return result
            result = unavailable(basis, "calendar_invalid")
            result["issues"][0]["policy_date"] = day.isoformat()
            return result
    durations = [interval_microseconds(row["start"], row["end"]) for row in windows]
    try:
        capacity = measures(windows, durations)
    except ValueError:
        return unavailable(basis, "calendar_invalid")
    return dict(state="available", basis=basis, windows=windows, issues=[], **capacity)


def public_windows(windows, wired=None):
    if windows is None:
        return None
    if not windows:
        return []
    if wired is not None:
        entry = wired.get(id(windows))
        if entry is not None and entry[0] is windows:
            return entry[1]
    result = [dict(row, start=wire(row["start"]), end=wire(row["end"])) for row in windows]
    if wired is not None:
        wired[id(windows)] = (windows, result)
    return result


def public_global_projection(projection: Dict[str, Any], wired, *, include_windows: bool) -> Dict[str, Any]:
    """The global calendar (``policy_projection``) as public: an available one with its wire windows."""
    result = dict(projection)
    if result["state"] == "available":
        result["windows"] = public_windows(result["windows"], wired) if include_windows else []
    return result


def public_resource_projection(projection: Dict[str, Any], wired, *, include_windows: bool) -> Dict[str, Any]:
    """One resource's calendar as public: an available one (``apply_resource``) with its wire windows and downtime."""
    result = dict(projection)
    if result["state"] == "available":
        if include_windows:
            result.update(windows=public_windows(result["windows"], wired),
                          downtime_windows=public_windows(result["downtime_windows"]))
        else:
            result.update(windows=[], downtime_windows=[])
    return result


def public_archived_calendar(calendar: Dict[str, Any]) -> Dict[str, Any]:
    raw_days = calendar["days"]
    wired = {}
    days = [
        {**public_resource_projection(day, wired, include_windows=True),
         "start": wire(day["start"]), "end": wire(day["end"])}
        for day in raw_days
    ]
    known_windows = [window for day in days if day["state"] == "available" for window in day["windows"]]
    downtime_windows = [
        {"start": wire(low), "end": wire(high)}
        for low, high in union(
            (row["start"], row["end"])
            for day in raw_days
            if day["state"] == "available"
            for row in day["downtime_windows"]
        )
    ]
    return {
        **calendar,
        "days": days,
        "known_windows": known_windows,
        "windows": known_windows if calendar["windows"] is not None else None,
        "downtime_windows": downtime_windows,
    }


def available_intervals(projection, priority=None):
    if projection["state"] != "available":
        return None
    mode = None if priority is None else ("normal" if priority == "normal" else "urgent")
    flag = "allow_normal" if mode == "normal" else "allow_urgent"
    return union_sorted(
        (row["start"], row["end"])
        for row in projection["windows"]
        if (row[flag] if mode is not None else row["allow_normal"] or row["allow_urgent"])
    )


def resource_record_unavailable(raw, basis) -> Optional[Dict[str, Any]]:
    # 设备与人员的状态值域由表的 CHECK 保证，记录在就能投影。
    return unavailable(basis, "resource_missing") if raw is None else None


def apply_resource(base: Dict[str, Any], raw, kind, intervals, start, end) -> Dict[str, Any]:
    """``intervals`` are the machine's active downtime windows overlapping [start, end); an operator has none."""
    basis = "global_calendar_machine_availability" if kind == "machine" else "personal_or_operator_shift_calendar"
    result = dict(base, basis=basis, status=raw["status"])
    if result["state"] != "available":
        return result
    downtime = union((max(start, low), min(end, high)) for low, high in intervals)
    if not downtime:
        # A checked resource without intersecting downtime shares the policy's
        # read-only windows and capacity. State never mutates that base.
        result.update(downtime_windows=[], downtime_scope_hours=0.0, downtime_available_hours=0.0)
        if raw["status"] != "active":
            result.update(windows=[], **dict.fromkeys(_MEASURES, 0.0))
        return result
    result["downtime_windows"] = [{"start": low, "end": high} for low, high in downtime]
    remaining, durations = _subtract_windows(base["windows"], downtime)
    remaining_measures = measures(remaining, durations)
    windows = remaining if raw["status"] == "active" else []
    result.update(
        windows=windows,
        **(remaining_measures if raw["status"] == "active" else dict.fromkeys(_MEASURES, 0.0)),
    )
    result["downtime_scope_hours"] = hours(downtime)
    result["downtime_available_hours"] = base["available_hours"] - remaining_measures["available_hours"]
    return result


def _subtract_windows(windows, downtime):
    """Linear sweep; do not rescan the entire downtime list for every work day."""
    result, durations, j = [], [], 0
    for row in windows:
        start, end = row["start"], row["end"]
        while j < len(downtime) and downtime[j][1] <= start:
            j += 1
        k, cursor = j, start
        while k < len(downtime) and downtime[k][0] < end:
            low, high = downtime[k]
            if cursor < low:
                stop = min(low, end)
                result.append(dict(row, start=cursor, end=stop))
                durations.append(interval_microseconds(cursor, stop))
            cursor = max(cursor, high)
            k += 1
        if cursor < end:
            result.append(dict(row, start=cursor, end=end))
            durations.append(interval_microseconds(cursor, end))
    return result, durations


def project_resource_calendars(engine, facts, ids, first, last, start, end, *, global_calendar=None):
    def global_base():
        nonlocal global_calendar
        if global_calendar is None:
            global_calendar = policy_projection(engine, first, last, start, end)
        return global_calendar

    downtime = defaultdict(list)
    for row in facts["downtimes"]:
        downtime[row["machine_id"]].append(row_interval(row))
    personal_operators = {row["operator_id"] for row in facts["personal"]}
    shift_bases = {}
    for kind in ("machine", "operator"):
        basis = "global_calendar_machine_availability" if kind == "machine" else "personal_or_operator_shift_calendar"
        records = {row[kind + "_id"]: row for row in facts[kind + "s"]}
        for key in ids.get(kind, ()):
            raw = records.get(key)
            rejected = resource_record_unavailable(raw, basis)
            if rejected is not None:
                yield kind, key, raw, rejected
                continue
            if kind == "machine":
                base = global_base()
            elif key not in personal_operators:
                profile = engine.shift_profiles.get(key)
                shift_key = None if profile is None else profile["shift_profile_id"]
                if shift_key is None:
                    base = global_base()
                else:
                    if shift_key not in shift_bases:
                        shift_bases[shift_key] = policy_projection(engine, first, last, start, end, key)
                    base = shift_bases[shift_key]
            else:
                # 有个人日历的人逐人投影。
                base = policy_projection(engine, first, last, start, end, key)
            yield kind, key, raw, apply_resource(base, raw, kind, downtime[key] if kind == "machine" else [], start, end)
