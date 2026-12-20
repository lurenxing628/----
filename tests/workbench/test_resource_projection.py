"""Shared resource facts distinguish independent demand and missing evidence."""

from datetime import datetime, timedelta
from fractions import Fraction

import pytest

from core.services.workbench.facts import resource_projection, resource_streaming
from core.services.workbench.facts.project_frame import ProjectFrame
from core.services.workbench.facts.resource_intervals import resource_cohort
from core.services.workbench.facts.resource_pressure import (
    DEFAULT_PRESSURE_THRESHOLD,
    pressure_from_index,
    pressure_signal,
    pressure_threshold,
)
from core.services.workbench.facts.resource_summary import _contribution, resource_summary
from core.services.workbench.run.decision_resource_engine import _period_summary
from tests._support.resource_measure import (
    DAY,
    MACHINE,
    OPERATOR,
    at,
    measure,
    resource_calendar,
    saved_calendar,
    task,
    task_interval_map,
)


def period_cells(index, resource, days, grain, threshold=DEFAULT_PRESSURE_THRESHOLD):
    """Every period's value cell over the index window, bucket by bucket as a decision read takes them."""
    return [index.period_cell(resource, days, bound, grain=grain, threshold=threshold)
            for bound in index.period_bounds(resource, grain=grain)]


def test_operation_segments_merge_before_independent_demand_and_conflict_sweep():
    start, end = at("08:00:00"), at("11:00:00")
    rows = [task("a1", "op:a", start, at("10:00:00")), task("a2", "op:a", at("09:00:00"), end),
            task("b", "op:b", at("09:00:00"), at("10:00:00")),
            task("c", "op:c", at("09:00:00"), at("10:00:00"))]
    archived = saved_calendar({DAY: [("08:00", "11:00")]})
    days = resource_calendar(archived, MACHINE, start, end)
    assert resource_cohort([rows], task_intervals=[task_interval_map(rows)]) == [MACHINE, OPERATOR]
    index = measure(rows, start, end, archived)
    window = index.window(MACHINE, days)
    assert window["occupied_hours"] == 3
    assert window["summed_load_hours"] == 5
    assert window["overlap_hours"] == window["span_overlap_hours"] == 2
    assert window["overlap_span_hours"] == 1
    assert window["demand_ratio"] == pytest.approx(5 / 3)
    assert window["task_count"] == 4 and window["operation_count"] == 3
    assert index.segments(MACHINE) == [{"start": start, "end": at("09:00:00"), "concurrent_operations": 1},
                                       {"start": at("09:00:00"), "end": at("10:00:00"), "concurrent_operations": 3},
                                       {"start": at("10:00:00"), "end": end, "concurrent_operations": 1}]
    day, = index.day_cells(MACHINE, days)
    assert day["operation_count"] == 3
    day_bound, = index.period_bounds(MACHINE, grain="day")
    day_details, conflict_spans = index.period_details(MACHINE, days, day_bound)
    assert day_details["conflicts"] == [{"start": at("09:00:00"), "end": at("10:00:00"),
                                         "operation_refs": ["op:a", "op:b", "op:c"], "row_refs": ["a1", "a2", "b", "c"]}]
    assert [(low, high) for low, high, _operations, _rows in conflict_spans] == [
        (datetime.fromisoformat(at("09:00:00")), datetime.fromisoformat(at("10:00:00")))]
    # Two disjoint segments of one operation within a day still count once.
    split_rows = [task("s1", "op:a", start, at("09:00:00")), task("s2", "op:a", at("10:00:00"), end)]
    assert measure(split_rows, start, end, archived).day_cells(MACHINE, days)[0]["operation_count"] == 1


