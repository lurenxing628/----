"""Shared resource facts distinguish independent demand and missing evidence."""

import pytest

from core.services.capacity import plan_calendar_intervals
from core.services.capacity.plan_calendar_intervals import IntervalIndex, instant
from core.services.capacity.resource_utilization_metrics import ResourceUtilizationMetrics
from core.services.workbench.facts import resource_projection
from core.services.workbench.facts.resource_calendar import ResourceCalendar
from core.services.workbench.facts.resource_pressure import DEFAULT_PRESSURE_THRESHOLD
from core.services.workbench.facts.resource_projection import (
    ResourceTaskIndex,
    calendar_period_bounds,
    resource_cohort,
    resource_summary,
)

MACHINE = {"ref": "m:lathe", "kind": "machine", "label": "归档设备"}
OPERATOR = {"ref": "o:worker", "kind": "operator", "label": "归档人员"}
DAY = "2026-09-09"


def at(hour, day=DAY):
    return day + "T" + hour


def task(row, operation, start, end, **values):
    """One resource occupancy row (``resource_intervals``): a whole arranged row unless ``segment_index`` is given."""
    return {"row_ref": row, "segment_index": None, "operation_ref": operation, "batch_ref": "b:one",
            "batch_label": "批次", "process_label": operation, "source": "internal", "machine": MACHINE,
            "operator": OPERATOR, "start": start, "end": end, "locked": False, **values}


def day_calendar(start, end, windows, *, state="available"):
    """One natural day of a resource's saved calendar, as ``ArchivedCalendar.iter_resources`` projects it."""
    low_dt, high_dt = instant(start), instant(end)
    return {"date": low_dt.date().isoformat(), "start": low_dt, "end": high_dt, "state": state, "issues": [] if state == "available" else [
        {"code": "calendar_unavailable", "message": "保存班表缺项。"}],
            "windows": [{"start": instant(low), "end": instant(high), "policy_date": instant(low).date().isoformat(),
                         "allow_normal": True, "allow_urgent": False}
                        for low, high in windows] if state == "available" else None}


def calendar(*days):
    """The index window's natural days normalized once, as every production caller hands them over."""
    return ResourceCalendar(list(days))


def period_cells(index, resource, saved, grain, threshold=DEFAULT_PRESSURE_THRESHOLD):
    """Every period's value cell over the index window, bucket by bucket as a decision read takes them."""
    return [index.period_cell(resource, saved, bound, grain=grain, threshold=threshold)
            for bound in calendar_period_bounds(saved, index.low, index.high, grain, start=None, end=None)]


def task_interval_map(tasks):
    return {(row["row_ref"], row["segment_index"]): (instant(row["start"]), instant(row["end"])) for row in tasks}


def test_operation_segments_merge_before_independent_demand_and_conflict_sweep(monkeypatch):
    start, end = at("08:00:00"), at("11:00:00")
    rows = [task("a1", "op:a", start, at("10:00:00")), task("a2", "op:a", at("09:00:00"), end),
            task("b", "op:b", at("09:00:00"), at("10:00:00")),
            task("c", "op:c", at("09:00:00"), at("10:00:00"))]
    saved = calendar(day_calendar(start, end, [(start, end)]))
    parsed = task_interval_map(rows)
    normalized_inputs, original_union = [], plan_calendar_intervals.union

    def record_raw_union(values):
        values = list(values)
        normalized_inputs.append(values)
        return original_union(values)

    with monkeypatch.context() as scoped:
        assert resource_cohort([rows], task_intervals=[parsed]) == [MACHINE, OPERATOR]
        index = ResourceTaskIndex(rows, instant(start), instant(end), task_intervals=parsed)
        scoped.setattr(plan_calendar_intervals, "union", record_raw_union)
        window = index.window(MACHINE, saved)
    # Internal normalized calendar and occupancy results construct indexes directly.
    assert normalized_inputs == []
    assert window["occupied_hours"] == 3
    assert window["summed_load_hours"] == 5
    assert window["overlap_hours"] == window["span_overlap_hours"] == 2
    assert window["overlap_span_hours"] == 1
    assert window["demand_ratio"] == pytest.approx(5 / 3)
    assert window["task_count"] == 4 and window["operation_count"] == 3
    assert all(intervals._tree is None for intervals in index._resources.values())
    assert index.segments(MACHINE) == [{"start": start, "end": at("09:00:00"), "concurrent_operations": 1},
                                       {"start": at("09:00:00"), "end": at("10:00:00"), "concurrent_operations": 3},
                                       {"start": at("10:00:00"), "end": end, "concurrent_operations": 1}]
    day, = index.day_cells(MACHINE, saved)
    assert day["operation_count"] == 3
    day_bound, = calendar_period_bounds(saved, index.low, index.high, "day", start=None, end=None)
    day_details, conflict_spans = index.period_details(MACHINE, saved, day_bound)
    assert day_details["conflicts"] == [{"start": at("09:00:00"), "end": at("10:00:00"),
                                         "operation_refs": ["op:a", "op:b", "op:c"], "row_refs": ["a1", "a2", "b", "c"]}]
    assert [(low, high) for low, high, _operations, _rows in conflict_spans] == [(instant(at("09:00:00")), instant(at("10:00:00")))]
    # Two disjoint segments of one operation within a day still count once.
    split_rows = [task("s1", "op:a", start, at("09:00:00")), task("s2", "op:a", at("10:00:00"), end)]
    split = ResourceTaskIndex(split_rows, instant(start), instant(end), task_intervals=task_interval_map(split_rows))
    assert split.day_cells(MACHINE, saved)[0]["operation_count"] == 1
    # Multiplicity changes leave adjacent overlap pieces; their span stays one union.
    varied = ResourceUtilizationMetrics.from_normalized_availability(
        [(instant(start), instant(at("12:00:00"))), (instant(at("09:00:00")), instant(end)),
         (instant(at("10:00:00")), instant(at("13:00:00"))), (instant(at("09:00:00")), instant(at("09:00:00")))],
        IntervalIndex([(instant(at("12:00:00")), instant(at("13:00:00"))), (instant(start), instant(at("10:00:00"))),
                       (instant(at("09:00:00")), instant(at("12:00:00"))), (instant(start), instant(start))]).intervals)
    assert varied.span_overlap.intervals == [(instant(at("09:00:00")), instant(at("12:00:00")))]
    value = varied.window(instant(start), instant(at("13:00:00")))
    assert value["available_hours"] == value["occupied_hours"] == value["span_occupied_hours"] == 5
    assert value["summed_load_hours"] == 9 and value["overlap_hours"] == 4 and value["span_overlap_hours"] == 3


