"""Independent Fraction-reference differential tests for D1 resource cohorts, integer daily reductions, and frame merging."""

import json
import random
from datetime import datetime, timedelta
from fractions import Fraction
from typing import Any, Dict, List, Optional, Sequence, Tuple

from core.infrastructure.migration_state import CURRENT_SCHEMA_VERSION
from core.models.enums import RUN_RESOURCE_VIEW_VALUES
from core.services.workbench.facts import resource_projection, resource_streaming
from core.services.workbench.facts.archived_calendar import ArchivedCalendar
from core.services.workbench.facts.decision_read_models import (
    ALL_RESOURCE_METRIC_KEYS,
    build_resource_metrics_from_summaries,
    resource_catalog,
)
from core.services.workbench.facts.decision_side_tables import precompute_default_resource_cohorts
from core.services.workbench.facts.resource_calendar import CalendarDay, ResourceCalendar
from core.services.workbench.facts.resource_frames import UnreadCalendar
from core.services.workbench.facts.resource_pressure import (
    DEFAULT_PRESSURE_THRESHOLD,
    pressure_signal,
    pressure_threshold,
)
from core.services.workbench.facts.resource_projection import OccupancyBudget, ResourceTaskIndex
from core.services.workbench.facts.resource_summary import put_hours, resource_summary
from core.services.workbench.facts.resource_values import (
    DaySpan,
    cell_values,
    ratio_float,
    window_cohort_statistics,
    window_statistics,
)
from core.shared.strict_json import canonical_json
from tests._support.resource_measure import (
    MACHINE,
    OPERATOR,
    at,
    measure,
    resource_calendar,
    saved_calendar,
    task,
    task_interval_map,
)

MACHINE2 = {"ref": "m:mill", "kind": "machine", "label": "归档设备2", "saved_id": "M2"}
OPERATOR2 = {"ref": "o:worker2", "kind": "operator", "label": "归档人员2", "saved_id": "O2"}