def test_partial_calendar_preserves_known_subtotals_and_does_not_label_unknown_day_outside():
    """人员只有个人日历日已知（09-09 23:00 起一小时班），09-10 未知。"""
    start, midnight, end = at("23:00:00"), at("00:00:00", "2026-09-10"), at("02:00:00", "2026-09-10")
    rows = [task("a", "op:a", start, end), task("right", "op:right", end, at("03:00:00", "2026-09-10"))]
    archived = saved_calendar(operator_days={DAY: [("23:00", "00:00")]})
    days = resource_calendar(archived, OPERATOR, start, end)
    index = measure(rows, start, end, archived)
    whole = index.window(OPERATOR, days)
    assert whole["state"] == "partial" and whole["unknown_days"] == 1
    assert whole["available_hours"] is whole["occupied_hours"] is whole["outside_calendar_hours"] is None
    assert whole["known_available_hours"] == whole["known_occupied_hours"] == 1
    assert whole["known_outside_calendar_hours"] == 0
    assert whole["span_occupied_hours"] == whole["span_summed_hours"] == 3
    assert whole["high_pressure"] is True and whole["known_peak_utilization"] == 1
    assert whole["peak_utilization"] is None
    assert whole["off_shift_actual_work"] is False
    assert whole["zero_capacity_reservation"] is False
    point = datetime.fromisoformat(midnight)
    zero = index.window(OPERATOR, days, start=point, end=point)
    assert zero["calendar_state"] == "partial" and zero["unknown_days"] == 1
    assert zero["available_hours"] is None and zero["known_available_hours"] == 0
    zero_index = measure(rows, midnight, midnight, archived)
    zero_days = resource_calendar(archived, OPERATOR, midnight, midnight)
    assert zero_index.window_facts(OPERATOR, zero_days, threshold=DEFAULT_PRESSURE_THRESHOLD)[1] is None
    assert days.days_in(datetime.fromisoformat(at("23:30:00")), point) == [
        days.days[0]._replace(low=datetime.fromisoformat(at("23:30:00")))]
    assert days.days_in(point, datetime.fromisoformat(at("01:00:00", "2026-09-10"))) == [
        days.days[1]._replace(high=datetime.fromisoformat(at("01:00:00", "2026-09-10")))]
    # A sub-window's period is selected the way the decision engine selects it (``period_bounds``).
    selected_bound, = index.period_bounds(OPERATOR, grain="day", start=point, end=datetime.fromisoformat(end))
    selected = index.period_cell(OPERATOR, days, selected_bound, grain="day", threshold=DEFAULT_PRESSURE_THRESHOLD)
    selected_details, _spans = index.period_details(OPERATOR, days, selected_bound)
    assert selected["span_occupied_hours"] == 2
    assert selected["outside_calendar_hours"] is selected["known_outside_calendar_hours"] is None
    assert selected["off_shift_actual_work"] is False
    assert selected["zero_capacity_reservation"] is False
    assert [row["row_ref"] for row in selected_details["tasks"]] == ["a"]
    assert selected_details["contribution_operation_count"] is selected_details["known_contribution_operation_count"] is None
    confirmed_zero = saved_calendar(operator_days={DAY: []})
    value = measure(rows, start, end, confirmed_zero).window(
        OPERATOR, resource_calendar(confirmed_zero, OPERATOR, start, end))
    # 整道计划预约跨未知班表日且在已知日无正工作窗口交集：无现场实绩 -> off_shift_actual_work=False；整道零容量预约未知 -> None。
    assert value["off_shift_actual_work"] is False
    assert value["zero_capacity_reservation"] is None
    # Known minutes share one interval total; an unknown third day stays unknown.
    monday, tuesday, thursday = "2026-09-07", "2026-09-08", "2026-09-10"
    first, last = at("00:00:00", monday), at("00:00:00", thursday)
    minute_rows = [task("six", "op:six", at("08:00:00", monday), at("08:06:00", monday)),
                   task("forty-two", "op:forty-two", at("08:00:00", tuesday), at("08:42:00", tuesday))]
    minutes = saved_calendar(operator_days={monday: [("08:00", "08:06")], tuesday: [("08:00", "08:42")]})
    minute_days = resource_calendar(minutes, OPERATOR, first, last)
    minute_index = measure(minute_rows, first, last, minutes)
    minute_window, minute_filter = minute_index.window_facts(OPERATOR, minute_days, threshold=DEFAULT_PRESSURE_THRESHOLD)
    assert minute_filter is not None
    minute_bounds = minute_index.period_bounds(OPERATOR, grain="day", start=datetime.fromisoformat(first),
                                               end=datetime.fromisoformat(last))
    assert minute_filter == _period_summary(minute_index.period_facts(
        OPERATOR, minute_days, bounds=minute_bounds, threshold=DEFAULT_PRESSURE_THRESHOLD, grain="day"))
    assert minute_window["conflict"] is None and minute_filter["conflict"] is False
    assert minute_filter["unknown_period_count"] == 1 and minute_filter["state"] == "partial"
    for fact in (minute_window, resource_summary([minute_window], kind="operator")):
        assert fact["state"] == "partial"
        assert fact["available_hours"] is fact["occupied_hours"] is fact["outside_calendar_hours"] is None
        assert fact["known_available_hours"] == fact["known_occupied_hours"] == 0.8
        assert fact["known_outside_calendar_hours"] == 0


def test_known_zero_capacity_external_and_point_tasks_use_saved_assignments():
    start, end = at("08:00:00"), at("10:00:00")
    point_machine = {**MACHINE, "ref": "m:point"}
    external_machine = {**MACHINE, "ref": "m:external"}
    rows = [task("a", "op:a", start, end, source=None),
            task("point", "op:p", start, start, machine=point_machine, event_kind="point", occupies_resources=False),
            task("external", "op:e", start, end, source="external", machine=external_machine)]
    assert resource_cohort([rows], task_intervals=[task_interval_map(rows)]) == [MACHINE, OPERATOR]
    archived = saved_calendar()
    zero = measure(rows, start, end, archived).window(MACHINE, resource_calendar(archived, MACHINE, start, end))
    assert zero["available_hours"] == zero["occupied_hours"] == zero["summed_load_hours"] == 0
    assert zero["span_occupied_hours"] == zero["outside_calendar_hours"] == 2
    assert zero["off_shift_actual_work"] is False
    assert zero["zero_capacity_reservation"] is True and zero["utilization_ratio"] is None
    assert zero["calendar_state"] == "complete" and zero["actual_work_state"] == "not_recorded"
    assert zero["task_count"] == zero["operation_count"] == 1