def test_normalized_interval_index_reuses_union_and_preserves_half_open_finish_boundaries(monkeypatch):
    first, boundary, second, last = (instant(at(hour)) for hour in ("08:00:00", "09:00:00", "10:00:00", "11:00:00"))
    raw = IntervalIndex([(second, last), (first, boundary), (boundary, boundary)])

    def unexpected_union(_values):
        pytest.fail("规范化区间直接建索引，应复用原合并结果。")

    monkeypatch.setattr(plan_calendar_intervals, "union", unexpected_union)
    normalized = IntervalIndex.from_normalized(raw.intervals)
    assert normalized.intervals == raw.intervals and normalized.prefix == raw.prefix
    assert normalized.hours_between(first, last) == 2
    assert normalized.hours_between(boundary, second) == normalized.hours_between(boundary, boundary) == 0
    assert [normalized.contains(at) for at in (first, boundary, second, last)] == [True, False, True, False]
    assert [normalized.contains(at, ending=True) for at in (first, boundary, second, last)] == [False, True, False, True]
    normalized_usage = ResourceUtilizationMetrics.from_normalized_availability([(first, last)], raw.intervals).window(first, last)
    assert normalized_usage["available_hours"] == normalized_usage["occupied_hours"] == 2
    assert normalized_usage["outside_calendar_hours"] == 1
    unknown_usage = ResourceUtilizationMetrics.from_normalized_availability([(first, last)], None).window(first, last)
    assert unknown_usage["available_hours"] is None and unknown_usage["reason"] == "calendar_unavailable"

    from bisect import bisect_right
    from datetime import timedelta

    from core.services.capacity.plan_calendar_intervals import HOUR_MICROSECONDS, interval_microseconds
    from core.services.capacity.resource_utilization_metrics import METRIC_VERSION, _WeightedIndex

    def original_before(index, point):
        position = bisect_right(index.starts, point) - 1
        if position < 0:
            return 0
        row = (index.rows if isinstance(index, _WeightedIndex) else index.intervals)[position]
        microseconds = interval_microseconds(row[0], min(point, row[1]))
        return index.prefix[position] + (microseconds * row[2] if len(row) == 3 else microseconds)

    fractional = [(first + timedelta(microseconds=17), boundary + timedelta(microseconds=31)),
                  (second + timedelta(microseconds=41), last + timedelta(microseconds=59))]
    points = [first, fractional[0][0], first + timedelta(minutes=30), fractional[0][1],
              boundary + timedelta(minutes=30), fractional[1][0], fractional[1][1], last + timedelta(seconds=1)]
    indexes = [IntervalIndex.from_normalized([]), _WeightedIndex([]), IntervalIndex.from_normalized(fractional),
               _WeightedIndex([(low, high, count) for (low, high), count in zip(fractional, (3, 2))])]
    for index in indexes:
        assert all(isinstance(value, int) for value in index.prefix)
        for point in points:
            assert index._before(point) == original_before(index, point)
            assert index.hours_between(point, point) == 0
        for low, high in ((first, points[-1]), (fractional[0][1], fractional[1][0]), (points[2], points[6])):
            assert index.hours_between(low, high) == (original_before(index, high) - original_before(index, low)) / HOUR_MICROSECONDS

    usage = ResourceUtilizationMetrics.from_normalized_availability(
        [(fractional[0][0], fractional[1][1]), (points[2], fractional[0][1])], fractional)
    unrounded = usage.window(first, points[-1], precision=None)
    with monkeypatch.context() as scoped:
        scoped.setattr(IntervalIndex, "_before", original_before)
        scoped.setattr(_WeightedIndex, "_before", original_before)
        assert unrounded == usage.window(first, points[-1], precision=None)
    metadata = {"metric_version": METRIC_VERSION, "source": "planned", "reason": None}
    fields = {"available_hours", "occupied_hours", "summed_load_hours", "overlap_hours", "outside_calendar_hours",
              "utilization_ratio", "span_occupied_hours", "span_summed_hours", "span_overlap_hours"}
    assert set(unrounded) == fields | set(metadata)
    assert {key: unrounded[key] for key in metadata} == metadata
    for precision in (0, 3, 6):
        expected = {key: round(unrounded[key], precision) if unrounded[key] is not None else None for key in fields}
        assert usage.window(first, points[-1], precision=precision) == {**expected, **metadata}
    assert usage.window(first, points[-1]) == usage.window(first, points[-1], precision=6)
    unrounded["occupied_hours"] = -1
    assert usage.window(first, points[-1], precision=None)["occupied_hours"] != -1
    zero = ResourceUtilizationMetrics.from_normalized_availability([], []).window(first, first, precision=None)
    assert zero["reason"] == "zero_available_capacity" and zero["utilization_ratio"] is None
    assert all(zero[key] == 0 for key in fields - {"utilization_ratio"})

    ordered_points = [points[0], points[0], *points[1:4], points[3], *points[4:], points[-1]]
    for index in indexes:
        assert list(index.prefix_values_at_sorted([])) == []
        assert list(index.prefix_values_at_sorted(iter(ordered_points))) == [index._before(point) for point in ordered_points]
    usages = [usage, ResourceUtilizationMetrics.from_normalized_availability(usage.span.intervals, None),
              ResourceUtilizationMetrics.from_normalized_availability(usage.span.intervals, []),
              ResourceUtilizationMetrics.from_normalized_availability([], fractional)]
    for calculator in usages:
        assert list(calculator.windows_at_boundaries([])) == []
        assert list(calculator.windows_at_boundaries([first])) == []
        for precision in (None, 6):
            actual = list(calculator.windows_at_boundaries(iter(ordered_points), precision=precision))
            expected = [calculator.window(low, high, precision=precision) for low, high in zip(ordered_points, ordered_points[1:])]
            assert actual == expected and len(actual) == len(ordered_points) - 1
        assert list(calculator.windows_at_boundaries(ordered_points, precision=6)) == [
            calculator.window(low, high) for low, high in zip(ordered_points, ordered_points[1:])]

    consumed = []

    def observed_boundaries():
        for point in ordered_points:
            consumed.append(point)
            yield point

    stream = usage.windows_at_boundaries(observed_boundaries())
    assert consumed == []
    assert next(stream) == usage.window(ordered_points[0], ordered_points[1], precision=None)
    assert consumed == ordered_points[:2]
    remaining = list(stream)
    assert remaining == [usage.window(low, high, precision=None) for low, high in zip(ordered_points[1:], ordered_points[2:])]
    assert len({id(result) for result in remaining}) == len(remaining)


