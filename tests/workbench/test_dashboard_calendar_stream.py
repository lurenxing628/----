"""Large current plans retain calendar facts without a dense resource/date grid."""

from collections import Counter
from datetime import date, datetime, timedelta

import pytest

from core.models.workbench_dashboard import DashboardAnalysisQuery
from core.models.workbench_load_limits import MAX_OCCUPANCY_FRAME_CELLS
from core.services.workbench.dashboard import calendar_capture
from core.services.workbench.dashboard.analysis_projection import project_dashboard_analysis
from core.services.workbench.dashboard.service import WorkbenchDashboardService
from core.services.workbench.facts import resource_projection
from core.services.workbench.facts.archived_calendar import ArchivedCalendar
from core.services.workbench.facts.calendar_facts import CalendarFacts, ProjectionLimit
from core.services.workbench.facts.project_frame import ProjectFrame
from core.services.workbench.facts.resource_frames import UnreadCalendar
from tests.workbench.dashboard_support import NOW
from tests.workbench.dashboard_support import dashboard_case as dashboard_case  # noqa: F401
from tests.workbench.plan_catalog_support import insert_schedule_row, insert_schedule_rows, update_schedule_rows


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
        operation = case.conn.execute("INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_us,setup_us) "
            "VALUES (?,'DB1',?,'DT1','Turning','internal',1800000000,0)", ("DOP" + str(index), index)).lastrowid
        extra_items.append({
            "op_id": operation,
            "machine_id": machine,
            "operator_id": operator,
            "start_time": low.isoformat(),
            "end_time": high.isoformat(),
        })
    insert_schedule_rows(case.conn, 1, extra_items)
    case.conn.commit()


def test_over_40000_resource_dates_keep_complete_sources_and_current_resource_capacity(dashboard_case, monkeypatch):
    case = dashboard_case
    _large_plan(case)
    case.conn.execute("UPDATE Operators SET max_concurrent_machines = 2")
    case.conn.commit()
    calls, original = Counter(), calendar_capture.calendar_from_sources

    def factory(*args, **kwargs):
        result = original(*args, **kwargs)
        assert result is not None
        project = result.project

        def tracked(resources, start, end, **options):
            for resource in resources:
                calls[resource["kind"], resource["saved_id"]] += 1
            return project(resources, start, end, **options)

        monkeypatch.setattr(result, "project", tracked)
        return result

    monkeypatch.setattr(calendar_capture, "calendar_from_sources", factory)
    reader, sources = _capture(case)
    facts = sources.facts
    assert "resource_pressure" not in facts.raw
    assert facts.pressure["calendar_state"] == "available"
    assert facts.pressure["issues"] == [] and "resources" not in facts.pressure
    assert facts.pressure_metrics is not None
    calendar_factory = facts.pressure_metrics.calendar
    assert isinstance(calendar_factory, ArchivedCalendar)
    assert len(calendar_factory.records["machine"]) == len(calendar_factory.records["operator"]) == 201
    # 默认 200,000 格帧预算下 402 个资源 × 百日一次整窗投影完成，每个资源的日历只投影一次，快照关闭后零 SQL 离线可用。
    assert len(calls) == 402 and set(calls.values()) == {1}
    # Analysis remains usable after the source snapshot closes. No current
    # SQL read is needed to recover capacity from this complete capture.
    case.conn.set_authorizer(lambda *_: 1)
    try:
        analysis = project_dashboard_analysis(sources.facts, query=DashboardAnalysisQuery("pressure", size=100))
        by_kind = {}
        page_doc, number = analysis, 1
        while len(by_kind) < 2:
            for row in page_doc["resources"]:
                by_kind.setdefault(row["kind"], row)
            if len(by_kind) == 2 or number >= page_doc["pagination"]["pages"]:
                break
            number += 1
            page_doc = project_dashboard_analysis(sources.facts, query=DashboardAnalysisQuery("pressure", number=number, size=100))
        assert set(by_kind) == {"machine", "operator"}
        machine_row, operator_row = by_kind["machine"], by_kind["operator"]
        (_, projected_machine), (_, projected_operator) = calendar_factory.project(
            [{"kind": row["kind"], "ref": row["resource_ref"],
              "saved_id": calendar_factory.bindings[row["kind"], row["resource_ref"]]}
             for row in (machine_row, operator_row)],
            datetime.fromisoformat(analysis["time_scope"]["range_start"]),
            datetime.fromisoformat(analysis["time_scope"]["range_end"]),
        ).resources
    finally:
        case.conn.set_authorizer(None)
    assert analysis["pagination"]["total"] == 402
    assert all(row["window_metrics"]["available_hours"] is not None for row in analysis["resources"])
    assert projected_machine["available_hours"] > 0 and projected_operator["available_hours"] > 0
    assert machine_row["window_metrics"]["available_hours"] == projected_machine["available_hours"]
    assert operator_row["window_metrics"]["available_hours"] == 2 * projected_operator["available_hours"]