def test_saved_actual_fragments_planned_spans_and_unknown_days_set_zero_capacity_work_for_every_period():
    """班表状态 × 工作构成一次定型：班外已保存实绩为真、无原因、已保存；计划跨度跨非工作时段为未知并说明跨非工作时段；
    零容量日上的计划跨度为未知并说明无可排容量；未知班表日上有安排为未知、不另给原因，没有安排为否。小时、日、周与整窗同一规则。"""
    monday, tuesday, thursday, friday, saturday = (f"2026-09-{day:02d}" for day in (7, 8, 10, 11, 12))
    rows = [task("r1", "op:r1", at("08:00:00", monday), at("10:00:00", monday), segment_index=0),
            task("r1", "op:r1", at("20:00:00", monday), at("21:00:00", monday), segment_index=1),
            task("cross", "op:cross", at("15:00:00", tuesday), at("17:00:00", tuesday)),
            task("unknown", "op:unknown", at("09:00:00", thursday), at("10:00:00", thursday)),
            task("rest", "op:rest", at("09:00:00", friday), at("10:00:00", friday))]
    # 周三、周四不在个人日历里：未知班表日。
    archived = saved_calendar(operator_days={monday: [("08:00", "16:00")], tuesday: [("08:00", "16:00")], friday: []})
    start, end = at("00:00:00", monday), at("00:00:00", saturday)
    saved = resource_calendar(archived, OPERATOR, start, end)
    index = measure(rows, start, end, archived, actual_occupancy_refs=frozenset({("r1", 0), ("r1", 1)}))
    whole, days = index.window(OPERATOR, saved), index.day_cells(OPERATOR, saved)

    def signal(value):
        return value["off_shift_actual_work"], value["zero_capacity_reservation"], value["actual_work_state"]

    # 周一：班外已保存实绩 -> (True, False, 'recorded')
    # 周二：正常跨非工作时段的计划预约（15-16 在班内） -> (False, False, 'not_recorded')
    # 周三：未知班表日无安排 -> (False, False, 'not_recorded')
    # 周四：未知班表日有计划预约 -> (False, None, 'not_recorded')
    # 周五：已知零容量日上有整道计划预约 -> (False, True, 'not_recorded')
    assert [signal(day) for day in days] == [
        (True, False, "recorded"),
        (False, False, "not_recorded"),
        (False, False, "not_recorded"),
        (False, None, "not_recorded"),
        (False, True, "not_recorded"),
    ]
    assert (days[0]["available_hours"], days[0]["occupied_hours"], days[0]["utilization_ratio"]) == (8, 2, 0.25)
    assert signal(whole) == (True, True, "recorded")
    summary_whole = resource_summary([whole], kind="operator")
    assert summary_whole["off_shift_actual_work_count"] == 1
    assert summary_whole["zero_capacity_reservation_count"] == 1
    assert [signal(row) for row in period_cells(index, OPERATOR, saved, "week")] == [(True, True, "recorded")]
    rest_of_week = index.window(OPERATOR, saved, start=datetime.fromisoformat(at("00:00:00", tuesday)),
                                end=datetime.fromisoformat(end))
    assert rest_of_week["off_shift_actual_work"] is False and rest_of_week["zero_capacity_reservation"] is True
    hours = {row["start"]: row for row in period_cells(index, OPERATOR, saved, "hour")}
    assert signal(hours[at("20:00:00", monday)]) == (True, False, "recorded")
    assert signal(hours[at("09:00:00", monday)]) == (False, False, "recorded")
    assert signal(hours[at("10:00:00", monday)]) == (False, False, "not_recorded")
    # 周二 16:00-17:00 仅是正常跨班计划工序的尾段，整道工序在 15:00-16:00 已有工作窗口交集 -> 整道判定为 False，不因小时切片误判。
    assert signal(hours[at("16:00:00", tuesday)]) == (False, False, "not_recorded")
    assert signal(hours[at("09:00:00", friday)]) == (False, True, "not_recorded")
    monday_bound, = index.period_bounds(OPERATOR, grain="day", start=datetime.fromisoformat(start),
                                        end=datetime.fromisoformat(at("00:00:00", tuesday)))
    cross_bound, = index.period_bounds(OPERATOR, grain="hour", start=datetime.fromisoformat(at("16:00:00", tuesday)),
                                       end=datetime.fromisoformat(at("17:00:00", tuesday)))
    monday_details, cross_details = (index.period_details(OPERATOR, saved, bound)[0] for bound in (monday_bound, cross_bound))
    assert [(row["start"], row["is_actual"], row["occupied_hours"]) for row in monday_details["reservations"]] == [
        (at("08:00:00", monday), True, 2), (at("20:00:00", monday), True, 0)]
    assert [row["start"] for row in monday_details["tasks"]] == [at("08:00:00", monday)]
    assert cross_details["tasks"] == [] and [(row["is_actual"], row["span_hours"]) for row in cross_details["reservations"]] == [
        (False, 1)]