def test_partial_calendar_preserves_known_subtotals_and_does_not_label_unknown_day_outside():
    from core.services.workbench.run.decision_resource_engine import _period_summary

    start, midnight, end = at("23:00:00"), at("00:00:00", "2026-09-10"), at("02:00:00", "2026-09-10")
    rows = [task("a", "op:a", start, end), task("right", "op:right", end, at("03:00:00", "2026-09-10"))]
    saved = calendar(day_calendar(start, midnight, [(start, midnight)]), day_calendar(midnight, end, [], state="unavailable"))
    index = ResourceTaskIndex(rows, instant(start), instant(end), task_intervals=task_interval_map(rows))
    whole = index.window(MACHINE, saved)
    assert whole["state"] == "partial" and whole["unknown_days"] == 1
    assert whole["available_hours"] is whole["occupied_hours"] is whole["outside_calendar_hours"] is None
    assert whole["known_available_hours"] == whole["known_occupied_hours"] == 1
    assert whole["known_outside_calendar_hours"] == 0
    assert whole["span_occupied_hours"] == whole["span_summed_hours"] == 3
    assert whole["high_pressure"] is True and whole["known_peak_utilization"] == 1
    assert whole["peak_utilization"] is None
    assert whole["zero_capacity_task"] is None
    measurement = index._measurement(MACHINE, saved, retain_statistics_values=index.retain_statistics_values)
    point = instant(midnight)
    zero_days = measurement.calendar.days_in(point, point)
    assert zero_days == [day._replace(low=point, high=point) for day in measurement.days]
    assert [day.available for day in zero_days] == [True, False]
    zero = measurement.cell(point, point, zero_days)
    assert zero["calendar_state"] == "partial" and zero["unknown_days"] == 1
    assert zero["available_hours"] is None and zero["known_available_hours"] == 0
    zero_index = ResourceTaskIndex(rows, point, point, task_intervals=task_interval_map(rows))
    zero_index.window(MACHINE, measurement.calendar)
    assert zero_index.day_filter_summary(MACHINE, measurement.calendar, threshold=DEFAULT_PRESSURE_THRESHOLD) is None
    assert measurement.calendar.days_in(instant(at("23:30:00")), point) == [
        measurement.days[0]._replace(low=instant(at("23:30:00")))]
    assert measurement.calendar.days_in(point, instant(at("01:00:00", "2026-09-10"))) == [
        measurement.days[1]._replace(high=instant(at("01:00:00", "2026-09-10")))]
    # A sub-window's period is selected the way the decision engine selects it (``calendar_period_bounds``).
    selected_bound, = calendar_period_bounds(saved, index.low, index.high, "day", start=point, end=instant(end))
    selected = index.period_cell(MACHINE, saved, selected_bound, grain="day", threshold=DEFAULT_PRESSURE_THRESHOLD)
    selected_details, _spans = index.period_details(MACHINE, saved, selected_bound)
    assert selected["span_occupied_hours"] == 2
    assert selected["outside_calendar_hours"] is selected["known_outside_calendar_hours"] is None
    assert selected["zero_capacity_task"] is None
    assert [row["row_ref"] for row in selected_details["tasks"]] == ["a"]
    assert selected_details["contribution_operation_count"] is selected_details["known_contribution_operation_count"] is None
    confirmed_zero = calendar(day_calendar(start, midnight, []), day_calendar(midnight, end, [], state="unavailable"))
    value = index.window(MACHINE, confirmed_zero)
    assert value["zero_capacity_task"] is None
    assert value["zero_capacity_reason"]["code"] == "actual_work_fragments_not_recorded"
    # Known minutes share one interval total; an unknown third day stays unknown.
    monday, tuesday, wednesday, thursday = "2026-09-07", "2026-09-08", "2026-09-09", "2026-09-10"
    first, last = at("00:00:00", monday), at("00:00:00", thursday)
    minute_rows = [task("six", "op:six", at("08:00:00", monday), at("08:06:00", monday)),
                   task("forty-two", "op:forty-two", at("08:00:00", tuesday), at("08:42:00", tuesday))]
    minute_calendar = calendar(
        day_calendar(first, at("00:00:00", tuesday), [(minute_rows[0]["start"], minute_rows[0]["end"])]),
        day_calendar(at("00:00:00", tuesday), at("00:00:00", wednesday), [(minute_rows[1]["start"], minute_rows[1]["end"])]),
        day_calendar(at("00:00:00", wednesday), last, [], state="unavailable"))
    minute_index = ResourceTaskIndex(minute_rows, instant(first), instant(last), task_intervals=task_interval_map(minute_rows))
    minute_window = minute_index.window(MACHINE, minute_calendar)
    minute_filter = minute_index.day_filter_summary(MACHINE, minute_calendar, threshold=DEFAULT_PRESSURE_THRESHOLD)
    assert minute_filter is not None
    assert minute_filter == _period_summary(minute_index.period_facts(MACHINE, minute_calendar, threshold=DEFAULT_PRESSURE_THRESHOLD,
                                                                      grain="day", start=instant(first), end=instant(last)),
                                           minute_window["daily_peak_utilization"])
    assert minute_window["conflict"] is None and minute_filter["conflict"] is False
    assert minute_filter["unknown_period_count"] == 1 and minute_filter["state"] == "partial"
    for fact in (minute_window, resource_summary([minute_window], kind="machine")):
        assert fact["state"] == "partial"
        assert fact["available_hours"] is fact["occupied_hours"] is fact["outside_calendar_hours"] is None
        assert fact["known_available_hours"] == fact["known_occupied_hours"] == 0.8
        assert fact["known_outside_calendar_hours"] == 0
    transient_minutes = ResourceTaskIndex(
        minute_rows, instant(first), instant(last), task_intervals=task_interval_map(minute_rows), retain_statistics_values=False
    )
    assert transient_minutes.window(MACHINE, minute_calendar) == minute_window
    assert transient_minutes.day_filter_summary(MACHINE, minute_calendar, threshold=DEFAULT_PRESSURE_THRESHOLD) == minute_filter
    transient_measurement = transient_minutes._measurement(
        MACHINE, minute_calendar, retain_statistics_values=transient_minutes.retain_statistics_values)
    assert len(transient_measurement._value_cache) == 1