def _occupancy_cells(scoped):
    """Each occupancy frame's cells as the kernel returned them: ``(window cells, natural-day cells)``."""
    frames, original = [], ProjectFrame.run

    def run(frame):
        response = original(frame)
        if response.occ_subject_facts:
            frames.append((len(response.occ_cells), len(response.occ_day_cells)))
        return response

    scoped.setattr(ProjectFrame, "run", run)
    return frames


def test_frame_budget_streams_resource_windows_in_batches_with_the_same_facts(dashboard_case, monkeypatch):
    """帧预算压到 1000 格：402 个资源 × 101 天的窗口分成多帧逐批测量，每帧不超预算；下一批装不下时才放掉前面的批，
    最后一批留在索引上供逐日明细复用。资源压力的每一页与逐日明细和一帧测完时逐字段相同。"""
    case = dashboard_case
    _large_plan(case)
    case.conn.execute("UPDATE Operators SET max_concurrent_machines = 2")
    case.conn.commit()

    def read(budget, day_refs):
        resident, batches, measure = [], [], resource_projection.measure_frame

        def measure_and_count(calendar, items):
            # 每帧测的资源，与测完后这个索引上驻留着的单元格数。
            measure(calendar, items)
            batches.append({(resource["kind"], resource["ref"]) for _index, resource, _need in items})
            resident.append(items[0][0].resident_cells())

        with monkeypatch.context() as scoped:
            for module in (resource_projection, calendar_capture):
                scoped.setattr(module, "MAX_OCCUPANCY_FRAME_CELLS", budget)
            scoped.setattr(resource_projection, "measure_frame", measure_and_count)
            frames = _occupancy_cells(scoped)
            reader, sources = _capture(case)
            kept = dict(sources.facts.pressure_metrics.index.measured)
            captured = len(frames)
            pages = [project_dashboard_analysis(sources.facts, query=DashboardAnalysisQuery("pressure", number=number, size=100))
                     for number in range(1, 6)]
            days = [project_dashboard_analysis(sources.facts, query=DashboardAnalysisQuery("resource_days", resource_ref=ref, number=2, size=50))
                    for ref in day_refs(batches)]
        return pages + days, frames[captured:], (frames[:captured], resident[:captured], batches[:captured], kept)

    # 逐日明细读两台：最先那批里的一台（已放掉，要重测这一页）与最后那批里的一台（还驻留，直接复用）。
    streamed, streamed_days, (streamed_frames, resident, batches, kept) = read(
        1000, lambda batches: [min(batches[0])[1], min(batches[-1])[1]])
    day_refs = [page["resources"][0]["resource_ref"] for page in streamed[5:]]
    whole, whole_days, (whole_frames, _resident, whole_batches, whole_kept) = read(
        MAX_OCCUPANCY_FRAME_CELLS, lambda _batches: day_refs)
    rows = [row for page in whole[:5] for row in page["resources"]]
    # 101 个自然日里 73 个工作日，每天 8 小时班（设备 K=1，人员 K=2）。
    assert len(rows) == 402 and Counter(
        (row["kind"], row["window_metrics"]["available_hours"]) for row in rows
    ) == {("machine", 73 * 8): 201, ("operator", 73 * 8 * 2): 201}
    assert [len(page["resources"][0]["days"]) for page in whole[5:] + streamed[5:]] == [50] * 4
    day_kinds = set()
    for page in whole[5:]:
        resource = page["resources"][0]
        kind = resource["kind"]
        day_kinds.add(kind)
        avail = [day["available_hours"] for day in resource["days"]]
        workday_hours = 8.0 if kind == "machine" else 16.0
        assert set(avail) == {0.0, workday_hours}
    assert day_kinds == {"machine", "operator"}
    # 首屏一帧测完 402 个整窗格与 402 × 101 个逐日格，全部留在索引上：两页逐日明细都不再进内核。
    assert whole_frames == [(402, 402 * 101)] and len(whole_batches[0]) == len(whole_kept) == 402
    assert whole_days == []
    assert len(streamed_frames) > 40 and all(cells + days <= 1000 for cells, days in streamed_frames)
    assert [sum(column) for column in zip(*streamed_frames)] == [402, 402 * 101]
    # 下一批装不下才放掉前面的批：驻留从不超过一帧预算，最后一批测完后仍留着，前面各批都已放掉。
    assert max(resident) <= 1000 and resident[-1] == sum(len(measured.cells) for measured in kept.values())
    assert set(kept) == batches[-1] and batches[0].isdisjoint(kept)
    # 已放掉的那台重测请求的 50 天；仍驻留的那台不再进内核。
    assert streamed_days == [(50, 0)]
    assert streamed == whole