def test_multiday_window_gives_one_zero_capacity_reason_from_its_own_capacity_and_arrangement_source():
    """跨夜计划跨度（09-09 08:00 至 09-10 10:00）在 09-09 20:00 至 09-10 11:00 窗口内，整道预约按窗外归档日历判：
    - 有 09-10 早班（08:00-11:00）时：整道预约有正工作窗口交集 -> 逐日/整窗/周双信号均为确定 False；
    - 两天都已知无班：整道预约无工作窗口交集 -> zero_capacity_reservation 为 True；
    - 窗外 09-09 班表未知（人员只有 09-10 个人日）：zero_capacity_reservation 为 None；
    - 归档日历证明窗外 09-09 有早班（08:00-16:00）时：整道判定为 False，投影到窗内各期恒为 False；
    - 无安排来源（work_available=False）时：无论容量是否为 0，双信号一律返回 None。"""
    night, end = at("20:00:00"), at("11:00:00", "2026-09-10")
    rows = [task("overnight", "op:overnight", at("08:00:00"), at("10:00:00", "2026-09-10"))]

    def signal(value):
        return value["off_shift_actual_work"], value["zero_capacity_reservation"]

    def facts(work_available, archived, resource=MACHINE):
        source = rows if work_available else []
        index = measure(source, night, end, archived, cross_window=True, work_available=work_available)
        saved = resource_calendar(archived, resource, night, end)
        whole, days = index.window(resource, saved), index.day_cells(resource, saved)
        week, = period_cells(index, resource, saved, "week")
        return [signal(day) for day in days], signal(whole), signal(week), whole["available_hours"]

    shift = saved_calendar({"2026-09-10": [("08:00", "11:00")]})
    rest = saved_calendar()
    assert facts(True, shift) == ([(False, False), (False, False)], (False, False), (False, False), 3)
    assert facts(True, rest) == ([(False, True), (False, True)], (False, True), (False, True), 0)
    assert facts(True, saved_calendar(operator_days={"2026-09-10": []}), OPERATOR) == (
        [(False, None), (False, None)], (False, None), (False, None), None)
    assert facts(True, saved_calendar({DAY: [("08:00", "16:00")]})) == (
        [(False, False), (False, False)], (False, False), (False, False), 0)
    assert facts(False, shift) == ([(None, None), (None, None)], (None, None), (None, None), 3)
    assert facts(False, rest) == ([(None, None), (None, None)], (None, None), (None, None), 0)


def test_occupancy_identity_reads_only_kind_and_ref():
    """A source that keeps no resource names (a trial's occupancy rows) still forms its cohort and measures it."""
    start, end = at("08:00:00"), at("10:00:00")
    rows = [task("a", "op:a", start, end, machine={"ref": MACHINE["ref"]}, operator={"ref": OPERATOR["ref"]})]
    cohort = resource_cohort([rows], task_intervals=[task_interval_map(rows)])
    assert cohort == [{"ref": MACHINE["ref"], "kind": "machine"}, {"ref": OPERATOR["ref"], "kind": "operator"}]
    archived = saved_calendar({DAY: [("08:00", "10:00")]})
    machine = {**cohort[0], "saved_id": MACHINE["saved_id"]}
    saved = resource_calendar(archived, machine, start, end)
    index = measure(rows, start, end, archived)
    window = index.window(machine, saved)
    assert (window["resource_ref"], window["resource_kind"], window["occupied_hours"]) == (MACHINE["ref"], "machine", 2)
    assert "label" not in window and "label" not in index.day_cells(machine, saved)[0]


def test_absent_arrangements_keep_capacity_and_idle_semantics_independent():
    start, end = at("08:00:00"), at("10:00:00")
    archived = saved_calendar({DAY: [("08:00", "10:00")]})
    saved = resource_calendar(archived, MACHINE, start, end)
    absent_index = measure([], start, end, archived, work_available=False)
    absent = absent_index.window(MACHINE, saved)
    assert absent["available_hours"] == 2
    assert absent["occupied_hours"] is absent["known_occupied_hours"] is absent["task_count"] is None
    assert absent["off_shift_actual_work"] is absent["zero_capacity_reservation"] is None
    assert absent["issues"][0]["code"] == "arrangements_unavailable"
    # A detail read of a side without saved arrangements lists none and leaves its contributions unknown, not zero.
    absent_day, = absent_index.period_bounds(MACHINE, grain="day")
    absent_details, absent_spans = absent_index.period_details(MACHINE, saved, absent_day)
    assert absent_details["tasks"] == absent_details["conflicts"] == absent_details["reservations"] == absent_spans == []
    assert absent_details["contribution_operation_count"] is absent_details["known_contribution_operation_count"] is None
    rest = saved_calendar()
    absent_zero = measure([], start, end, rest, work_available=False).window(
        MACHINE, resource_calendar(rest, MACHINE, start, end))
    assert absent_zero["off_shift_actual_work"] is absent_zero["zero_capacity_reservation"] is None
    idle = measure([], start, end, archived).window(MACHINE, saved)
    assert idle["state"] == "complete" and idle["occupied_hours"] == idle["utilization_ratio"] == 0
    assert (idle["high_pressure"] is idle["off_shift_actual_work"]
            is idle["zero_capacity_reservation"] is idle["conflict"] is False)
    idle_unknown = measure([], start, end, archived).window(OPERATOR, resource_calendar(archived, OPERATOR, start, end))
    assert idle_unknown["off_shift_actual_work"] is idle_unknown["zero_capacity_reservation"] is False
    clipped_rows = [task("clipped", "op:clipped", at("07:00:00"), at("09:00:00"))]
    zero_index = measure(clipped_rows, start, start, archived)
    zero_calendar = resource_calendar(archived, OPERATOR, start, start)
    zero_week, = period_cells(zero_index, OPERATOR, zero_calendar, "week")
    # 点窗口的零长日恒已知（日历内核口径），点上没有可冲突、可压的时长。
    assert [day.available for day in zero_calendar.days] == [True]
    assert zero_week["task_count"] == zero_week["operation_count"] == 1
    assert (zero_week["conflict"] is zero_week["high_pressure"] is zero_week["off_shift_actual_work"]
            is zero_week["zero_capacity_reservation"] is False)
    point = datetime.fromisoformat(start)
    zero_fact, = zero_index.period_facts(
        OPERATOR, zero_calendar, bounds=zero_index.period_bounds(OPERATOR, grain="week", start=point, end=point),
        threshold=DEFAULT_PRESSURE_THRESHOLD, grain="week")
    assert {field: zero_week[field] for field in zero_fact} == zero_fact
    assert zero_index.window_facts(OPERATOR, zero_calendar, threshold=DEFAULT_PRESSURE_THRESHOLD)[1] is None
    lost_rows = [task("lost", "op:lost", start, end, machine=None)]
    assert measure(lost_rows, start, end, archived).identity_issues == [{
        "code": "resource_identity_unknown", "message": "保存任务缺少永久资源身份，资源汇总保留覆盖缺口。",
        "field": "machine", "kind": "machine"}]