def test_known_zero_capacity_external_and_point_tasks_use_saved_assignments():
    start, end = at("08:00:00"), at("10:00:00")
    point_machine = {**MACHINE, "ref": "m:point"}
    external_machine = {**MACHINE, "ref": "m:external"}
    rows = [task("a", "op:a", start, end, source=None),
            task("point", "op:p", start, start, machine=point_machine, event_kind="point", occupies_resources=False),
            task("external", "op:e", start, end, source="external", machine=external_machine)]
    parsed = task_interval_map(rows)
    assert resource_cohort([rows], task_intervals=[parsed]) == [MACHINE, OPERATOR]
    index = ResourceTaskIndex(rows, instant(start), instant(end), task_intervals=parsed)
    zero = index.window(MACHINE, calendar(day_calendar(start, end, [])))
    assert zero["available_hours"] == zero["occupied_hours"] == zero["summed_load_hours"] == 0
    assert zero["span_occupied_hours"] == zero["outside_calendar_hours"] == 2
    assert zero["zero_capacity_task"] is None and zero["utilization_ratio"] is None
    assert zero["calendar_state"] == "complete" and zero["actual_work_state"] == "not_recorded"
    assert zero["zero_capacity_reason"]["code"] == "actual_work_fragments_not_recorded"
    assert zero["task_count"] == zero["operation_count"] == 1


def test_occupancy_identity_reads_only_kind_and_ref():
    """A source that keeps no resource names (a trial's occupancy rows) still forms its cohort and measures it."""
    start, end = at("08:00:00"), at("10:00:00")
    rows = [task("a", "op:a", start, end, machine={"ref": MACHINE["ref"]}, operator={"ref": OPERATOR["ref"]})]
    parsed = task_interval_map(rows)
    cohort = resource_cohort([rows], task_intervals=[parsed])
    assert cohort == [{"ref": MACHINE["ref"], "kind": "machine"}, {"ref": OPERATOR["ref"], "kind": "operator"}]
    index = ResourceTaskIndex(rows, instant(start), instant(end), task_intervals=parsed)
    saved = calendar(day_calendar(start, end, [(start, end)]))
    window = index.window(cohort[0], saved)
    assert (window["resource_ref"], window["resource_kind"], window["occupied_hours"]) == (MACHINE["ref"], "machine", 2)
    assert "label" not in window and "label" not in index.day_cells(cohort[0], saved)[0]


def test_absent_arrangements_keep_capacity_and_idle_semantics_independent():
    start, end = at("08:00:00"), at("10:00:00")
    saved = calendar(day_calendar(start, end, [(start, end)]))
    absent_index = ResourceTaskIndex(
        [], instant(start), instant(end), work_available=False, task_intervals=task_interval_map([])
    )
    absent = absent_index.window(MACHINE, saved)
    assert absent["available_hours"] == 2
    assert absent["occupied_hours"] is absent["known_occupied_hours"] is absent["task_count"] is None
    assert absent["issues"][0]["code"] == "arrangements_unavailable"
    # A detail read of a side without saved arrangements lists none and leaves its contributions unknown, not zero.
    absent_day, = calendar_period_bounds(saved, absent_index.low, absent_index.high, "day", start=None, end=None)
    absent_details, absent_spans = absent_index.period_details(MACHINE, saved, absent_day)
    assert absent_details["tasks"] == absent_details["conflicts"] == absent_details["reservations"] == absent_spans == []
    assert absent_details["contribution_operation_count"] is absent_details["known_contribution_operation_count"] is None
    absent_zero = ResourceTaskIndex(
        [], instant(start), instant(end), work_available=False, task_intervals=task_interval_map([])
    ).window(MACHINE, calendar(day_calendar(start, end, [])))
    assert absent_zero["zero_capacity_task"] is None
    idle = ResourceTaskIndex([], instant(start), instant(end), task_intervals=task_interval_map([])).window(MACHINE, saved)
    assert idle["state"] == "complete" and idle["occupied_hours"] == idle["utilization_ratio"] == 0
    assert idle["high_pressure"] is idle["zero_capacity_task"] is idle["conflict"] is False
    idle_unknown = ResourceTaskIndex(
        [], instant(start), instant(end), task_intervals=task_interval_map([])
    ).window(MACHINE, calendar(day_calendar(start, end, [], state="unavailable")))
    assert idle_unknown["zero_capacity_task"] is False
    clipped_rows = [task("clipped", "op:clipped", at("07:00:00"), at("09:00:00"))]
    zero_index = ResourceTaskIndex(clipped_rows, instant(start), instant(start), task_intervals=task_interval_map(clipped_rows))
    zero_calendar = calendar(day_calendar(start, start, [], state="unavailable"))
    zero_week, = period_cells(zero_index, MACHINE, zero_calendar, "week")
    assert zero_week["task_count"] == zero_week["operation_count"] == 1
    assert zero_week["conflict"] is None
    assert zero_week["high_pressure"] is zero_week["zero_capacity_task"] is False
    zero_fact = zero_index.period_facts(MACHINE, zero_calendar, threshold=DEFAULT_PRESSURE_THRESHOLD, grain="week",
                                        start=instant(start), end=instant(start))[0]
    assert {field: zero_week[field] for field in zero_fact} == zero_fact
    assert zero_index.day_filter_summary(MACHINE, zero_calendar, threshold=DEFAULT_PRESSURE_THRESHOLD) is None
    transient_zero = ResourceTaskIndex(
        clipped_rows, instant(start), instant(start), task_intervals=task_interval_map(clipped_rows), retain_statistics_values=False
    )
    assert period_cells(transient_zero, MACHINE, zero_calendar, "week") == [zero_week]
    transient_zero_values = transient_zero._measurement(
        MACHINE, zero_calendar, retain_statistics_values=transient_zero.retain_statistics_values)._value_cache
    assert transient_zero_values == zero_index._measurement(
        MACHINE, zero_calendar, retain_statistics_values=zero_index.retain_statistics_values)._value_cache
    lost_rows = [task("lost", "op:lost", start, end, machine=None)]
    missing_identity = ResourceTaskIndex(lost_rows, instant(start), instant(end), task_intervals=task_interval_map(lost_rows))
    assert missing_identity.identity_issues == [{"code": "resource_identity_unknown",
                                               "message": "保存任务缺少永久资源身份，资源汇总保留覆盖缺口。",
                                               "field": "machine", "kind": "machine"}]


