"""Large current plans retain calendar facts without a dense resource/date grid."""

from collections import Counter
from datetime import datetime, timedelta

import pytest

from core.models.workbench_dashboard import DashboardAnalysisQuery
from core.services.capacity.plan_calendar_io import CalendarFacts, ProjectionLimit
from core.services.workbench.dashboard import calendar_capture
from core.services.workbench.dashboard.service import WorkbenchDashboardService
from core.services.workbench.plan import occupancy as plan_occupancy
from core.services.workbench.plan.occupancy_constraints import TaskConstraints
from core.shared.local_datetime import datetime_to_us, row_interval
from tests.workbench.dashboard_support import NOW
from tests.workbench.dashboard_support import dashboard_case as dashboard_case  # noqa: F401
from tests.workbench.plan_catalog_support import insert_schedule_rows, update_schedule_rows


@pytest.fixture(autouse=True)
def factory_shift(dashboard_case):
    # These plans are read against an explicitly saved 08:00-16:00 factory shift.
    dashboard_case.conn.execute("INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
                                ('[{"start":"08:00","end":"16:00","day_offset":0}]',))
    dashboard_case.conn.commit()


def _capture(case):
    reader = WorkbenchDashboardService(case.conn)
    with reader.read_snapshot():
        sources = reader.load(NOW)
    return reader, sources


def _calendar_facts(conn, facts):
    row = facts.task_rows[0]
    start, end = row_interval(row)
    reader = CalendarFacts(conn)
    reader.calendar((start.date() - timedelta(days=1)).isoformat(), end.date().isoformat(), [row["operator_id"]])
    reader.resources(
        [row["machine_id"]],
        [row["operator_id"]],
        [row["op_id"]],
        datetime.fromisoformat(facts.pressure["time_scope"]["range_start"]),
        datetime.fromisoformat(facts.pressure["time_scope"]["range_end"]),
    )
    return {"sources": reader.rows, "resources": None}


def _large_plan(case):
    low = datetime(2026, 1, 5, 8)
    high = (low + timedelta(days=100)).replace(hour=16)
    update_schedule_rows(case.conn, 1, start_time=low.isoformat(), end_time=high.isoformat(), sync_history=False)
    extra_items = []
    for index in range(2, 202):
        machine, operator = "DM" + str(index), "DO" + str(index)
        case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES (?,?)", (machine, machine))
        case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,'DT1')", (machine,))
        case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES (?,?)", (operator, operator))
        case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES (?,?)", (operator, machine))
        operation = case.conn.execute("INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_hours,setup_hours) "
            "VALUES (?,'DB1',?,'DT1','Turning','internal',0.5,0)", ("DOP" + str(index), index)).lastrowid
        extra_items.append({
            "op_id": operation,
            "machine_id": machine,
            "operator_id": operator,
            "start_time": low.isoformat(),
            "end_time": high.isoformat(),
        })
    insert_schedule_rows(case.conn, 1, extra_items, sync_history=True)
    case.conn.commit()


def test_over_40000_resource_dates_keep_complete_sources_and_current_resource_capacity(dashboard_case, monkeypatch):
    case = dashboard_case
    _large_plan(case)
    calls, original = Counter(), calendar_capture.calendar_from_sources

    def factory(*args, **kwargs):
        result = original(*args, **kwargs)
        assert result is not None
        stream = result.iter_resources

        def tracked(resources, start, end):
            for resource in resources:
                calls[resource["kind"], resource["saved_id"]] += 1
            yield from stream(resources, start, end)

        monkeypatch.setattr(result, "iter_resources", tracked)
        return result

    monkeypatch.setattr(calendar_capture, "calendar_from_sources", factory)
    reader, sources = _capture(case)
    facts = sources.facts
    assert "resource_pressure" not in facts.raw
    assert facts.pressure["calendar_state"] == "available"
    assert facts.pressure["issues"] == [] and "resources" not in facts.pressure
    assert facts.pressure_metrics is not None
    calendar_factory = facts.pressure_metrics.factory
    assert calendar_factory is not None
    assert len(calendar_factory.records["machine"]) == len(calendar_factory.records["operator"]) == 201
    assert len(calls) == 402 and set(calls.values()) == {1}
    # Analysis remains usable after the source snapshot closes. No current
    # SQL read is needed to recover capacity from this complete capture.
    case.conn.set_authorizer(lambda *_: 1)
    try:
        analysis = reader.analysis(sources, DashboardAnalysisQuery("pressure", size=100))
        resource = analysis["resources"][0]
        kind, ref = resource["kind"], resource["resource_ref"]
        projected = dict(calendar_factory.iter_resources([{"kind": kind, "ref": ref,
            "saved_id": calendar_factory.bindings[kind, ref]}], datetime.fromisoformat(analysis["time_scope"]["range_start"]),
            datetime.fromisoformat(analysis["time_scope"]["range_end"])))[ref]
    finally:
        case.conn.set_authorizer(None)
    assert analysis["pagination"]["total"] == 402
    assert all(row["window_metrics"]["available_hours"] is not None for row in analysis["resources"])
    assert resource["window_metrics"]["available_hours"] == projected["available_hours"]