def test_resource_grains_keep_actual_work_windows_weekly_weights_and_rest_span_evidence(monkeypatch):
    monday, tuesday, wednesday = "2026-09-07", "2026-09-08", "2026-09-09"
    start, boundary, end = at("00:00:00", monday), at("00:00:00", tuesday), at("00:00:00", wednesday)
    rows = [task("day", "op:day", at("08:00:00", monday), boundary),
            task("retained", "op:retained", at("16:00:00", monday), at("08:00:00", tuesday), retention_reason="hold_window"),
            task("short", "op:short", at("09:00:00", tuesday), at("10:00:00", tuesday))]
    archived = saved_calendar({monday: [("08:00", "16:00")], tuesday: [("08:00", "10:00")]})
    saved = resource_calendar(archived, MACHINE, start, end)
    index = measure(rows, start, end, archived)
    frames, original_run = [], ProjectFrame.run

    def counted_run(frame):
        frames.append(frame)
        return original_run(frame)

    monkeypatch.setattr(ProjectFrame, "run", counted_run)
    # 整窗读法（window_facts）一帧测完整窗与各自然日：同一窗口此后各阈值、日粒度的读取都复用，不再进内核。
    window, day_filter = index.window_facts(MACHINE, saved, threshold=0.95)
    assert len(frames) == 1
    day_bounds = index.period_bounds(MACHINE, grain="day", start=datetime.fromisoformat(start),
                                     end=datetime.fromisoformat(end))
    day_facts = index.period_facts(MACHINE, saved, bounds=day_bounds, threshold=0.95, grain="day")
    days = period_cells(index, MACHINE, saved, "day", threshold=0.95)
    assert len(day_facts) == len(days) == 2
    assert day_filter == _period_summary(day_facts)
    assert len(frames) == 1
    assert "day_filter_summary" not in window
    assert [{field: row[field] for field in fact} for row, fact in zip(days, day_facts)] == day_facts
    assert [row["utilization_ratio"] for row in days] == [1, 0.5]
    assert window["available_hours"] == sum(row["available_hours"] for row in days) == 10
    assert window["occupied_hours"] == sum(row["occupied_hours"] for row in days) == 9
    assert window["daily_peak_utilization"] == max(row["daily_peak_utilization"] for row in day_facts) == 1
    assert days[0]["calendar_state"] == "complete" and days[0]["available_hours"] == 8
    # retained 跨夜段（16:00 至次日 08:00）完全落在已知非工作时段内且与班表无交集 -> zero_capacity_reservation=True；无现场实绩 -> off_shift_actual_work=False。
    assert days[0]["off_shift_actual_work"] is False
    assert days[0]["zero_capacity_reservation"] is True
    week_bound, = index.period_bounds(MACHINE, grain="week")
    week = index.period_cell(MACHINE, saved, week_bound, grain="week", threshold=0.95)
    week_details = index.period_details(MACHINE, saved, week_bound)
    assert week["available_hours"] == 10 and week["occupied_hours"] == 9
    assert week["utilization_ratio"] == pytest.approx(0.9)
    assert week["daily_peak_utilization"] == 1 and week["high_pressure_period_count"] == 1
    assert [row["date"] for row in week["high_pressure_periods"]] == [monday]
    assert week["conflict"] is False and week["overlap_span_hours"] == 8
    assert week["off_shift_actual_work"] is False and week["zero_capacity_reservation"] is True
    week_tasks = week_details[0]["tasks"]
    assert len(week_tasks) == len({row["row_ref"] for row in week_tasks}) == 2
    assert [row["occupied_hours"] for row in week_tasks] == [8, 1]
    shifts = period_cells(index, MACHINE, saved, "shift", threshold=0.95)
    assert [(row["start"], row["end"]) for row in shifts] == [
        (at("08:00:00", monday), at("16:00:00", monday)), (at("08:00:00", tuesday), at("10:00:00", tuesday))]
    hours = period_cells(index, MACHINE, saved, "hour", threshold=0.95)
    active = next(row for row in hours if row["start"] == at("08:00:00", monday))
    assert active["operation_count"] == 1 and active["occupied_hours"] == 1
    rest = next(row for row in hours if row["start"] == at("22:00:00", monday))
    rest_bound, = index.period_bounds(MACHINE, grain="hour", start=datetime.fromisoformat(rest["start"]),
                                      end=datetime.fromisoformat(rest["end"]))
    rest_details, _spans = index.period_details(MACHINE, saved, rest_bound)
    assert rest["calendar_state"] == "complete" and rest["available_hours"] == rest["occupied_hours"] == 0
    assert rest["conflict"] is False and rest_details["conflicts"] == [] and rest_details["tasks"] == []
    assert rest["off_shift_actual_work"] is False and rest["zero_capacity_reservation"] is True
    assert len(rest_details["reservation_overlaps"]) == 1 and len(rest_details["reservations"]) == 2
    assert rest["outside_calendar_hours"] == 1 and rest["outside_calendar_basis"] == "reservation_span_outside_work_calendar"
    assert all(row["metric_version"] == "decision-resource-v6" for row in hours)
    measured = len(frames)
    default_window = index.window(MACHINE, saved)
    assert default_window == {**window, "pressure_threshold": DEFAULT_PRESSURE_THRESHOLD}
    assert pressure_from_index(index, MACHINE, saved)["window_metrics"] == default_window
    assert len(frames) == measured
    # 新索引上的同一读法（整窗与逐日筛选）与已测索引的结果相同。
    transient = measure(rows, start, end, archived)
    assert transient.window_facts(MACHINE, saved, threshold=0.95) == (window, day_filter)
    first_day = transient.period_bounds(MACHINE, grain="day")[0]
    assert transient.period_cell(MACHINE, saved, first_day, grain="day", threshold=0.95) == days[0]
    assert transient.period_details(MACHINE, saved, first_day) == index.period_details(MACHINE, saved, first_day)
    assert transient.period_cell(MACHINE, saved, week_bound, grain="week", threshold=0.95) == week
    assert transient.period_details(MACHINE, saved, week_bound) == week_details