def test_resource_grains_keep_actual_work_windows_weekly_weights_and_rest_span_evidence(monkeypatch):
    from core.services.workbench.facts.resource_pressure import pressure_from_index
    from core.services.workbench.run.decision_resource_engine import _period_summary

    monday, tuesday, wednesday = "2026-09-07", "2026-09-08", "2026-09-09"
    start, boundary, end = at("00:00:00", monday), at("00:00:00", tuesday), at("00:00:00", wednesday)
    rows = [task("day", "op:day", at("08:00:00", monday), boundary),
            task("retained", "op:retained", at("16:00:00", monday), at("08:00:00", tuesday), locked=True),
            task("short", "op:short", at("09:00:00", tuesday), at("10:00:00", tuesday))]
    saved = [day_calendar(start, boundary, [(at("08:00:00", monday), at("16:00:00", monday))]),
             day_calendar(boundary, end, [(at("08:00:00", tuesday), at("10:00:00", tuesday))])]
    index = ResourceTaskIndex(rows, instant(start), instant(end), task_intervals=task_interval_map(rows))
    calendar_reads, measurement_reads, value_reads = [], [], []
    prepared_reads = []
    original_calendar = ResourceCalendar.__init__
    original_measurement = resource_projection._ResourceMeasurement.__init__
    original_values = resource_projection._ResourceMeasurement._values

    def record_calendar(value, day_rows):
        calendar_reads.append(day_rows)
        original_calendar(value, day_rows)

    def record_measurement(measurement, resource, *args, **values):
        measurement_reads.append((resource["ref"], id(measurement)))
        original_measurement(measurement, resource, *args, **values)

    def record_values(measurement, low, high, calendar_days, *, potential_work=None, prepared=None):
        if prepared is not None:
            prepared_reads.append((low, high))
        value = original_values(measurement, low, high, calendar_days, potential_work=potential_work, prepared=prepared)
        effective = (value.raw["span_occupied_hours"] > 0 or not measurement.work_available
                     if potential_work is None else potential_work)
        value_reads.append((id(measurement), measurement.resource["kind"], measurement.resource["ref"], low, high,
                            tuple((day.date, day.low, day.high, day.available) for day in calendar_days), effective))
        return value

    monkeypatch.setattr(ResourceCalendar, "__init__", record_calendar)
    monkeypatch.setattr(resource_projection._ResourceMeasurement, "__init__", record_measurement)
    monkeypatch.setattr(resource_projection._ResourceMeasurement, "_values", record_values)
    normalized = ResourceCalendar(saved)
    window = index.window(MACHINE, normalized, threshold=0.95)
    window_reads = list(value_reads)
    assert len(window_reads) == 3
    assert prepared_reads == [(instant(start), instant(boundary)), (instant(boundary), instant(end))]
    day_facts = index.period_facts(MACHINE, normalized, threshold=0.95, grain="day", start=instant(start), end=instant(end))
    days = period_cells(index, MACHINE, normalized, "day", threshold=0.95)
    assert index.day_filter_summary(MACHINE, normalized, threshold=0.95) == _period_summary(day_facts, window["daily_peak_utilization"])
    assert "day_filter_summary" not in window
    assert [{field: row[field] for field in fact} for row, fact in zip(days, day_facts)] == day_facts
    assert value_reads == window_reads
    measurement = index._measurement(MACHINE, normalized, retain_statistics_values=index.retain_statistics_values)
    for day in measurement.days:
        cached = measurement.values(day.low, day.high, [day])
        assert cached == original_values(measurement, day.low, day.high, [day])
    assert [row["utilization_ratio"] for row in days] == [1, 0.5]
    assert window["available_hours"] == sum(row["available_hours"] for row in days) == 10
    assert window["occupied_hours"] == sum(row["occupied_hours"] for row in days) == 9
    assert window["daily_peak_utilization"] == max(row["daily_peak_utilization"] for row in day_facts) == 1
    assert days[0]["calendar_state"] == "complete" and days[0]["available_hours"] == 8
    assert days[0]["zero_capacity_task"] is None
    assert days[0]["zero_capacity_reason"]["code"] == "actual_work_fragments_not_recorded"
    week_bound, = calendar_period_bounds(normalized, index.low, index.high, "week", start=None, end=None)
    week = index.period_cell(MACHINE, normalized, week_bound, grain="week", threshold=0.95)
    week_details = index.period_details(MACHINE, normalized, week_bound)
    assert week["available_hours"] == 10 and week["occupied_hours"] == 9
    assert week["utilization_ratio"] == pytest.approx(0.9)
    assert week["daily_peak_utilization"] == 1 and week["high_pressure_period_count"] == 1
    assert [row["date"] for row in week["high_pressure_periods"]] == [monday]
    assert week["conflict"] is False and week["overlap_span_hours"] == 8
    assert week["zero_capacity_task"] is None and week["zero_capacity_reason"]["code"] == "actual_work_fragments_not_recorded"
    week_tasks = week_details[0]["tasks"]
    assert len(week_tasks) == len({row["row_ref"] for row in week_tasks}) == 2
    assert [row["occupied_hours"] for row in week_tasks] == [8, 1]
    shifts = period_cells(index, MACHINE, normalized, "shift", threshold=0.95)
    assert [(row["start"], row["end"]) for row in shifts] == [
        (at("08:00:00", monday), at("16:00:00", monday)), (at("08:00:00", tuesday), at("10:00:00", tuesday))]
    hours = period_cells(index, MACHINE, normalized, "hour", threshold=0.95)
    active = next(row for row in hours if row["start"] == at("08:00:00", monday))
    assert active["operation_count"] == 1 and active["occupied_hours"] == 1
    rest = next(row for row in hours if row["start"] == at("22:00:00", monday))
    rest_bound, = calendar_period_bounds(normalized, index.low, index.high, "hour",
                                         start=instant(rest["start"]), end=instant(rest["end"]))
    rest_details, _spans = index.period_details(MACHINE, normalized, rest_bound)
    assert rest["calendar_state"] == "complete" and rest["available_hours"] == rest["occupied_hours"] == 0
    assert rest["conflict"] is False and rest_details["conflicts"] == [] and rest_details["tasks"] == []
    assert rest["zero_capacity_task"] is None and rest["zero_capacity_reason"]["code"] == "actual_work_fragments_not_recorded"
    assert len(rest_details["reservation_overlaps"]) == 1 and len(rest_details["reservations"]) == 2
    assert rest["outside_calendar_hours"] == 1 and rest["outside_calendar_basis"] == "reservation_span_outside_work_calendar"
    assert all(row["metric_version"] == "decision-resource-v4" for row in hours)
    assert calendar_reads == [saved]
    assert len(measurement_reads) == 1 and measurement_reads[0][0] == MACHINE["ref"]
    assert len(value_reads) == len(set(value_reads))
    assert saved[0]["start"] == instant(start)
    assert index.retain_statistics_values is measurement.retain_statistics_values is True
    before_pressure = len(value_reads)
    default_window = index.window(MACHINE, normalized)
    assert default_window == {**window, "pressure_threshold": DEFAULT_PRESSURE_THRESHOLD}
    assert pressure_from_index(index, MACHINE, normalized)["window_metrics"] == default_window
    assert len(value_reads) == before_pressure
    transient = ResourceTaskIndex(rows, instant(start), instant(end), task_intervals=task_interval_map(rows),
                                  retain_statistics_values=False)
    assert transient.window(MACHINE, normalized, threshold=0.95) == window
    transient_measurement = transient._measurement(MACHINE, normalized, retain_statistics_values=transient.retain_statistics_values)
    assert transient_measurement.retain_statistics_values is False
    assert len(transient_measurement._value_cache) == 1
    assert transient.day_filter_summary(MACHINE, normalized, threshold=0.95) == index.day_filter_summary(MACHINE, normalized, threshold=0.95)
    first_day = calendar_period_bounds(normalized, index.low, index.high, "day", start=None, end=None)[0]
    assert transient.period_cell(MACHINE, normalized, first_day, grain="day", threshold=0.95) == days[0]
    assert transient.period_details(MACHINE, normalized, first_day) == index.period_details(MACHINE, normalized, first_day)
    assert len(transient_measurement._value_cache) == 2
    day = transient_measurement.days[0]
    retained = transient_measurement.values(day.low, day.high, [day])
    before_hit = len(value_reads)
    assert transient_measurement.values(day.low, day.high, [day], retain=False) is retained
    assert len(value_reads) == before_hit
    key = day.low, day.high, transient_measurement._day_key([day])
    variants = dict(transient_measurement._value_cache[key])
    transient_measurement.values(day.low, day.high, [day], potential_work=False, retain=False)
    assert transient_measurement._value_cache[key] == variants
    day = transient_measurement.days[1]
    transient_measurement.values(day.low, day.high, [day], retain=False)
    assert len(transient_measurement._value_cache) == 2
    assert transient.period_cell(MACHINE, normalized, week_bound, grain="week", threshold=0.95) == week
    assert transient.period_details(MACHINE, normalized, week_bound) == week_details