def test_streamed_constraints_keep_qualification_type_calendar_and_downtime_issues(dashboard_case):
    case = dashboard_case
    update_schedule_rows(case.conn, 1, start_time="2026-09-09T07:00:00")
    case.conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,skills_declared) VALUES ('DO1',1)")
    case.conn.execute("DELETE FROM OperatorMachine WHERE operator_id='DO1'")
    case.conn.execute("UPDATE OpTypes SET category='external' WHERE op_type_id='DT1'")
    case.conn.commit()
    _, sources = _capture(case)
    facts = sources.facts
    codes = {item["code"] for item in facts.pressure["issues"]}
    assert {"assignment_outside_calendar", "assignment_machine_downtime", "assignment_not_authorized",
            "assignment_work_type_mismatch"} <= codes
    assert all(item["operation_count"] == 1 for item in facts.pressure["issues"])
    # Authorization and explicit skill qualification remain separate domain
    # checks, using the same captured source contract as the previous consumer.
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('DO1','DM1')")
    case.conn.execute("UPDATE OpTypes SET category='internal' WHERE op_type_id='DT1'")
    case.conn.commit()
    _, sources = _capture(case)
    assert "assignment_not_qualified" in {item["code"] for item in sources.facts.pressure["issues"]}


@pytest.mark.parametrize("failure", ["calendar_range_limit", "calendar_fact_limit"])
def test_capture_retains_real_calendar_date_and_source_fact_limits(dashboard_case, monkeypatch, failure):
    case = dashboard_case
    if failure == "calendar_range_limit":
        update_schedule_rows(case.conn, 1, start_time="2010-01-04T08:00:00", end_time="2026-09-09T10:00:00")
        case.conn.commit()
    else:
        def over_budget(*args, **kwargs):
            raise ProjectionLimit("calendar_fact_limit")

        monkeypatch.setattr(CalendarFacts, "assignments", over_budget)
    reader, sources = _capture(case)
    facts = sources.facts
    assert facts.pressure_metrics is not None and facts.pressure_metrics.factory is None
    assert facts.pressure["calendar_state"] == "unavailable"
    assert facts.pressure["issues"][0]["code"] == failure
    assert {item["code"] for item in facts.pressure["issues"]} == {failure, "assignment_calendar_unavailable"}
    if failure == "calendar_fact_limit":
        analysis = reader.analysis(sources, DashboardAnalysisQuery("pressure", size=100))
        assert analysis["issues"][0]["code"] == failure
        assert analysis["resources"]
        for row in analysis["resources"]:
            assert row["reason"] == failure
            assert [item["code"] for item in row["issues"]] == [failure]
            assert [item["code"] for item in row["window_metrics"]["issues"]] == [failure]
            # The snapshot's saved resource name also names the row's window cell.
            assert row["window_metrics"]["label"] == row["label"]
        first_ref = analysis["resources"][0]["resource_ref"]
        days_doc = reader.analysis(sources, DashboardAnalysisQuery("resource_days", resource_ref=first_ref, size=100))
        day_resource = days_doc["resources"][0]
        day_rows = day_resource["days"]
        assert day_rows and all([item["code"] for item in day["issues"]] == [failure] for day in day_rows)
        assert all(day["calendar_state"] == "unavailable" and day["available_hours"] is None for day in day_rows)
        assert all(day["label"] == day_resource["label"] for day in day_rows)