def _old_fraction_window_statistics(
    daily_cells: Sequence[Tuple[CalendarDay, Any, int]],
    work_available: bool,
    threshold: float,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Independent pre-D1 Fraction reference implementation of ``window_statistics``."""
    daily_values = []
    for day, cell, count in daily_cells:
        days = DaySpan(count, count if day.available else 0, day.issues)
        values = cell_values(
            cell,
            days,
            work_available,
            potential_work=cell.span_occupied_us > 0 or not work_available,
        )
        daily_values.append((day, values, count))

    complete = all(value.calendar_complete for _day, value, _count in daily_values) and work_available
    peak: Optional[Fraction] = None
    high_pressure: Optional[bool] = False
    zero_days = 0
    limit = pressure_threshold(threshold)
    high_periods: List[Dict[str, Any]] = []
    overload_count = conflict_count = 0
    high_unknown = overload_unknown = conflict_unknown = False
    day_count = unknown_periods = unavailable_periods = 0
    for day, value, count in daily_values:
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
        if pressure is True or (pressure is None and high_pressure is False):
            high_pressure = pressure
        zero_days += count * int(day.available and value.capacity_us == 0)
    peak_value = ratio_float(peak)
    result = {
        "known_peak_utilization": peak_value,
        "peak_utilization": peak_value if complete else None,
        "daily_peak_utilization": peak_value if complete else None,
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


def _old_solo_precompute_cohorts(
    archived_cal: ArchivedCalendar,
    context_resources: Sequence[Dict[str, Any]],
    start: datetime,
    end: datetime,
    official_pack: Dict[str, Any],
    candidate_packs: Sequence[Dict[str, Any]],
):
    """Independent reference: one fresh ``ResourceTaskIndex`` and one solo ``window`` fold per side and view."""
    cand_res, off_res = {}, {}
    for view in RUN_RESOURCE_VIEW_VALUES:
        pools = [pack["resource_views"][view]["resources"] for pack in candidate_packs]
        cand_res[view] = resource_catalog(pools, context_resources)
        off_res[view] = resource_catalog(
            pools + [official_pack["resource_views"][view]["resources"]], context_resources
        )
    all_res = {r["ref"]: r for v in RUN_RESOURCE_VIEW_VALUES for r in off_res[v]}
    norm_cals = {
        resource["ref"]: ResourceCalendar(calendar["days"])
        for resource, calendar in archived_cal.project(list(all_res.values()), start, end, need_pieces=False).resources
    }

    def solo_side(pack, available: bool, modes):
        cohorts = {}
        for view in RUN_RESOURCE_VIEW_VALUES:
            idx = ResourceTaskIndex(
                pack["tasks_by_view"][view],
                start,
                end,
                calendar=archived_cal,
                cross_window=True,
                work_available=available,
                task_intervals=pack["intervals"],
                actual_occupancy_refs=pack["actual_refs"],
            )
            w_rows = {res["ref"]: idx.window(res, norm_cals[res["ref"]]) for res in off_res[view]}
            for mode in modes:
                cohort_res = off_res[view] if mode == "admission_official" else cand_res[view]
                summaries = {
                    kind: resource_summary(
                        [w_rows[r["ref"]] for r in cohort_res if r["kind"] == kind],
                        kind=kind,
                        identity_issues=idx.identity_issues,
                        work_available=available,
                    )
                    for kind in ("machine", "operator")
                }
                cohorts[f"{mode}:{view}"] = {
                    "summaries": summaries,
                    "metrics": build_resource_metrics_from_summaries(
                        summaries, w_rows, cohort_res, available, keys=ALL_RESOURCE_METRIC_KEYS
                    ),
                }
        return cohorts

    out_official = solo_side(official_pack, official_pack["available"], ("admission_official",))
    out_candidates = {
        pack["candidate_ref"]: solo_side(pack, True, ("admission_official", "candidates")) for pack in candidate_packs
    }
    return out_official, out_candidates


def _multi_resource_calendar(machine_days=None, operator_days_by_id=None) -> ArchivedCalendar:
    """Archived calendar supporting MACHINE, MACHINE2, OPERATOR, and OPERATOR2."""

    def day_row(date: str, periods, **owner):
        return {
            **owner,
            "date": date,
            "day_type": "workday" if periods else "holiday",
            "efficiency_bp": 10000,
            "allow_normal": "yes",
            "allow_urgent": "no",
            "remark": None,
            "periods_json": json.dumps([{"start": s, "end": e, "day_offset": 0} for s, e in periods]),
        }

    op_rows = []
    for op_id, days in sorted((operator_days_by_id or {}).items()):
        for date, periods in sorted(days.items()):
            op_rows.append(day_row(date, periods, operator_id=op_id))
    resources = (MACHINE, MACHINE2, OPERATOR, OPERATOR2)
    return ArchivedCalendar(
        {
            "SchemaVersion": [{"id": 1, "version": CURRENT_SCHEMA_VERSION}],
            "WorkbenchEntityRefs": [
                {"kind": r["kind"], "ref": r["ref"], "entity_key": r["saved_id"], "active": 1} for r in resources
            ],
            "Machines": [
                {"machine_id": r["saved_id"], "name": r["label"], "status": "active"} for r in (MACHINE, MACHINE2)
            ],
            "Operators": [
                {"operator_id": r["saved_id"], "name": r["label"], "status": "active", "max_concurrent_machines": 1}
                for r in (OPERATOR, OPERATOR2)
            ],
            "WorkCalendar": [day_row(date, periods) for date, periods in sorted((machine_days or {}).items())],
            "OperatorCalendar": op_rows,
            "MachineDowntimes": [],
            "WorkbenchOperatorProfiles": [
                {"operator_id": r["saved_id"], "shift_profile_id": "retired-shift", "skills_declared": 0}
                for r in (OPERATOR, OPERATOR2)
            ],
            "WorkbenchShiftProfiles": [],
            "WorkbenchShiftPatternDays": [],
            "WorkbenchCalendarDefaults": [{"singleton": 1, "periods_json": "[]"}],
        }
    )


def _pack(tasks_selected, tasks_full, *, actual_refs=frozenset(), candidate_ref=None):
    all_tasks = list(tasks_full)
    for row in tasks_selected:
        if row not in all_tasks:
            all_tasks.append(row)
    intervals = task_interval_map(all_tasks)

    def view_resources(rows):
        seen = {}
        for row in rows:
            for kind in ("machine", "operator"):
                res = row[kind]
                if res is not None:
                    seen.setdefault((kind, res["ref"]), {"kind": kind, "ref": res["ref"], "label": res["label"]})
        return [seen[key] for key in sorted(seen)]

    result = {
        "resource_views": {
            "selected_batches": {"resources": view_resources(tasks_selected)},
            "full_candidate": {"resources": view_resources(tasks_full)},
        },
        "intervals": intervals,
        "actual_refs": actual_refs,
        "available": True,
        "tasks_by_view": {
            "selected_batches": list(tasks_selected),
            "full_candidate": list(tasks_full),
        },
    }
    if candidate_ref is not None:
        result["candidate_ref"] = candidate_ref
    return result


def test_integer_cross_multiply_exact_boundaries_and_peak_matching():
    """4.8h/6h == 0.8 (plus -1us and +1us neighbors) and peak tracking match independent Fraction reference bit-for-bit."""
    d1, d2, d3 = "2026-09-07", "2026-09-08", "2026-09-09"
    start, end = at("00:00:00", d1), at("00:00:00", "2026-09-10")
    archived = saved_calendar(
        {
            d1: [("08:00", "14:00")],  # 6h
            d2: [("08:00", "14:00")],  # 6h
            d3: [("08:00", "16:00")],  # 8h
        }
    )
    days = resource_calendar(archived, MACHINE, start, end)
    exact_dt = datetime.fromisoformat(at("12:48:00", d1))
    below_end = (exact_dt - timedelta(microseconds=1)).isoformat()
    above_end = (exact_dt + timedelta(microseconds=1)).isoformat()
    # -1us below 0.8, exact 4.8h/6h == 6.4h/8h == 0.8, and +1us above 0.8.
    cases = (
        ([task("b1", "op:b1", at("08:00:00", d1), below_end)], False, float(Fraction(17_279_999_999, 21_600_000_000))),
        (
            [
                task("e1", "op:e1", at("08:00:00", d1), below_end),
                task("e2", "op:e2", at("08:00:00", d2), at("12:48:00", d2)),
                task("e3", "op:e3", at("08:00:00", d3), at("14:24:00", d3)),
            ],
            True,
            0.8,
        ),
        ([task("a1", "op:a1", at("08:00:00", d1), above_end)], True, float(Fraction(17_280_000_001, 21_600_000_000))),
    )
    checked = 0
    for rows, expected_hp, expected_peak in cases:
        idx = measure(rows, start, end, archived)
        idx.window(MACHINE, days, threshold=0.8)
        daily_cells = idx._daily_cells(MACHINE, days, idx.low, idx.high)
        ref_stats, ref_summary = _old_fraction_window_statistics(daily_cells, True, 0.8)
        got_stats, got_summary = window_statistics(daily_cells, True, 0.8)
        cohort_hp, cohort_known_peak, cohort_peak = window_cohort_statistics(daily_cells, True, 0.8)
        assert got_stats == ref_stats
        assert got_summary == ref_summary
        assert got_stats["high_pressure"] is expected_hp
        assert got_stats["peak_utilization"] == expected_peak
        assert (cohort_hp, cohort_known_peak, cohort_peak) == (
            ref_stats["high_pressure"],
            ref_stats["known_peak_utilization"],
            ref_stats["peak_utilization"],
        )
        checked += 1
    assert checked == 3


def test_whole_window_cohort_signals_against_independent_expectations():
    """Independent expected whole-window signals (off-shift actual, zero-capacity, conflict, unavailable) kill
    mutations inside ``cell_signals`` even when both ``window`` and ``cohort_window`` share it."""
    d1, d2 = "2026-09-07", "2026-09-08"
    start, end = at("00:00:00", d1), at("00:00:00", "2026-09-09")
    archived = saved_calendar(
        machine_days={d1: [("08:00", "16:00")], d2: []},
        operator_days={d1: [("08:00", "16:00")]},  # d2 is unknown for OPERATOR
    )
    m_days = resource_calendar(archived, MACHINE, start, end)
    o_days = resource_calendar(archived, OPERATOR, start, end)

    # 1. 08:00-16:00 shift + 19:00-20:00 saved actual report -> off_shift_actual_work=True, zero_capacity=False, conflict=False.
    off_shift_rows = [
        task("act-1", "op:a1", at("08:00:00", d1), at("10:00:00", d1), segment_index=0),
        task("act-1", "op:a1", at("19:00:00", d1), at("20:00:00", d1), segment_index=1),
    ]
    idx_off = measure(
        off_shift_rows, start, end, archived, actual_occupancy_refs=frozenset({("act-1", 0), ("act-1", 1)})
    )
    for win in (idx_off.cohort_window(MACHINE, m_days), idx_off.window(MACHINE, m_days)):
        assert win["off_shift_actual_work"] is True
        assert win["zero_capacity_reservation"] is False
        assert win["conflict"] is False
    assert (
        resource_summary([idx_off.cohort_window(MACHINE, m_days)], kind="machine")["off_shift_actual_work_count"] == 1
    )

    # 2. Actual report on unknown operator day d2 -> off_shift_actual_work=None; planned reservation on known rest d2 -> zero_capacity=True.
    unk_act_rows = [task("act-u", "op:au", at("19:00:00", d2), at("20:00:00", d2), segment_index=0)]
    idx_unk_act = measure(unk_act_rows, start, end, archived, actual_occupancy_refs=frozenset({("act-u", 0)}))
    for win in (idx_unk_act.cohort_window(OPERATOR, o_days), idx_unk_act.window(OPERATOR, o_days)):
        assert win["off_shift_actual_work"] is None
        assert win["zero_capacity_reservation"] is False

    rest_plan_rows = [task("plan-r", "op:pr", at("09:00:00", d2), at("11:00:00", d2))]
    idx_rest = measure(rest_plan_rows, start, end, archived)
    for win in (idx_rest.cohort_window(MACHINE, m_days), idx_rest.window(MACHINE, m_days)):
        assert win["off_shift_actual_work"] is False
        assert win["zero_capacity_reservation"] is True
        assert win["conflict"] is False

    # 3. Overlapping planned tasks inside 08:00-16:00 shift -> conflict=True.
    conflict_rows = [
        task("p1", "op:p1", at("08:00:00", d1), at("11:00:00", d1)),
        task("p2", "op:p2", at("09:00:00", d1), at("12:00:00", d1)),
    ]
    idx_conf = measure(conflict_rows, start, end, archived)
    for win in (idx_conf.cohort_window(MACHINE, m_days), idx_conf.window(MACHINE, m_days)):
        assert win["conflict"] is True
        assert win["off_shift_actual_work"] is False
        assert win["zero_capacity_reservation"] is False

    # 4. work_available=False -> all tri-state signals are None.
    idx_unavail = measure([], start, end, archived, work_available=False)
    for win in (idx_unavail.cohort_window(MACHINE, m_days), idx_unavail.window(MACHINE, m_days)):
        assert win["off_shift_actual_work"] is None
        assert win["zero_capacity_reservation"] is None
        assert win["conflict"] is None
        assert win["high_pressure"] is None


def test_night_shift_tail_known_coverage_and_tri_state_precedence():
    """Night-shift tail on an unknown day preserves ``known_peak_utilization`` with ``peak_utilization=None``,
    and tri-state ``high_pressure`` strictly obeys ``True > None > False`` regardless of day order."""
    d1, d2, d3, d4 = "2026-09-07", "2026-09-08", "2026-09-09", "2026-09-10"
    start, end = at("00:00:00", d1), at("00:00:00", "2026-09-11")
    # d1 known night shift 22:00-02:00 spilling 2h into unknown d2 (has_known_coverage=True on d2);
    # d3 unknown without spill; d4 known 08:00-12:00.
    archived = saved_calendar(
        operator_days={
            d1: [("22:00", "02:00")],
            d4: [("08:00", "12:00")],
        }
    )
    days = resource_calendar(archived, OPERATOR, start, end)

    scenarios = [
        # (None on d2 spill with work, True on d4 full load) -> None then True => True
        (
            [
                task("spill", "op:spill", at("00:00:00", d2), at("01:00:00", d2)),
                task("d4_full", "op:d4", at("08:00:00", d4), at("12:00:00", d4)),
            ],
            True,
            1.0,
        ),
        # (True on d1 full 2h before midnight, None on d3 unknown day with work) -> True then None => True
        (
            [
                task("d1_full", "op:d1", at("22:00:00", d1), at("00:00:00", d2)),
                task("d3_unk", "op:d3", at("09:00:00", d3), at("10:00:00", d3)),
            ],
            True,
            1.0,
        ),
        # (False on d1 idle, spill work on unknown d2 gives 0.75 known ratio on d2 tail, False on d4 idle) -> None
        (
            [task("spill75", "op:spill75", at("00:00:00", d2), at("01:30:00", d2))],
            None,
            0.75,
        ),
        # (No work on unknown days, 0.5 on d4) -> False
        (
            [task("d4_half", "op:d4h", at("08:00:00", d4), at("10:00:00", d4))],
            False,
            0.5,
        ),
    ]
    for rows, expected_hp, expected_known_peak in scenarios:
        idx = measure(rows, start, end, archived)
        full_win = idx.window(OPERATOR, days)
        cohort_win = idx.cohort_window(OPERATOR, days)
        daily_cells = idx._daily_cells(OPERATOR, days, idx.low, idx.high)
        ref_stats, ref_summary = _old_fraction_window_statistics(daily_cells, True, DEFAULT_PRESSURE_THRESHOLD)
        got_stats, got_summary = window_statistics(daily_cells, True, DEFAULT_PRESSURE_THRESHOLD)
        assert got_stats == ref_stats and got_summary == ref_summary
        assert full_win["high_pressure"] is cohort_win["high_pressure"] is expected_hp
        assert full_win["known_peak_utilization"] == cohort_win["known_peak_utilization"] == expected_known_peak
        assert full_win["peak_utilization"] is cohort_win["peak_utilization"] is None
        assert resource_summary([cohort_win], kind="operator") == resource_summary([full_win], kind="operator")


def test_zero_capacity_unread_calendar_work_unavailable_and_point_window():
    """Zero-capacity days, UnreadCalendar, work_available=False, and point-window potential_work match reference."""
    start, end = at("00:00:00", "2026-09-07"), at("00:00:00", "2026-09-10")
    rows = [task("r1", "op:r1", at("08:00:00", "2026-09-08"), at("10:00:00", "2026-09-08"))]
    # 1. Known zero-capacity calendar
    rest_cal = saved_calendar()
    rest_days = resource_calendar(rest_cal, MACHINE, start, end)
    idx_rest = measure(rows, start, end, rest_cal)
    assert resource_summary([idx_rest.cohort_window(MACHINE, rest_days)], kind="machine") == resource_summary(
        [idx_rest.window(MACHINE, rest_days)], kind="machine"
    )
    # 2. work_available=False
    work_cal = saved_calendar({"2026-09-08": [("08:00", "16:00")]})
    work_days = resource_calendar(work_cal, MACHINE, start, end)
    idx_unavail = measure([], start, end, work_cal, work_available=False)
    assert resource_summary(
        [idx_unavail.cohort_window(MACHINE, work_days)], kind="machine", work_available=False
    ) == resource_summary([idx_unavail.window(MACHINE, work_days)], kind="machine", work_available=False)
    # 3. UnreadCalendar (multiple days collapsed into 1 span cell with count=3)
    unread = UnreadCalendar(
        [{"code": "calendar_read_limit", "message": "limit"}],
        machines={MACHINE["ref"]: {"status": "active"}},
        operators={OPERATOR["ref"]: {"status": "active", "max_concurrent_machines": 1}},
    )
    idx_unread = ResourceTaskIndex(
        rows,
        datetime.fromisoformat(start),
        datetime.fromisoformat(end),
        calendar=unread,
        cross_window=True,
        task_intervals=task_interval_map(rows),
    )
    win_unread = idx_unread.window(MACHINE, unread)
    coh_unread = idx_unread.cohort_window(MACHINE, unread)
    daily_unread = idx_unread._daily_cells(MACHINE, unread, idx_unread.low, idx_unread.high)
    assert window_statistics(daily_unread, True, DEFAULT_PRESSURE_THRESHOLD) == _old_fraction_window_statistics(
        daily_unread, True, DEFAULT_PRESSURE_THRESHOLD
    )
    assert resource_summary([coh_unread], kind="machine") == resource_summary([win_unread], kind="machine")
    # 4. Point window with crossing task: whole-window task_count==1 (>0) while day span_occupied_us==0.
    pt = at("09:00:00", "2026-09-08")
    idx_pt = ResourceTaskIndex(
        rows,
        datetime.fromisoformat(pt),
        datetime.fromisoformat(pt),
        calendar=unread,
        cross_window=False,
        task_intervals=task_interval_map(rows),
    )
    win_pt = idx_pt.window(MACHINE, unread)
    coh_pt = idx_pt.cohort_window(MACHINE, unread)
    # Whole-window conflict uses task_count > 0 -> None; daily high_pressure uses span_occupied_us == 0 -> False.
    assert win_pt["conflict"] is coh_pt["conflict"] is None
    assert win_pt["high_pressure"] is coh_pt["high_pressure"] is False
    assert resource_summary([coh_pt], kind="machine") == resource_summary([win_pt], kind="machine")


def test_cross_side_merging_and_same_side_view_dedup_match_solo_byte_for_byte(monkeypatch):
    """Cross-side frame merging + same-side identical-view index reuse (with and without actual reports,
    and with asymmetric resource catalogs across views) produce byte-identical cohorts to solo measurement."""
    d1, d2, d3 = "2026-09-07", "2026-09-08", "2026-09-09"
    start = datetime.fromisoformat(at("00:00:00", d1))
    end = datetime.fromisoformat(at("00:00:00", "2026-09-10"))
    archived = _multi_resource_calendar(
        machine_days={d1: [("08:00", "16:00")], d2: [("08:00", "14:00")], d3: [("08:00", "16:00")]},
        operator_days_by_id={
            OPERATOR["saved_id"]: {d1: [("08:00", "16:00")], d2: [("22:00", "02:00")]},
            OPERATOR2["saved_id"]: {d1: [("08:00", "16:00")], d3: [("08:00", "12:00")]},
        },
    )
    # Official: selected_batches == full_candidate (no extra tasks, plus an external row ignored by index).
    off_rows = [
        task("off-1", "op:1", at("08:00:00", d1), at("12:00:00", d1)),
        task("off-ext", "op:ext", at("08:00:00", d1), at("10:00:00", d1), source="external"),
    ]
    off_pack = _pack(off_rows, off_rows)

    # Candidate 1: selected_batches and full_candidate have identical in-window occupying rows
    # (full_candidate only adds an out-of-window task), AND no actual reports -> must share 1 index!
    c1_sel = [task("c1-1", "op:1", at("08:00:00", d2), at("12:48:00", d2))]
    c1_out = task("c1-out", "op:out", at("08:00:00", "2026-09-15"), at("10:00:00", "2026-09-15"))
    c1_pack = _pack(c1_sel, c1_sel + [c1_out], candidate_ref="c1")

    # Candidate 2: has actual report segments and distinct selected_batches vs full_candidate
    # (extra resource MACHINE2/OPERATOR2 only in full_candidate -> asymmetric catalog across views!).
    c2_sel = [
        task("c2-1", "op:1", at("08:00:00", d1), at("10:00:00", d1), segment_index=0),
        task("c2-1", "op:1", at("19:00:00", d1), at("20:00:00", d1), segment_index=1),
        task("c2-2", "op:2", at("09:00:00", d1), at("11:00:00", d1)),
    ]
    c2_extra = task(
        "c2-bg",
        "op:bg",
        at("08:00:00", d3),
        at("12:00:00", d3),
        machine=MACHINE2,
        operator=OPERATOR2,
    )
    c2_pack = _pack(
        c2_sel,
        c2_sel + [c2_extra],
        actual_refs=frozenset({("c2-1", 0), ("c2-1", 1)}),
        candidate_ref="c2",
    )

    context_resources = [MACHINE, MACHINE2, OPERATOR, OPERATOR2]
    expected_off, expected_cands = _old_solo_precompute_cohorts(
        archived, context_resources, start, end, off_pack, [c1_pack, c2_pack]
    )

    measured = []
    orig_measure_frame = resource_projection.measure_frame

    def observe_measure(calendar, items):
        measured.extend((id(idx), res["kind"], res["ref"], need) for idx, res, need in items)
        orig_measure_frame(calendar, items)

    with monkeypatch.context() as scoped:
        scoped.setattr(resource_projection, "measure_frame", observe_measure)
        got_off, got_cands = precompute_default_resource_cohorts(
            archived, context_resources, start, end, off_pack, [c1_pack, c2_pack]
        )

    # Exact byte equivalence with independent solo baseline.
    assert canonical_json(got_off) == canonical_json(expected_off)
    assert canonical_json(got_cands) == canonical_json(expected_cands)
    # Same-side identical views deduplicate measurements: no duplicate (index, resource, need),
    # and M1/O1 are measured on 4 distinct task-sets (official 1 + c1 1 + c2 selected/full 2) instead of 6.
    assert measured and len(measured) == len(set(measured))
    measured_pairs = {(idx_id, kind, ref) for idx_id, kind, ref, _need in measured}
    for resource in (MACHINE, OPERATOR):
        assert sum(1 for _i, kind, ref in measured_pairs if (kind, ref) == (resource["kind"], resource["ref"])) == 4

    # Also verify streaming budget compliance under a tight budget limit (must still match byte-for-byte).
    resident_peaks = []

    def track_budget(calendar, items):
        orig_measure_frame(calendar, items)
        budgets = {id(idx.budget): idx.budget for idx, _res, _need in items}
        for b in budgets.values():
            resident_peaks.append(b.resident_cells())

    with monkeypatch.context() as scoped:
        # 1 window + 3 days = 4 cells per resource; budget 8 allows at most 2 resource-windows per batch.
        scoped.setattr(resource_projection, "MAX_OCCUPANCY_FRAME_CELLS", 8)
        scoped.setattr(resource_projection, "measure_frame", track_budget)
        got_off_tight, got_cands_tight = precompute_default_resource_cohorts(
            archived, context_resources, start, end, off_pack, [c1_pack, c2_pack]
        )
    assert canonical_json(got_off_tight) == canonical_json(expected_off)
    assert canonical_json(got_cands_tight) == canonical_json(expected_cands)
    assert resident_peaks and max(resident_peaks) <= 8


def test_prepare_batch_measures_isolates_truncated_and_overflowing_horizons():
    """Constraint #7: short cross-holiday operations near legal horizon limits never flip ``zero_capacity_reservation``
    when one index's horizon was truncated, and split frames when two windows' union exceeds 3661 policy days."""
    archived = _multi_resource_calendar(
        machine_days={"2026-09-08": [("08:00", "09:00")]},
        operator_days_by_id={OPERATOR2["saved_id"]: {"2026-09-08": []}},
    )
    base = datetime(2026, 9, 9)

    # Case A: near-limit legal 3659-day window (1 policy day of left headroom: 2026-09-08 is inside horizon, 2026-09-07
    # is outside) with two short boundary-crossing planned tasks:
    # - M1 (09-08 18:00..09-09 12:00) stays inside horizon and misses the 08:00-09:00 shift -> provably True;
    # - M2 (09-07 08:00..09-09 02:00) extends past horizon on the left, but the queryable 2026-09-08 shift overlaps it
    #   -> provably False (catches old occupancy_model skipping the truncated wing);
    # - O2 on the same span has no shift on 2026-09-08 and extends past horizon -> genuinely unknown (None).
    long_start = base.isoformat()
    long_end = (base + timedelta(days=3659)).isoformat()
    short_start = base.isoformat()
    short_end = (base + timedelta(days=7)).isoformat()
    days_long_m1 = resource_calendar(archived, MACHINE, long_start, long_end)
    days_long_m2 = resource_calendar(archived, MACHINE2, long_start, long_end)
    days_long_o2 = resource_calendar(archived, OPERATOR2, long_start, long_end)
    days_short_m1 = resource_calendar(archived, MACHINE, short_start, short_end)

    rows_a = [
        task("a-m1", "op:am1", (base - timedelta(hours=6)).isoformat(), (base + timedelta(hours=12)).isoformat()),
        task(
            "a-m2",
            "op:am2",
            (base - timedelta(days=2) + timedelta(hours=8)).isoformat(),
            (base + timedelta(hours=2)).isoformat(),
            machine=MACHINE2,
            operator=OPERATOR2,
        ),
    ]
    rows_b = [
        task("b-m1", "op:bm1", (base - timedelta(hours=6)).isoformat(), (base + timedelta(hours=12)).isoformat()),
    ]
    solo_a = measure(rows_a, long_start, long_end, archived, cross_window=True).window(MACHINE, days_long_m1)
    solo_a2 = measure(rows_a, long_start, long_end, archived, cross_window=True).window(MACHINE2, days_long_m2)
    solo_o2 = measure(rows_a, long_start, long_end, archived, cross_window=True).window(OPERATOR2, days_long_o2)
    solo_b = measure(rows_b, short_start, short_end, archived, cross_window=True).window(MACHINE, days_short_m1)
    assert solo_a["zero_capacity_reservation"] is True
    assert solo_a2["zero_capacity_reservation"] is False
    assert solo_o2["zero_capacity_reservation"] is None
    assert solo_b["zero_capacity_reservation"] is True

    shared_budget = OccupancyBudget()
    idx_a = measure(rows_a, long_start, long_end, archived, cross_window=True, budget=shared_budget)
    idx_b = measure(rows_b, short_start, short_end, archived, cross_window=True, budget=shared_budget)
    merged_a, merged_a2, merged_o2, merged_b = resource_streaming.measure_streamed(
        [
            (idx_a, MACHINE, idx_a.window_needs(days_long_m1), days_long_m1),
            (idx_a, MACHINE2, idx_a.window_needs(days_long_m2), days_long_m2),
            (idx_a, OPERATOR2, idx_a.window_needs(days_long_o2), days_long_o2),
            (idx_b, MACHINE, idx_b.window_needs(days_short_m1), days_short_m1),
        ],
        ResourceTaskIndex.window,
    )
    assert merged_a == solo_a
    assert merged_a2 == solo_a2
    assert merged_o2 == solo_o2
    assert merged_b == solo_b

    # Case B: two normal 7-day windows separated across the calendar with short 18h/9h boundary-crossing operations
    # whose combined horizon spans >3661 policy days -> must split cleanly into separate frames and match solo.
    far_base = base + timedelta(days=3664)
    far_start, far_end = far_base.isoformat(), (far_base + timedelta(days=7)).isoformat()
    days_far_m1 = resource_calendar(archived, MACHINE, far_start, far_end)
    rows_left = [
        task("l-m1", "op:lm1", (base - timedelta(hours=6)).isoformat(), (base + timedelta(hours=12)).isoformat()),
    ]
    rows_right = [
        task(
            "r-m1",
            "op:rm1",
            (far_base + timedelta(days=7) - timedelta(hours=4)).isoformat(),
            (far_base + timedelta(days=7) + timedelta(hours=5)).isoformat(),
        ),
    ]
    solo_left = measure(rows_left, short_start, short_end, archived, cross_window=True).window(MACHINE, days_short_m1)
    solo_right = measure(rows_right, far_start, far_end, archived, cross_window=True).window(MACHINE, days_far_m1)
    idx_left = measure(rows_left, short_start, short_end, archived, cross_window=True, budget=shared_budget)
    idx_right = measure(rows_right, far_start, far_end, archived, cross_window=True, budget=shared_budget)
    merged_left, merged_right = resource_streaming.measure_streamed(
        [
            (idx_left, MACHINE, idx_left.window_needs(days_short_m1), days_short_m1),
            (idx_right, MACHINE, idx_right.window_needs(days_far_m1), days_far_m1),
        ],
        ResourceTaskIndex.window,
    )
    assert merged_left == solo_left
    assert merged_right == solo_right


def test_randomized_valid_domain_differential_against_fraction_oracle():
    """Randomized valid-domain differential check over multi-day mixed calendars, actual/planned spans, and thresholds."""
    rng = random.Random(20261219)
    base = datetime(2026, 9, 1)
    start_dt, end_dt = base, base + timedelta(days=7)
    start, end = start_dt.isoformat(), end_dt.isoformat()
    thresholds = (0.5, 0.7, 0.8, 0.9, 0.95)
    shift_choices = (
        [],
        [("08:00", "14:00")],
        [("08:00", "16:00")],
        [("08:00", "12:00"), ("13:00", "17:00")],
        [("22:00", "02:00")],
    )
    checked = 0
    for trial in range(15):
        m_days = {}
        o_days = {}
        for d in range(7):
            day_str = (base + timedelta(days=d)).date().isoformat()
            m_days[day_str] = rng.choice(shift_choices)
            if rng.random() < 0.7:
                o_days[day_str] = rng.choice(shift_choices)
        archived = saved_calendar(machine_days=m_days, operator_days=o_days)
        rows = []
        actual_refs = set()
        for t_idx in range(rng.randint(0, 8)):
            day_off = rng.randint(0, 6)
            sh = rng.randint(0, 21)
            sm = rng.choice((0, 12, 24, 30, 48))
            dur_min = rng.choice((15, 36, 60, 120, 288, 384))
            t_start = base + timedelta(days=day_off, hours=sh, minutes=sm)
            t_end = t_start + timedelta(minutes=dur_min)
            row_ref = f"r-{trial}-{t_idx}"
            op_ref = f"op-{rng.randint(0, 3)}"
            is_actual = rng.random() < 0.3
            seg_idx = 0 if is_actual else None
            if is_actual:
                actual_refs.add((row_ref, seg_idx))
            rows.append(task(row_ref, op_ref, t_start.isoformat(), t_end.isoformat(), segment_index=seg_idx))
        work_available = rng.random() < 0.85
        idx = measure(
            rows if work_available else [],
            start,
            end,
            archived,
            cross_window=True,
            work_available=work_available,
            actual_occupancy_refs=frozenset(actual_refs) if work_available else frozenset(),
        )
        for resource in (MACHINE, OPERATOR):
            days = resource_calendar(archived, resource, start, end)
            threshold = rng.choice(thresholds)
            full_win = idx.window(resource, days, threshold=threshold)
            cohort_win = idx.cohort_window(resource, days, threshold=threshold)
            daily_cells = idx._daily_cells(resource, days, idx.low, idx.high)
            ref_stats, ref_summary = _old_fraction_window_statistics(daily_cells, work_available, threshold)
            got_stats, got_summary = window_statistics(daily_cells, work_available, threshold)
            assert got_stats == ref_stats
            assert got_summary == ref_summary
            assert window_cohort_statistics(daily_cells, work_available, threshold) == (
                ref_stats["high_pressure"],
                ref_stats["known_peak_utilization"],
                ref_stats["peak_utilization"],
            )
            assert resource_summary(
                [cohort_win], kind=resource["kind"], work_available=work_available
            ) == resource_summary([full_win], kind=resource["kind"], work_available=work_available)
            checked += 1
    assert checked == 30