def test_selected_plan_conflict_segments_keep_night_reservations_and_three_operation_hours_distinct(monkeypatch):
    from types import SimpleNamespace

    from core.services.capacity.plan_calendar_intervals import instant
    from core.services.workbench.plan import occupancy
    from core.services.workbench.plan.occupancy import _resource_occupancy

    saved = {**day_calendar(at("00:00:00"), at("00:00:00", "2026-09-10"), [(at("08:00:00"), at("09:00:00"))]),
             "label": "归档设备", "basis": "global_calendar_machine_availability"}
    day = (instant(at("08:00:00")), instant(at("09:00:00")))
    solo = (instant(at("10:00:00")), instant(at("11:00:00")))
    night = (instant(at("22:00:00")), instant(at("23:00:00")))
    refs = {"machine": {"M1": SimpleNamespace(ref=MACHINE["ref"])}}
    op_task_refs = {"one": "t1", "two": "t2", "three": "t3"}
    op_order = {"one": 0, "two": 1, "three": 2}
    mixed, mixed_complete = _resource_occupancy(
        "machine", "M1", {ref: [day, night] for ref in ("one", "two", "three")}, {}, ["t1", "t2", "t3"],
        op_task_refs, op_order, saved, refs, "设备",
        include_segments=True,
    )
    assert mixed_complete is True
    assert mixed["overlap_hours"] == 2 and mixed["available_overlap_hours"] == 1
    assert mixed["has_overlap"] is True and mixed["capacity_insufficient"] is True
    assert mixed["conflict_segments"] == [
        {"start": at("08:00:00"), "end": at("09:00:00"), "concurrent_operations": 3, "task_refs": ["t1", "t2", "t3"]}
    ]
    assert mixed["task_refs"] == ["t1", "t2", "t3"]
    assert len(mixed["segments"]) == 2
    rest, rest_complete = _resource_occupancy(
        "machine", "M1", {"one": [night], "two": [night]}, {}, ["t1", "t2"],
        op_task_refs, op_order, saved, refs, "设备",
        include_segments=True,
    )
    assert rest_complete is True
    assert rest["overlap_hours"] == 1 and rest["available_overlap_hours"] == 0
    assert rest["has_overlap"] is False and rest["capacity_insufficient"] is False and rest["conflict_segments"] == []
    assert rest["outside_available_hours"] == 1 and rest["outside_calendar_basis"] == "reservation_span_outside_work_calendar"

    wired_points, original_wire = [], occupancy.wire

    def tracked_wire(value):
        wired_points.append(value)
        return original_wire(value)

    monkeypatch.setattr(occupancy, "wire", tracked_wire)
    summary_row, summary_complete = _resource_occupancy(
        "machine", "M1", {"one": [day, solo], "two": [day, night]}, {}, ["t1", "t2"],
        op_task_refs, op_order, saved, refs, "设备",
        include_segments=False,
    )
    assert summary_complete is False
    assert summary_row["segments"] == [{"start": at("08:00:00"), "end": at("09:00:00"), "concurrent_operations": 2}]
    assert summary_row["conflict_segments"] == [
        {"start": at("08:00:00"), "end": at("09:00:00"), "concurrent_operations": 2, "task_refs": ["t1", "t2"]}
    ]
    assert wired_points == [day[0], day[1], day[0], day[1]]