def test_unavailable_work_clears_resource_summary_denominator_hours(dashboard_case, monkeypatch):
    """当实绩种子无法证实导致 work_available=False 时，resource_common 的 available/known_available/denominator_hours 均为 None。"""
    def fail_seed(*args, **kwargs):
        raise ProjectionLimit("execution_report_limit")

    monkeypatch.setattr(plan_occupancy, "load_execution_seed_segments", fail_seed)
    reader, sources = _capture(dashboard_case)
    analysis = reader.analysis(sources, DashboardAnalysisQuery("pressure", size=100))
    for kind in ("machine", "operator"):
        summary = analysis["resource_common"][kind]
        assert summary["available_hours"] is None
        assert summary["known_available_hours"] is None
        assert summary["denominator_hours"] is None
        assert summary["issues"][0]["code"] == "execution_report_limit"


@pytest.mark.parametrize("internal_resources", [False, True])
def test_a_broken_global_policy_day_leaves_only_its_own_days_unknown(dashboard_case, internal_resources):
    """全局日历与资源同按自然日投影：中间一天的全局政策坏了，整段窗口是部分可用，不是整窗不可用。"""
    case = dashboard_case
    resources = {} if internal_resources else {"machine_id": None, "operator_id": None}
    update_schedule_rows(case.conn, 1, start_time="2026-09-09T08:00:00", end_time="2026-09-11T16:00:00", **resources)
    case.conn.execute("INSERT INTO WorkCalendar(date,day_type,efficiency,allow_normal,allow_urgent,periods_json) "
                      "VALUES ('2026-09-10','workday',1,'yes','yes','[{\"start\":\"08:00\",\"day_offset\":0}]')")
    case.conn.commit()
    _, sources = _capture(case)
    assert sources.facts.pressure["calendar_state"] == "partial"


def test_unstreamed_pressure_builds_one_index_and_repeats_identity_gaps(dashboard_case, monkeypatch):
    case = dashboard_case
    update_schedule_rows(case.conn, 1, machine_id=None)
    case.conn.commit()
    index_type, indexes = calendar_capture.ResourceTaskIndex, []

    def resource_task_index(*args, **kwargs):
        indexes.append(index_type(*args, **kwargs))
        return indexes[-1]

    def over_budget(*args, **kwargs):
        raise ProjectionLimit("calendar_fact_limit")

    monkeypatch.setattr(CalendarFacts, "assignments", over_budget)
    monkeypatch.setattr(calendar_capture, "ResourceTaskIndex", resource_task_index)
    reader, sources = _capture(case)
    assert sources.facts.pressure["calendar_state"] == "unavailable"
    assert sources.facts.pressure_metrics is not None and sources.facts.pressure_metrics.factory is None
    assert indexes == [] and sources.facts.pressure_metrics.summaries == {}
    first = reader.analysis(sources, DashboardAnalysisQuery("pressure", size=100))
    # Analysis projects the uncaptured cohort once; a later read reuses those
    # summaries and still reports the same missing machine identity.
    assert first["resource_common"]["machine"]["unknown_workload_count"] == 1
    assert reader.analysis(sources, DashboardAnalysisQuery("pressure", size=100)) == first
    assert len(indexes) == 1 and indexes[0] is sources.facts.pressure_metrics.index