def test_multiday_prefix_accumulation_preserves_exact_in_calendar_and_zero_capacity_invariants():
    base = datetime(2026, 10, 14)
    range_start = base.isoformat()
    range_end = (base + timedelta(days=12)).isoformat()
    # Day 0 has an early out-of-calendar piece and fractional durations.
    rows = [
        task("d0-outside", "op:d0-out", (base + timedelta(hours=6, microseconds=100_000)).isoformat(),
             (base + timedelta(hours=8, microseconds=100_000)).isoformat()),
        task("d0-inside", "op:d0-in", (base + timedelta(hours=8, microseconds=100_000)).isoformat(),
             (base + timedelta(hours=15, minutes=23, seconds=17, microseconds=300_000)).isoformat()),
    ]
    machine_days = {base.date().isoformat(): [("08:00", "16:00")]}
    # Days 1..9 have tasks 100% inside calendar windows with fractional durations.
    spans_sec = (11600.3, 13432.7, 9876.1, 14210.9, 10543.2, 12999.8, 8765.4, 15123.6, 11111.1)
    for offset, sec in enumerate(spans_sec, start=1):
        day_dt = base + timedelta(days=offset)
        machine_days[day_dt.date().isoformat()] = [("08:00", "12:00"), ("13:00", "18:00")]
        first_dur = timedelta(seconds=round(sec * 0.45, 6))
        second_dur = timedelta(seconds=round(sec * 0.55, 6))
        t1_start = day_dt + timedelta(hours=8, microseconds=100_000)
        t2_start = day_dt + timedelta(hours=13, microseconds=200_000)
        rows.append(task(f"d{offset}-1", f"op:d{offset}-1", t1_start.isoformat(), (t1_start + first_dur).isoformat()))
        rows.append(task(f"d{offset}-2", f"op:d{offset}-2", t2_start.isoformat(), (t2_start + second_dur).isoformat()))

    # Day 10: zero-capacity rest day with no tasks; Day 11: zero-capacity rest day with a 2h reservation span.
    day11 = base + timedelta(days=11)
    rows.append(task("d11-rest", "op:d11-rest", (day11 + timedelta(hours=9)).isoformat(), (day11 + timedelta(hours=11)).isoformat()))

    archived = saved_calendar(machine_days)
    saved = resource_calendar(archived, MACHINE, range_start, range_end)
    index = measure(rows, range_start, range_end, archived)
    whole, day_rows = index.window(MACHINE, saved), index.day_cells(MACHINE, saved)
    shift_rows = period_cells(index, MACHINE, saved, "shift")
    week_rows = period_cells(index, MACHINE, saved, "week")
    checked_fields = {"outside_calendar_hours", "known_outside_calendar_hours", "overlap_hours", "known_overlap_hours",
                      "span_overlap_hours", "known_span_overlap_hours", "off_shift_actual_work",
                      "zero_capacity_reservation"}
    # 12 个自然日；班次：第 0 天一班、第 1-9 天各两班、第 10、11 天休息日各一个占位段，共 21 段。
    assert len(day_rows) == 12 and len(shift_rows) == 21
    assert [row["placeholder"] for row in shift_rows[-2:]] == ["rest", "rest"]
    assert all(checked_fields <= set(row) for row in day_rows + shift_rows)

    for day_row in day_rows[1:10]:
        assert day_row["outside_calendar_hours"] == 0.0
        assert day_row["known_outside_calendar_hours"] == 0.0
        assert day_row["overlap_hours"] == 0.0
        assert day_row["known_overlap_hours"] == 0.0
        assert day_row["span_overlap_hours"] == 0.0
        assert day_row["known_span_overlap_hours"] == 0.0
        assert day_row["off_shift_actual_work"] is False
        assert day_row["zero_capacity_reservation"] is False

    for shift_row in shift_rows[1:-1]:
        assert shift_row["outside_calendar_hours"] == 0.0
        assert shift_row["known_outside_calendar_hours"] == 0.0
        assert shift_row["overlap_hours"] == 0.0
        assert shift_row["known_overlap_hours"] == 0.0
        assert shift_row["off_shift_actual_work"] is False
        assert shift_row["zero_capacity_reservation"] is False
    assert shift_rows[-1]["outside_calendar_hours"] == 2.0
    assert shift_rows[-1]["off_shift_actual_work"] is False
    assert shift_rows[-1]["zero_capacity_reservation"] is True

    assert day_rows[10]["available_hours"] == 0.0
    assert day_rows[10]["outside_calendar_hours"] == 0.0
    assert day_rows[10]["known_outside_calendar_hours"] == 0.0
    assert day_rows[10]["off_shift_actual_work"] is False
    assert day_rows[10]["zero_capacity_reservation"] is False

    assert day_rows[11]["available_hours"] == 0.0
    assert day_rows[11]["outside_calendar_hours"] == 2.0
    assert day_rows[11]["known_outside_calendar_hours"] == 2.0
    assert day_rows[11]["off_shift_actual_work"] is False
    assert day_rows[11]["zero_capacity_reservation"] is True

    assert resource_summary([whole], kind="machine")["resource_count"] == 1
    assert len(week_rows) == 2