def test_multiday_prefix_accumulation_preserves_exact_in_calendar_and_zero_capacity_invariants():
    from datetime import datetime, timedelta

    base = datetime(2026, 10, 14)
    range_start = base.isoformat()
    range_end = (base + timedelta(days=12)).isoformat()
    # Day 0 has an early out-of-calendar piece and fractional durations so cumulative prefix baselines diverge.
    rows = [
        task("d0-outside", "op:d0-out", (base + timedelta(hours=6, microseconds=100_000)).isoformat(),
             (base + timedelta(hours=8, microseconds=100_000)).isoformat()),
        task("d0-inside", "op:d0-in", (base + timedelta(hours=8, microseconds=100_000)).isoformat(),
             (base + timedelta(hours=15, minutes=23, seconds=17, microseconds=300_000)).isoformat()),
    ]
    days_payload = [
        day_calendar(base.isoformat(), (base + timedelta(days=1)).isoformat(),
                     [((base + timedelta(hours=8)).isoformat(), (base + timedelta(hours=16)).isoformat())])
    ]
    # Days 1..9 have tasks 100% inside calendar windows with fractional durations that previously drifted by +-1..16 ULP.
    spans_sec = (11600.3, 13432.7, 9876.1, 14210.9, 10543.2, 12999.8, 8765.4, 15123.6, 11111.1)
    for offset, sec in enumerate(spans_sec, start=1):
        day_dt = base + timedelta(days=offset)
        next_dt = day_dt + timedelta(days=1)
        w1_start, w1_end = day_dt + timedelta(hours=8), day_dt + timedelta(hours=12)
        w2_start, w2_end = day_dt + timedelta(hours=13), day_dt + timedelta(hours=18)
        days_payload.append(day_calendar(
            day_dt.isoformat(), next_dt.isoformat(),
            [(w1_start.isoformat(), w1_end.isoformat()), (w2_start.isoformat(), w2_end.isoformat())],
        ))
        first_dur = timedelta(seconds=round(sec * 0.45, 6))
        second_dur = timedelta(seconds=round(sec * 0.55, 6))
        t1_start = w1_start + timedelta(microseconds=100_000)
        t2_start = w2_start + timedelta(microseconds=200_000)
        rows.append(task(f"d{offset}-1", f"op:d{offset}-1", t1_start.isoformat(), (t1_start + first_dur).isoformat()))
        rows.append(task(f"d{offset}-2", f"op:d{offset}-2", t2_start.isoformat(), (t2_start + second_dur).isoformat()))

    # Day 10: zero-capacity rest day with no tasks; Day 11: zero-capacity rest day with a 2h reservation span.
    day10, day11, day12 = base + timedelta(days=10), base + timedelta(days=11), base + timedelta(days=12)
    days_payload.append(day_calendar(day10.isoformat(), day11.isoformat(), []))
    days_payload.append(day_calendar(day11.isoformat(), day12.isoformat(), []))
    rows.append(task("d11-rest", "op:d11-rest", (day11 + timedelta(hours=9)).isoformat(), (day11 + timedelta(hours=11)).isoformat()))

    saved = calendar(*days_payload)
    index = ResourceTaskIndex(rows, instant(range_start), instant(range_end), task_intervals=task_interval_map(rows))
    whole, day_rows = index.window_with_days(MACHINE, saved)
    shift_rows = period_cells(index, MACHINE, saved, "shift")
    week_rows = period_cells(index, MACHINE, saved, "week")

    for day_row in day_rows[1:10]:
        assert day_row["outside_calendar_hours"] == 0.0
        assert day_row["known_outside_calendar_hours"] == 0.0
        assert day_row["overlap_hours"] == 0.0
        assert day_row["known_overlap_hours"] == 0.0
        assert day_row["span_overlap_hours"] == 0.0
        assert day_row["known_span_overlap_hours"] == 0.0
        assert day_row["zero_capacity_task"] is False

    for shift_row in shift_rows[1:-1]:
        assert shift_row["outside_calendar_hours"] == 0.0
        assert shift_row["known_outside_calendar_hours"] == 0.0
        assert shift_row["overlap_hours"] == 0.0
        assert shift_row["known_overlap_hours"] == 0.0
        assert shift_row["zero_capacity_task"] is False
    assert shift_rows[-1]["outside_calendar_hours"] == 2.0
    assert shift_rows[-1]["zero_capacity_task"] is None

    assert day_rows[10]["available_hours"] == 0.0
    assert day_rows[10]["outside_calendar_hours"] == 0.0
    assert day_rows[10]["known_outside_calendar_hours"] == 0.0
    assert day_rows[10]["zero_capacity_task"] is False
    assert day_rows[10]["zero_capacity_reason"] is None

    assert day_rows[11]["available_hours"] == 0.0
    assert day_rows[11]["outside_calendar_hours"] == 2.0
    assert day_rows[11]["known_outside_calendar_hours"] == 2.0
    assert day_rows[11]["zero_capacity_task"] is None
    assert day_rows[11]["zero_capacity_reason"]["code"] == "actual_work_fragments_not_recorded"

    summary_payload = resource_summary([whole], kind="machine")
    assert summary_payload["resource_count"] == 1
    assert len(week_rows) == 2