def test_one_streamed_operator_window_supplies_both_priorities(dashboard_case):
    _, sources = _capture(dashboard_case)
    calendar = _calendar_facts(dashboard_case.conn, sources.facts)
    scope = sources.facts.pressure["time_scope"]
    assert sources.facts.pressure_metrics is not None
    factory = sources.facts.pressure_metrics.factory
    assert factory is not None
    ref = next(ref for (kind, ref) in factory.bindings if kind == "operator")
    calls = []

    def lookup(kind, key):
        calls.append((kind, key))
        return dict(factory.iter_resources([{"kind": kind, "ref": ref, "saved_id": key}],
            datetime.fromisoformat(scope["range_start"]), datetime.fromisoformat(scope["range_end"])))[ref]

    constraints = TaskConstraints(calendar, calendar_lookup=lookup, point_calendar=factory.engine)
    row = sources.facts.task_rows[0]
    start, end = (datetime.fromisoformat(row[key]) for key in ("start_time", "end_time"))
    for priority in ("normal", "urgent", "critical", "normal"):
        constraints.check(dict(row, batch_priority=priority), start, end, row_start=start, row_end=end)
    assert calls == [("operator", "DO1")]
    assert [(item["code"], item["operation_count"]) for item in constraints.public()] == [
        ("assignment_machine_downtime", 1)
    ]
    assert dict(constraints.issues) == {"assignment_machine_downtime": {dashboard_case.op}}


@pytest.mark.parametrize("profile_status,is_rest", [("inactive", 0), ("active", 1)])
def test_point_event_calendar_catches_shift_validation_and_business_errors(dashboard_case, profile_status, is_rest):
    case = dashboard_case
    case.conn.execute(
        "INSERT INTO WorkbenchShiftProfiles(profile_id,name,cycle_days,anchor_date,status) "
        "VALUES ('SP-POINT','Point Shift',1,'2026-09-01',?)",
        (profile_status,),
    )
    case.conn.execute(
        "INSERT INTO WorkbenchShiftPatternDays(profile_id,day_offset,is_rest,periods_json) "
        "VALUES ('SP-POINT',0,?,?)",
        (is_rest, "[]" if is_rest else '[{"start":"08:00","end":"16:00","day_offset":0}]'),
    )
    case.conn.execute(
        "INSERT INTO WorkbenchOperatorProfiles(operator_id,shift_profile_id) VALUES ('DO1','SP-POINT')"
    )
    case.conn.commit()
    _, sources = _capture(case)
    assert sources.facts.pressure_metrics is not None
    factory = sources.facts.pressure_metrics.factory
    assert factory is not None
    calendar = _calendar_facts(case.conn, sources.facts)
    constraints = TaskConstraints(calendar, point_calendar=factory.engine)
    row = dict(
        sources.facts.task_rows[0],
        is_point_event=1,
        setup_hours=0.0,
        unit_hours=0.0,
        quantity=2,
        batch_priority="normal",
    )
    at = datetime.fromisoformat(row["start_time"])
    constraints.check(row, at, at, row_start=at, row_end=at)
    assert "assignment_calendar_unavailable" in {item["code"] for item in constraints.public()}


def test_dashboard_capture_consumes_selected_calendar_days_for_earlier_point_before_midnight(dashboard_case, monkeypatch):
    from core.services.workbench.plan.calendar_context import SelectedPlanContext
    from core.services.workbench.plan.read_context import PlanReadContext

    case = dashboard_case
    update_schedule_rows(case.conn, 1, start_time="2026-09-09T08:00:00", end_time="2026-09-10T00:00:00")
    case.conn.commit()
    calendar_ranges = []
    original_calendar = CalendarFacts.calendar
    original_selection = PlanReadContext.calendar_selection

    def record_calendar(self, first_iso, last_iso, operators):
        calendar_ranges.append((first_iso, last_iso))
        return original_calendar(self, first_iso, last_iso, operators)

    def select_with_earlier_point(self, entry, scope):
        selected = original_selection(self, entry, scope)
        point_us = datetime_to_us(datetime(2026, 9, 9, 10, 0))
        point_row = dict(
            selected.rows[0],
            is_point_event=1,
            start_us=point_us,
            end_us=point_us,
            setup_hours=0.0,
            unit_hours=0.0,
            quantity=1,
            batch_priority="normal",
        )
        return SelectedPlanContext(rows=[point_row], window=selected.window, time_scope=selected.time_scope)

    monkeypatch.setattr(CalendarFacts, "calendar", record_calendar)
    monkeypatch.setattr(PlanReadContext, "calendar_selection", select_with_earlier_point)
    _capture(case)
    assert calendar_ranges == [("2026-09-08", "2026-09-09")]