def test_historical_actual_overlap_preserves_summed_load_without_reporting_schedule_conflict():
    """两道历史实占重叠（08-10 + 09-11）+ 一道不重叠新排（11:00-11:45）：累计 4.75h、并集 3.75h、冲突 0；
    新排工序（09:30-10:30）撞上历史实占包络时：累计 5.75h、并集 3.75h、冲突精确为 1.0h。"""
    day_start, day_end = at("00:00:00"), at("00:00:00", "2026-09-10")
    archived = saved_calendar(operator_days={DAY: [("08:00", "16:00")]})
    saved = resource_calendar(archived, OPERATOR, day_start, day_end)
    actual = frozenset({("r-a1", None), ("r-a2", None)})
    overlap_rows = [
        task("r-a1", "op:a1", at("08:00:00"), at("10:00:00")),
        task("r-a2", "op:a2", at("09:00:00"), at("11:00:00")),
        task("r-p1", "op:p1", at("11:00:00"), at("11:45:00")),
    ]
    index = measure(overlap_rows, day_start, day_end, archived, actual_occupancy_refs=actual)
    wm = index.window(OPERATOR, saved)
    assert wm["summed_load_hours"] == pytest.approx(4.75)
    assert wm["span_summed_hours"] == pytest.approx(4.75)
    assert wm["occupied_hours"] == pytest.approx(3.75)
    assert wm["span_occupied_hours"] == pytest.approx(3.75)
    assert wm["overlap_hours"] == 0.0
    assert wm["span_overlap_hours"] == 0.0
    assert wm["overlap_span_hours"] == 0.0
    assert wm["conflict"] is False
    day_bound, = index.period_bounds(OPERATOR, grain="day")
    day_detail, _spans = index.period_details(OPERATOR, saved, day_bound)
    assert day_detail["conflicts"] == []
    assert day_detail["reservation_overlaps"] == []

    conflict_rows = overlap_rows + [task("r-p2", "op:p2", at("09:30:00"), at("10:30:00"))]
    conflict_index = measure(conflict_rows, day_start, day_end, archived, actual_occupancy_refs=actual)
    cwm = conflict_index.window(OPERATOR, saved)
    assert cwm["summed_load_hours"] == pytest.approx(5.75)
    assert cwm["occupied_hours"] == pytest.approx(3.75)
    assert cwm["overlap_hours"] == pytest.approx(1.0)
    assert cwm["span_overlap_hours"] == pytest.approx(1.0)
    assert cwm["overlap_span_hours"] == pytest.approx(1.0)
    assert cwm["conflict"] is True
    cday_detail, _spans = conflict_index.period_details(OPERATOR, saved, day_bound)
    assert [(item["start"], item["end"], item["operation_refs"]) for item in cday_detail["conflicts"]] == [
        (at("09:30:00"), at("10:00:00"), ["op:a1", "op:a2", "op:p2"]),
        (at("10:00:00"), at("10:30:00"), ["op:a2", "op:p2"]),
    ]


def test_conflict_segments_split_on_member_transition():
    """同并发度下成员切换（AB -> AC）：历史连续实占 B(08-10)、C(10-12) 与计划 A(08-12) 重叠时按端点精确切段。"""
    day_start, day_end = at("00:00:00"), at("00:00:00", "2026-09-10")
    archived = saved_calendar({DAY: [("08:00", "12:00")]})
    rows = [task("r-a", "op:a", at("08:00:00"), at("12:00:00")),
            task("r-b", "op:b", at("08:00:00"), at("10:00:00")),
            task("r-c", "op:c", at("10:00:00"), at("12:00:00"))]
    index = measure(rows, day_start, day_end, archived, actual_occupancy_refs=frozenset({("r-b", None), ("r-c", None)}))
    day_bound, = index.period_bounds(MACHINE, grain="day")
    details, _spans = index.period_details(MACHINE, resource_calendar(archived, MACHINE, day_start, day_end), day_bound)
    assert details["conflicts"] == [
        {"start": at("08:00:00"), "end": at("10:00:00"), "operation_refs": ["op:a", "op:b"], "row_refs": ["r-a", "r-b"]},
        {"start": at("10:00:00"), "end": at("12:00:00"), "operation_refs": ["op:a", "op:c"], "row_refs": ["r-a", "r-c"]},
    ]