def test_historical_actual_overlap_preserves_summed_load_without_reporting_schedule_conflict():
    from types import SimpleNamespace

    from core.services.capacity.plan_calendar_intervals import instant
    from core.services.workbench.plan.occupancy import _resource_occupancy

    day_start, day_end = at("00:00:00"), at("00:00:00", "2026-09-10")
    shift = [(at("08:00:00"), at("16:00:00"))]
    saved_plan_cal = {
        **day_calendar(day_start, day_end, shift),
        "label": "操作员 O1",
        "basis": "personal_or_operator_shift_calendar",
    }
    saved_index_cal = calendar(day_calendar(day_start, day_end, shift))
    refs = {"operator": {"O1": SimpleNamespace(ref=OPERATOR["ref"])}}

    a1 = (instant(at("08:00:00")), instant(at("10:00:00")))
    a2 = (instant(at("09:00:00")), instant(at("11:00:00")))
    p1 = (instant(at("11:00:00")), instant(at("11:45:00")))
    p_conflict = (instant(at("09:30:00")), instant(at("10:30:00")))

    # 1. 两道历史实占重叠（08-10 + 09-11）+ 一道不重叠新排（11:00-11:45）：累计 4.75h、并集 3.75h、冲突 0。
    op_task_refs = {"a1": "task-a1", "a2": "task-a2", "p1": "task-p1", "p2": "task-p2"}
    op_order = {"a1": 0, "a2": 1, "p1": 2, "p2": 3}
    row, complete = _resource_occupancy(
        "operator",
        "O1",
        {"p1": [p1]},
        {"a1": [a1], "a2": [a2]},
        ["task-a1", "task-a2", "task-p1"],
        op_task_refs,
        op_order,
        saved_plan_cal,
        refs,
        "操作员 O1",
        include_segments=True,
    )
    assert complete is True
    assert row["arranged_hours"] == pytest.approx(4.75)
    assert row["occupied_hours"] == pytest.approx(3.75)
    assert row["excess_arranged_hours"] == pytest.approx(1.0)
    assert row["available_occupied_hours"] == pytest.approx(3.75)
    assert row["overlap_hours"] == 0.0
    assert row["available_overlap_hours"] == 0.0
    assert row["has_overlap"] is False
    assert row["conflict_segments"] == []
    assert row["task_refs"] == ["task-a1", "task-a2", "task-p1"]

    index_rows = [
        task("r-a1", "op:a1", at("08:00:00"), at("10:00:00")),
        task("r-a2", "op:a2", at("09:00:00"), at("11:00:00")),
        task("r-p1", "op:p1", at("11:00:00"), at("11:45:00")),
    ]
    index = ResourceTaskIndex(
        index_rows,
        instant(day_start),
        instant(day_end),
        task_intervals=task_interval_map(index_rows),
        actual_occupancy_refs=frozenset({("r-a1", None), ("r-a2", None)}),
    )
    wm = index.window(OPERATOR, saved_index_cal)
    assert wm["summed_load_hours"] == pytest.approx(4.75)
    assert wm["span_summed_hours"] == pytest.approx(4.75)
    assert wm["occupied_hours"] == pytest.approx(3.75)
    assert wm["span_occupied_hours"] == pytest.approx(3.75)
    assert wm["overlap_hours"] == 0.0
    assert wm["span_overlap_hours"] == 0.0
    assert wm["overlap_span_hours"] == 0.0
    assert wm["conflict"] is False
    day_bound, = calendar_period_bounds(saved_index_cal, index.low, index.high, "day", start=None, end=None)
    day_detail, _spans = index.period_details(OPERATOR, saved_index_cal, day_bound)
    assert day_detail["conflicts"] == []
    assert day_detail["reservation_overlaps"] == []

    # 2. 新排工序（09:30-10:30）撞上历史实占包络时：累计 5.75h、并集 3.75h、冲突精确为 1.0h。
    conflict_row, _ = _resource_occupancy(
        "operator",
        "O1",
        {"p1": [p1], "p2": [p_conflict]},
        {"a1": [a1], "a2": [a2]},
        ["task-a1", "task-a2", "task-p1", "task-p2"],
        op_task_refs,
        op_order,
        saved_plan_cal,
        refs,
        "操作员 O1",
        include_segments=True,
    )
    assert conflict_row["arranged_hours"] == pytest.approx(5.75)
    assert conflict_row["occupied_hours"] == pytest.approx(3.75)
    assert conflict_row["overlap_hours"] == pytest.approx(1.0)
    assert conflict_row["available_overlap_hours"] == pytest.approx(1.0)
    assert conflict_row["has_overlap"] is True
    assert conflict_row["conflict_segments"] == [
        {
            "start": at("09:30:00"),
            "end": at("10:00:00"),
            "concurrent_operations": 2,
            "task_refs": ["task-a1", "task-a2", "task-p2"],
        },
        {
            "start": at("10:00:00"),
            "end": at("10:30:00"),
            "concurrent_operations": 2,
            "task_refs": ["task-a2", "task-p2"],
        },
    ]

    conflict_rows = index_rows + [task("r-p2", "op:p2", at("09:30:00"), at("10:30:00"))]
    conflict_index = ResourceTaskIndex(
        conflict_rows,
        instant(day_start),
        instant(day_end),
        task_intervals=task_interval_map(conflict_rows),
        actual_occupancy_refs=frozenset({("r-a1", None), ("r-a2", None)}),
    )
    cwm = conflict_index.window(OPERATOR, saved_index_cal)
    assert cwm["summed_load_hours"] == pytest.approx(5.75)
    assert cwm["occupied_hours"] == pytest.approx(3.75)
    assert cwm["overlap_hours"] == pytest.approx(1.0)
    assert cwm["span_overlap_hours"] == pytest.approx(1.0)
    assert cwm["overlap_span_hours"] == pytest.approx(1.0)
    assert cwm["conflict"] is True
    cday_detail, _spans = conflict_index.period_details(OPERATOR, saved_index_cal, day_bound)
    assert [(item["start"], item["end"], item["operation_refs"]) for item in cday_detail["conflicts"]] == [
        (at("09:30:00"), at("10:00:00"), ["op:a1", "op:a2", "op:p2"]),
        (at("10:00:00"), at("10:30:00"), ["op:a2", "op:p2"]),
    ]


def test_conflict_segments_split_on_member_transition():
    """同并发度下成员切换（AB -> AC）：历史连续实占 B(08-10)、C(10-12) 与计划 A(08-12) 重叠时按端点精确切段。"""
    from types import SimpleNamespace

    from core.services.capacity.plan_calendar_intervals import instant
    from core.services.workbench.plan.occupancy import _resource_occupancy

    day_start, day_end = at("00:00:00"), at("00:00:00", "2026-09-10")
    saved_plan_cal = {
        **day_calendar(day_start, day_end, [(at("08:00:00"), at("12:00:00"))]),
        "label": "设备 M1",
        "basis": "global_calendar_machine_availability",
    }
    refs = {"machine": {"M1": SimpleNamespace(ref=MACHINE["ref"])}}

    row, _ = _resource_occupancy(
        "machine",
        "M1",
        {"a": [(instant(at("08:00:00")), instant(at("12:00:00")))]},
        {
            "b": [(instant(at("08:00:00")), instant(at("10:00:00")))],
            "c": [(instant(at("10:00:00")), instant(at("12:00:00")))],
        },
        ["task-a", "task-b", "task-c"],
        {"a": "task-a", "b": "task-b", "c": "task-c"},
        {"a": 0, "b": 1, "c": 2},
        saved_plan_cal,
        refs,
        "设备 M1",
        include_segments=True,
    )
    assert row["conflict_segments"] == [
        {
            "start": at("08:00:00"),
            "end": at("10:00:00"),
            "concurrent_operations": 2,
            "task_refs": ["task-a", "task-b"],
        },
        {
            "start": at("10:00:00"),
            "end": at("12:00:00"),
            "concurrent_operations": 2,
            "task_refs": ["task-a", "task-c"],
        },
    ]