def test_unread_calendar_measures_one_cell_per_resource_however_long_the_window(dashboard_case, monkeypatch):
    """日历跨度超过 3660 天没读：六千多个自然日一个也不展开。首屏每个资源只测 1 个整窗格，逐日明细的总数按天数算出，
    只测、只列所请求那一页的日子。"""
    case = dashboard_case
    update_schedule_rows(case.conn, 1, start_time="2010-01-04T08:00:00", end_time="2026-09-09T10:00:00")
    case.conn.commit()
    frames = _occupancy_cells(monkeypatch)
    reader, sources = _capture(case)
    assert sources.facts.pressure["issues"][0]["code"] == "calendar_range_limit"
    pressure = project_dashboard_analysis(sources.facts, query=DashboardAnalysisQuery("pressure", size=100))
    rows = pressure["resources"]
    assert sorted(row["kind"] for row in rows) == ["machine", "operator"] and frames == [(2, 0)]
    assert all(row["window_metrics"]["unknown_days"] == (date(2026, 9, 9) - date(2010, 1, 4)).days + 1
               and row["window_metrics"]["span_occupied_hours"] > 0 for row in rows)
    page = project_dashboard_analysis(sources.facts, query=DashboardAnalysisQuery("resource_days", resource_ref=rows[0]["resource_ref"],
                                                           number=3, size=7))
    days = page["resources"][0]["days"]
    assert page["pagination"]["total"] == page["pagination"]["totals"]["resource_days"] == (
        date(2026, 9, 9) - date(2010, 1, 4)).days + 1
    assert [day["date"] for day in days] == [(date(2010, 1, 18) + timedelta(days=offset)).isoformat()
                                             for offset in range(7)]
    assert all(day["calendar_state"] == "unavailable" and day["span_occupied_hours"] == 24 for day in days)
    assert frames == [(2, 0), (7, 0)]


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
    assert facts.pressure_metrics is not None and isinstance(facts.pressure_metrics.calendar, UnreadCalendar)
    assert facts.pressure["calendar_state"] == "unavailable"
    assert facts.pressure["issues"][0]["code"] == failure
    assert {item["code"] for item in facts.pressure["issues"]} == {failure, "assignment_calendar_unavailable"}
    # 两种原因同一种降级：没有日历原料时首屏不测资源，分析按需测占用、把各资源的日历折成未知。
    assert facts.pressure_metrics._index is None and facts.pressure_metrics.summaries == {}
    analysis = project_dashboard_analysis(sources.facts, query=DashboardAnalysisQuery("pressure", size=100))
    assert analysis["issues"][0]["code"] == failure
    assert analysis["resources"]
    for row in analysis["resources"]:
        assert row["reason"] == failure
        assert [item["code"] for item in row["issues"]] == [failure]
        assert [item["code"] for item in row["window_metrics"]["issues"]] == [failure]
        # The snapshot's saved resource name also names the row's window cell.
        assert row["window_metrics"]["label"] == row["label"]
        # 日历未知不让占用未知：两种原因下安排跨度照常测出，只有落在班内的部分算不出。
        assert row["window_metrics"]["span_occupied_hours"] > 0 and row["window_metrics"]["occupied_hours"] is None
    first_ref = analysis["resources"][0]["resource_ref"]
    days_doc = project_dashboard_analysis(sources.facts, query=DashboardAnalysisQuery("resource_days", resource_ref=first_ref, size=100))
    day_resource = days_doc["resources"][0]
    day_rows = day_resource["days"]
    assert day_rows and all([item["code"] for item in day["issues"]] == [failure] for day in day_rows)
    assert all(day["calendar_state"] == "unavailable" and day["available_hours"] is None for day in day_rows)
    assert all(day["label"] == day_resource["label"] for day in day_rows)