def test_exact_microsecond_and_fraction_resource_facts_and_pressure_boundaries():
    """R21-A2：单侧班外跨度与重叠差值（6.1 - 5.7）严格为 0.4；4.8h/6h 与 6.4h/8h 在 0.8 阈值精确命中高负荷；
    3.2h/8h 与 2.4h/6h 各自精确输出 0.4，同班表下的单资源贡献比较与汇总比例均不出现二进制尾差。"""
    day_start, day_end = at("00:00:00"), at("00:00:00", "2026-09-10")

    def window(rows, periods, **options):
        archived = saved_calendar({DAY: periods})
        return measure(rows, day_start, day_end, archived).window(
            MACHINE, resource_calendar(archived, MACHINE, day_start, day_end), **options)

    full, six_hours = [("08:00", "16:00")], [("08:00", "14:00")]
    # 1. 单侧 5.7h 班内占 + 0.4h 午休非工作跨度 => outside_calendar_hours 精确 0.4；
    #    两段重叠（3.1h + 3.0h = 6.1h，并集 5.7h）=> span_overlap_hours 精确 0.4。
    out_win = window([task("r-out", "op:out", at("08:00:00"), at("14:06:00"))], [("08:00", "12:00"), ("12:24", "16:24")])
    assert out_win["occupied_hours"] == 5.7 and out_win["span_occupied_hours"] == 6.1
    assert out_win["outside_calendar_hours"] == 0.4 and repr(out_win["outside_calendar_hours"]) == "0.4"
    ov_win = window([task("r-1", "op:1", at("08:00:00"), at("11:06:00")),
                     task("r-2", "op:2", at("10:42:00"), at("13:42:00"))], full)
    assert ov_win["span_summed_hours"] == 6.1 and ov_win["span_occupied_hours"] == 5.7
    assert ov_win["span_overlap_hours"] == 0.4 and repr(ov_win["span_overlap_hours"]) == "0.4"

    # 2. 4.8h/6h（浮点除法 0.7999999999999999）与 6.4h/8h 在 0.8 阈值上均精确判定为高负荷。
    win_48 = window([task("r-48", "op:48", at("08:00:00"), at("12:48:00"))], six_hours, threshold=0.8)
    win_64 = window([task("r-64", "op:64", at("08:00:00"), at("14:24:00"))], full, threshold=0.8)
    assert win_48["utilization_ratio"] == 0.8 and win_48["high_pressure"] is True
    assert win_64["utilization_ratio"] == 0.8 and win_64["high_pressure"] is True
    assert pressure_signal(Fraction(4, 5), False, pressure_threshold(0.8)) is True
    assert pressure_signal(Fraction(7, 10), False, pressure_threshold(0.7)) is True

    # 3. 3.2h/8h 与 2.4h/6h 各自精确输出 0.4；同班表比较下 _contribution 严格精确（等占用为 0，增量步长无尾差）。
    win_32 = window([task("r-32", "op:32", at("08:00:00"), at("11:12:00"))], full)
    win_24 = window([task("r-24", "op:24", at("08:00:00"), at("10:24:00"))], six_hours)
    win_24_alt = window([task("r-24b", "op:24b", at("10:24:00"), at("12:48:00"))], six_hours)
    assert win_32["utilization_ratio"] == win_24["utilization_ratio"] == 0.4
    assert win_32["peak_utilization"] == win_24["peak_utilization"] == 0.4
    assert _contribution("utilization_ratio", win_24, win_24_alt) == 0
    assert _contribution("utilization_ratio", win_24, win_48) == Fraction(2, 5)
    assert _contribution("utilization_ratio", win_32, win_64) == Fraction(2, 5)
    sum_32 = resource_summary([win_32], kind="machine")
    sum_24 = resource_summary([win_24], kind="machine")
    assert sum_32["utilization_ratio"] == sum_24["utilization_ratio"] == 0.4
    assert sum_32["demand_ratio"] == sum_24["demand_ratio"] == 0.4


def test_streaming_again_counts_the_cells_a_resource_keeps_against_the_budget(monkeypatch):
    """预算只够一台资源的整窗（1 个整窗格 + 10 个逐日格）：第一遍两台各成一批，第二台装不下才放掉第一台；换关注线
    再流一遍时，仍驻留的第二台按它留着的格子算进批量，不与重测的第一台拼成超预算的一批。驻留始终不超过预算，
    结果与新索引一次测完相同。"""
    start, end = at("00:00:00", "2026-09-07"), at("00:00:00", "2026-09-17")
    rows = [task("a", "op:a", at("08:00:00", "2026-09-08"), at("12:00:00", "2026-09-08"))]
    archived = saved_calendar({"2026-09-08": [("08:00", "16:00")]}, {"2026-09-08": [("08:00", "12:00")]})
    calendars = [(resource, resource_calendar(archived, resource, start, end)) for resource in (MACHINE, OPERATOR)]
    expected = {threshold: [measure(rows, start, end, archived).window(resource, days, threshold=threshold)
                            for resource, days in calendars] for threshold in (0.9, 0.5)}
    # 读取作用域的驻留预算在建池时取当时的帧预算。
    monkeypatch.setattr(resource_projection, "MAX_OCCUPANCY_FRAME_CELLS", 11)
    index = measure(rows, start, end, archived)
    resident, original = [], resource_projection.measure_frame

    def measure_and_count(calendar, items):
        original(calendar, items)
        resident.append(index.resident_cells())

    monkeypatch.setattr(resource_projection, "measure_frame", measure_and_count)
    for threshold in (0.9, 0.5):
        assert resource_streaming.measure_streamed(
            [(index, resource, index.window_needs(days), days) for resource, days in calendars],
            lambda index, resource, days: index.window(resource, days, threshold=threshold)) == expected[threshold]
    # 每遍两帧、每帧测一台；最后一台留着。
    assert resident == [11] * 4 and set(index.measured) == {(OPERATOR["kind"], OPERATOR["ref"])}