def test_an_unconfirmed_shift_day_leaves_only_its_own_day_unknown(dashboard_case):
    """人员绑定的班次档已停用、只有前后两天配了个人日历：中间那天班表确认不了，整段窗口是部分可用，不是整窗不可用。"""
    case = dashboard_case
    update_schedule_rows(case.conn, 1, start_time="2026-09-09T08:00:00", end_time="2026-09-11T16:00:00")
    case.conn.execute("INSERT INTO WorkbenchShiftProfiles(profile_id,name,cycle_days,anchor_date,status) "
                      "VALUES ('SP-OFF','Retired Shift',1,'2026-09-01','inactive')")
    case.conn.execute("INSERT INTO WorkbenchShiftPatternDays(profile_id,day_offset,is_rest,periods_json) "
                      "VALUES ('SP-OFF',0,0,'[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]')")
    case.conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,shift_profile_id) VALUES ('DO1','SP-OFF')")
    for day in ("2026-09-09", "2026-09-11"):
        case.conn.execute("INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency_bp,allow_normal,allow_urgent,"
                          "periods_json) VALUES ('DO1',?,'workday',10000,'yes','no',"
                          "'[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]')", (day,))
    case.conn.commit()
    reader, sources = _capture(case)
    assert sources.facts.pressure["calendar_state"] == "partial"
    rows = project_dashboard_analysis(sources.facts, query=DashboardAnalysisQuery("pressure", size=100))["resources"]
    assert sorted((row["kind"], row["unknown_days"]) for row in rows) == [("machine", 0), ("operator", 1)]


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
    assert sources.facts.pressure_metrics is not None
    assert isinstance(sources.facts.pressure_metrics.calendar, UnreadCalendar)
    assert indexes == [] and sources.facts.pressure_metrics.summaries == {}
    first = project_dashboard_analysis(sources.facts, query=DashboardAnalysisQuery("pressure", size=100))
    # Analysis projects the uncaptured cohort once; a later read reuses those
    # summaries and still reports the same missing machine identity.
    assert first["resource_common"]["machine"]["unknown_workload_count"] == 1
    assert project_dashboard_analysis(sources.facts, query=DashboardAnalysisQuery("pressure", size=100)) == first
    assert len(indexes) == 1 and indexes[0] is sources.facts.pressure_metrics.index


def test_capture_checks_the_window_rows_against_the_captured_calendar_once(dashboard_case):
    """值班台按捕获的班表核一次窗口内在用行：默认样例只在停机里，只报停机一条、计 1 道工序。"""
    _, sources = _capture(dashboard_case)
    assert [(item["code"], item["operation_count"]) for item in sources.facts.pressure["issues"]] == [
        ("assignment_machine_downtime", 1)]


def _point_operation(case, at, *, op_id=None):
    """A zero-effort operation of the plan's batch arranged as a point event at ``at``: the plan's operation ``op_id``
    rearranged as one, or (``op_id`` None) a new operation added to the plan."""
    if op_id is None:
        op_id = case.conn.execute("INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,"
                                  "unit_us,setup_us) VALUES ('DOPP','DB1',2,'DT1','Turning','internal',0,0)").lastrowid
        insert_schedule_row(case.conn, 1, op_id, at, at, machine_id="DM1", operator_id="DO1")
        return
    case.conn.execute("UPDATE BatchOperations SET unit_us=0, setup_us=0 WHERE id=?", (op_id,))
    case.conn.execute("UPDATE Schedule SET unit_us=0, setup_us=0 WHERE version=1 AND op_id=?", (op_id,))
    update_schedule_rows(case.conn, 1, where="op_id = ?", params=(op_id,), start_time=at, end_time=at)


@pytest.mark.parametrize("profile_status,is_rest,code", [
    ("inactive", 0, "assignment_calendar_unavailable"),
    ("active", 1, "assignment_outside_calendar"),
])
def test_point_event_calendar_catches_shift_validation_and_business_errors(dashboard_case, profile_status, is_rest,
                                                                          code):
    """点事件同样核人员班次：计划唯一的工序是 09-09 08:00 的点工序（计划窗口是含末端点的点窗口）。绑定的班次档停用时
    班表无法确认（日历不可用）；班次档有效但这天休息时点落在班外。"""
    case = dashboard_case
    _point_operation(case, "2026-09-09T08:00:00", op_id=case.op)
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
    assert [(item["code"], item["operation_count"]) for item in sources.facts.pressure["issues"]] == [(code, 1)]


def test_dashboard_capture_consumes_selected_calendar_days_for_earlier_point_before_midnight(dashboard_case, monkeypatch):
    """计划窗口止于午夜（09-10 00:00 不含）：窗口前段 10:00 的点工序只读窗口自己的策略日，09-10 不读；点落在班内，
    只有跨班、压停机的那道正时长工序报问题。"""
    case = dashboard_case
    update_schedule_rows(case.conn, 1, start_time="2026-09-09T08:00:00", end_time="2026-09-10T00:00:00")
    _point_operation(case, "2026-09-09T10:00:00")
    case.conn.commit()
    calendar_ranges = []
    original_calendar = CalendarFacts.calendar

    def record_calendar(self, first_iso, last_iso, operators):
        calendar_ranges.append((first_iso, last_iso))
        return original_calendar(self, first_iso, last_iso, operators)

    monkeypatch.setattr(CalendarFacts, "calendar", record_calendar)
    _, sources = _capture(case)
    assert calendar_ranges == [("2026-09-08", "2026-09-09")]
    assert sorted((item["code"], item["operation_count"]) for item in sources.facts.pressure["issues"]) == [
        ("assignment_machine_downtime", 1), ("assignment_outside_calendar", 1)]
