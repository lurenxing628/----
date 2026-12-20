"""Saved identity, calendar versions and known/unknown day coverage contracts."""

import json
from collections import Counter
from contextlib import nullcontext
from datetime import date, datetime

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models import calendar_periods
from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_decision_history import admit_history_query
from core.services.workbench.facts import calendar_inputs
from core.services.workbench.facts.archived_calendar import (
    ArchivedCalendar,
    archived_calendar_tables,
    public_archived_calendar,
)
from core.services.workbench.facts.calendar_days import MEASURES, CalendarDayQueries, epoch_day
from core.services.workbench.facts.calendar_facts import CalendarFacts
from core.services.workbench.facts.calendar_inputs import facts_calendar_encoder
from core.services.workbench.facts.current_resource_calendar import calendar_from_sources
from core.services.workbench.facts.production_capture import (
    ProductionFactsCapture,
    resolve_active_scope,
)
from core.services.workbench.facts.project_frame import ProjectFrame
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.history.reading import HistoryReader
from core.services.workbench.history_entries.catalog import read_history_snapshot_context
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.local_datetime import LocalWindow, datetime_to_us
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.decision_history_support import compare_conditions
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401

MACHINE, OPERATOR = "a" * 48, "b" * 48
RESOURCES = [{"kind": "machine", "ref": MACHINE, "saved_id": "M1"},
             {"kind": "operator", "ref": OPERATOR, "saved_id": "O1"}]


def archive(version=50):
    """The calendar tables ``ArchivedCalendar`` reads, with named rows."""
    return {"SchemaVersion": [{"id": 1, "version": version}],
        "WorkbenchEntityRefs": [{"kind": kind, "ref": ref, "entity_key": key, "active": 1}
                                for kind, ref, key in (("machine", MACHINE, "M1"), ("operator", OPERATOR, "O1"))],
        "Machines": [{"machine_id": "M1", "name": "保存的设备", "status": "active"}],
        "Operators": [{"operator_id": "O1", "name": "保存的人员", "status": "active", "max_concurrent_machines": 1}],
        "WorkCalendar": [], "OperatorCalendar": [], "MachineDowntimes": [],
        "WorkbenchOperatorProfiles": [], "WorkbenchShiftProfiles": [], "WorkbenchShiftPatternDays": [],
        "WorkbenchCalendarDefaults": []}


def scoped_archive(conn, batch_refs=()):
    """A run archive captured as admission captures it: bound to the selected batches' active closure first."""
    capture = ProductionFactsCapture(conn)
    capture.bind_scope(resolve_active_scope(conn, batch_refs=batch_refs))
    return capture.scoped_archive(capture.prepare_scoped_archive(batch_refs, baseline_version=None, busy_operations={}))


def downtime(start, end, status="active"):
    return {"machine_id": "M1", "start_us": datetime_to_us(datetime.fromisoformat(start)),
            "end_us": datetime_to_us(datetime.fromisoformat(end)), "status": status}


def day(key, start="08:00", end="16:00", *, efficiency_bp=10000, normal="yes", urgent="yes", operator=None):
    periods_json = f'[{{"start":"{start}","end":"{end}","day_offset":0}}]'
    row = {"date": key, "day_type": "workday", "efficiency_bp": efficiency_bp, "allow_normal": normal, "allow_urgent": urgent,
           "remark": None, "periods_json": periods_json}
    if operator is not None:
        row["operator_id"] = operator
    return row


def by_ref(projection):
    return {resource["ref"]: calendar for resource, calendar in projection.resources}


def project(saved, start="2026-10-12T00:00:00", end="2026-10-13T00:00:00", resources=RESOURCES):
    return by_ref(ArchivedCalendar(saved, source_ref="saved-calendar-ref").project(
        resources, datetime.fromisoformat(start), datetime.fromisoformat(end)))


def test_saved_calendar_defaults_and_domain_default_periods():
    modern = archive()
    new = project(modern)[MACHINE]
    assert new["available_hours"] == pytest.approx(22 / 3, abs=1e-6)
    assert len(new["windows"]) == 2
    resources = project(modern)
    assert resources[OPERATOR]["windows"] == resources[MACHINE]["windows"]
    assert resources[OPERATOR]["basis"] == "personal_or_operator_shift_calendar"
    assert all(row["provenance"] == "domain_default" for row in resources[OPERATOR]["windows"])
    assert resources[MACHINE]["days"][0]["downtime_scope_hours"] == 0.0
    assert resources[MACHINE]["days"][0]["downtime_available_hours"] == 0.0
    modern["WorkbenchCalendarDefaults"] = [{"singleton": 1, "periods_json":
        '[{"start":"09:00","end":"12:00","day_offset":0},{"start":"14:00","end":"18:00","day_offset":0}]'}]
    assert project(modern)[MACHINE]["available_hours"] == 7


def test_night_tail_priority_overlay_and_downtime_use_exact_half_open_window():
    saved = archive()
    saved["WorkCalendar"] = [day("2026-10-12", "22:00", "06:00", efficiency_bp=5000),
                             day("2026-10-13", "05:00", "05:30", normal="no")]
    saved["MachineDowntimes"] = [
        downtime("2026-10-13T04:30:00", "2026-10-13T05:15:00"),
        downtime("2026-10-13T00:00:00", "2026-10-14T00:00:00", "cancelled"),
        downtime("2026-10-14T00:00:00", "2026-10-15T00:00:00")]
    result = project(saved, "2026-10-13T04:00:00", "2026-10-13T06:00:00")[MACHINE]
    assert result["available_hours"] == 1.25
    assert result["effective_hours"] == 0.75
    assert result["normal_available_hours"] == 1 and result["urgent_available_hours"] == 1.25
    assert [(row["start"], row["end"]) for row in result["windows"]] == [
        (datetime(2026, 10, 13, 4, 0), datetime(2026, 10, 13, 4, 30)),
        (datetime(2026, 10, 13, 5, 15), datetime(2026, 10, 13, 5, 30)),
        (datetime(2026, 10, 13, 5, 30), datetime(2026, 10, 13, 6, 0))]


def test_old_downtime_history_and_cancelled_rows_are_not_downtime_of_the_window():
    saved = archive()
    saved["MachineDowntimes"] = [downtime("2020-01-01T08:00:00", "2020-01-01T09:00:00") for _ in range(100)] + [
        downtime("2026-10-15T08:00:00", "2026-10-15T09:00:00", "cancelled")]
    calendar = ArchivedCalendar(saved)
    # 窗口之外的历史停机不进窗口，已取消的不算停机。
    result = by_ref(calendar.project(RESOURCES[:1], datetime(2026, 10, 12), datetime(2026, 10, 16)))[MACHINE]
    assert [row["state"] for row in result["days"]] == ["available"] * 4
    assert result["days"][-1]["downtime_scope_hours"] == 0.0 and result["days"][-1]["downtime_windows"] == []


def test_microsecond_calendar_preserves_device_and_person_hours():
    saved = archive()
    saved["WorkCalendar"] = [day("2026-10-12", efficiency_bp=5000)]
    start, pause, resume, end = ["2026-10-12T08:00:00." + str(value).zfill(6) for value in range(4)]
    saved["MachineDowntimes"] = [downtime(pause, resume)]
    calendars = project(saved, start, end)
    unit = 1e-6 / 3600.0
    for ref, duration in ((MACHINE, 2), (OPERATOR, 3)):
        calendar = calendars[ref]
        for mode in ("", "normal_", "urgent_"):
            for measure, factor in (("available_hours", 1), ("effective_hours", 0.5)):
                field = mode + measure
                assert calendar[field] == calendar["days"][0][field]
                assert calendar[field] == pytest.approx(duration * unit * factor, rel=1e-12, abs=0)
        for field in ("downtime_scope_hours", "downtime_available_hours"):
            assert calendar["days"][0][field] == pytest.approx(unit if ref == MACHINE else 0, rel=1e-12, abs=0)


def test_saved_personal_override_and_rotating_rest_keep_operator_capacity():
    saved = archive()
    tables = saved
    tables["WorkbenchCalendarDefaults"] = [{"singleton": 1, "periods_json":
        '[{"start":"08:00","end":"16:00","day_offset":0}]'}]
    tables["WorkbenchOperatorProfiles"] = [{"operator_id": "O1", "shift_profile_id": "NIGHT"}]
    tables["WorkbenchShiftProfiles"] = [{"profile_id": "NIGHT", "anchor_date": "2026-10-12", "cycle_days": 2, "status": "active"}]
    tables["WorkbenchShiftPatternDays"] = [
        {"profile_id": "NIGHT", "day_offset": 0, "is_rest": 0,
         "periods_json": '[{"start":"22:00","end":"06:00","day_offset":0}]'},
        {"profile_id": "NIGHT", "day_offset": 1, "is_rest": 1,
         "periods_json": "[]"}]
    tail = project(saved, "2026-10-13T00:00:00", "2026-10-13T06:00:00")[OPERATOR]
    assert tail["available_hours"] == 6 and tail["windows"][0]["provenance"] == "domain_default_operator_shift"
    rest = project(saved, "2026-10-13T08:00:00", "2026-10-13T16:00:00")[OPERATOR]
    assert rest["state"] == "available" and rest["windows"] == [] and rest["available_hours"] == 0
    tables["OperatorCalendar"] = [day("2026-10-13", "09:00", "12:00", efficiency_bp=2500, normal="no", operator="O1")]
    tables["WorkbenchShiftProfiles"][0]["status"] = "inactive"
    personal = project(saved, "2026-10-13T09:00:00", "2026-10-13T12:00:00")[OPERATOR]
    assert personal["state"] == "available" and personal["available_hours"] == 3
    assert personal["effective_hours"] == 0.75 and personal["normal_available_hours"] == 0
    assert personal["windows"][0]["provenance"] == "personal_calendar"
    tables["WorkbenchOperatorProfiles"] = []
    tables["OperatorCalendar"] = [day("2026-10-12", "22:00", "06:00", operator="O1")]
    personal_tail = project(saved, "2026-10-13T00:00:00", "2026-10-13T06:00:00")[OPERATOR]
    assert personal_tail["available_hours"] == 6
    assert personal_tail["windows"][0]["provenance"] == "personal_calendar"


def test_days_of_an_inactive_shift_are_unknown_while_personal_overrides_stay_known():
    saved = archive()
    saved["WorkbenchOperatorProfiles"] = [{"operator_id": "O1", "shift_profile_id": "S"}]
    saved["WorkbenchShiftProfiles"] = [{"profile_id": "S", "anchor_date": "2026-10-12", "cycle_days": 1,
                                        "status": "inactive"}]
    saved["WorkbenchShiftPatternDays"] = [{"profile_id": "S", "day_offset": 0, "is_rest": 0,
                                           "periods_json": '[{"start":"09:00","end":"17:00","day_offset":0}]'}]
    saved["OperatorCalendar"] = [day(key, operator="O1") for key in ("2026-10-12", "2026-10-15")]
    calendars = project(saved, "2026-10-12T00:00:00", "2026-10-16T00:00:00")
    result = calendars[OPERATOR]
    assert result["state"] == "partial" and result["available_hours"] is None and result["windows"] is None
    assert [row["state"] for row in result["days"]] == ["available", "unavailable", "unavailable", "available"]
    assert (result["known_days"], result["unknown_days"]) == (2, 2)
    assert [row["provenance"] for row in result["known_windows"]] == ["personal_calendar"] * 2
    assert [item["policy_date"] for item in result["issues"]] == ["2026-10-13", "2026-10-14"]
    assert calendars[MACHINE]["state"] == "available"


def _night_before_an_invalid_day():
    """O1 绑着停用的班次档（每天策略失效），只有 10-12 的个人日历是跨零点的夜班 22:00–06:00；M1 走全局领域默认。"""
    saved = archive()
    saved["WorkbenchOperatorProfiles"] = [{"operator_id": "O1", "shift_profile_id": "S"}]
    saved["WorkbenchShiftProfiles"] = [{"profile_id": "S", "anchor_date": "2026-10-12", "cycle_days": 1,
                                        "status": "inactive"}]
    saved["WorkbenchShiftPatternDays"] = [{"profile_id": "S", "day_offset": 0, "is_rest": 0,
                                           "periods_json": '[{"start":"09:00","end":"17:00","day_offset":0}]'}]
    saved["OperatorCalendar"] = [day("2026-10-12", "22:00", "06:00", operator="O1")]
    return ArchivedCalendar(saved)


TAIL_WINDOW = (datetime(2026, 10, 12), datetime(2026, 10, 14))


def test_an_invalid_day_keeps_the_proven_night_tail_while_its_whole_day_stays_unknown():
    """10-13 的策略失效：整日仍不可用（六项未知、整窗没有 windows），但 10-12 夜班跨过零点的 00:00–06:00 是已证班段，
    留在这一天和整窗的 known_windows 里，公开出口同样保留。"""
    (_resource, result), = _night_before_an_invalid_day().project(RESOURCES[1:], *TAIL_WINDOW).resources
    night, invalid = result["days"]
    assert [(row["start"], row["end"], row["policy_date"], row["provenance"]) for row in invalid["known_windows"]] == [
        (datetime(2026, 10, 13), datetime(2026, 10, 13, 6), "2026-10-12", "personal_calendar")]
    assert [(row["start"], row["end"]) for row in result["known_windows"]] == [
        (datetime(2026, 10, 12, 22), datetime(2026, 10, 13)), (datetime(2026, 10, 13), datetime(2026, 10, 13, 6))]
    assert (night["state"], night["available_hours"]) == ("available", 2)
    assert invalid["state"] == "unavailable" and [item["policy_date"] for item in invalid["issues"]] == ["2026-10-13"]
    assert all(invalid[key] is None and result[key] is None for key in MEASURES)
    assert (result["state"], result["windows"], result["known_days"], result["unknown_days"]) == ("partial", None, 1, 1)
    public = public_archived_calendar(result)
    assert public["windows"] is None
    assert [(row["start"], row["end"], row["efficiency"]) for row in public["days"][1]["known_windows"]] == [
        ("2026-10-13T00:00:00", "2026-10-13T06:00:00", 1)]
    assert [row["end"] for row in public["known_windows"]] == ["2026-10-13T00:00:00", "2026-10-13T06:00:00"]


def test_history_conditions_compare_the_proven_tail_of_an_unknown_day(candidate_case):
    """历史生产条件逐日比对时，未知日只是自己的窗口与有效工时未知：前一日跨入的已证尾段照样成行比对。

    O2 能上 M1、绑着停用的班次档（每天策略失效），只有 09-12 的个人日历是跨零点的夜班 22:00–06:00；两次真实排产之间
    只把这条夜班的效率从 1 改成 0.5。"""
    case = candidate_case
    conn = case.conn
    conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Night operator')")
    conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M1')")
    conn.execute("INSERT INTO WorkbenchShiftProfiles(profile_id,name,anchor_date,cycle_days,status) "
                 "VALUES ('S','Retired shift','2026-09-12',1,'inactive')")
    conn.execute("INSERT INTO WorkbenchShiftPatternDays(profile_id,day_offset,is_rest,periods_json) VALUES ('S',0,0,?)",
                 ('[{"start":"09:00","end":"17:00","day_offset":0}]',))
    conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,shift_profile_id) VALUES ('O2','S')")
    conn.execute("INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency_bp,allow_normal,allow_urgent,"
                 "periods_json) VALUES ('O2','2026-09-12','workday',10000,'yes','yes',?)",
                 ('[{"start":"22:00","end":"06:00","day_offset":0}]',))
    conn.commit()
    run_refs = []
    for key, efficiency_bp in (("run-request-tail-0001", 10000), ("run-request-tail-0002", 5000)):
        conn.execute("UPDATE OperatorCalendar SET efficiency_bp=? WHERE operator_id='O2'", (efficiency_bp,))
        conn.commit()
        accepted = case.accept(key=key)
        executed = WorkbenchRunWorker(conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
        assert executed["state"] == "complete", executed
        run_refs.append(executed["run_ref"])
    with TransactionManager(conn).transaction(), candidate_read_snapshot(conn):
        _, _, anchors = read_history_snapshot_context(
            conn, admit_history_query({}, strict_json=True)[0], ["run:" + ref for ref in run_refs])
        reader = HistoryReader(conn, common_window=None)
        before, after = (reader.read(anchors["run:" + ref]) for ref in run_refs)
    window = LocalWindow(datetime(2026, 9, 12), datetime(2026, 9, 14), end_inclusive=False)
    rows = {(row["entity"]["key"], row["field"]): row
            for row in compare_conditions(before, after, window)["conditions"]["rows"]
            if row["category"] == "calendar_downtime"}
    unknown_day = case.ref("operator", "O2") + ":day:2026-09-13"
    tail = {field: row for (key, field), row in rows.items()
            if key == unknown_day + ":window:2026-09-13T00:00:00:2026-09-13T06:00:00"}
    assert {field: row["state"] for field, row in tail.items()} == {
        "start": "equal", "end": "equal", "efficiency": "different", "allow_normal": "equal", "allow_urgent": "equal"}
    assert all(row[side]["state"] == "known" for row in tail.values() for side in ("before", "after"))
    assert (tail["start"]["before"]["value"], tail["end"]["before"]["value"]) == (
        "2026-09-13T00:00:00", "2026-09-13T06:00:00")
    assert (tail["efficiency"]["before"]["value"], tail["efficiency"]["after"]["value"]) == (1, 0.5)
    for key in ((unknown_day, "effective_hours"), ("windows:" + unknown_day, "availability")):
        assert rows[key]["state"] == "unknown"
        assert (rows[key]["before"]["state"], rows[key]["after"]["state"]) == ("unknown", "unknown")


def test_a_projection_for_day_states_only_has_no_measure_downtime_or_window_key():
    """只看日期状态的读取（``need_pieces=False``）不出任何窗口键，不拿空列表冒充当日没有班段，也不出六项容量与停机时长；
    其余的日期状态、计数、身份与问题和要明细时逐项一致，缺记录的资源与全局日历也一样。"""
    calendar = _night_before_an_invalid_day()
    resources = RESOURCES + [{"kind": "machine", "ref": "c" * 48, "saved_id": None}]
    detailed, bare = (calendar.project(resources, *TAIL_WINDOW, include_global=True, need_pieces=need_pieces)
                      for need_pieces in (True, False))
    detail_keys = {"windows", "known_windows", "downtime_windows", "downtime_scope_hours", "downtime_available_hours",
                   *MEASURES}

    def strip(value):
        return {key: item for key, item in value.items() if key not in detail_keys}

    pairs = [(detailed.global_calendar, bare.global_calendar)] + [
        (full, plain) for (_r, full), (_s, plain) in zip(detailed.resources, bare.resources)]
    assert len(pairs) == 4 and [plain["state"] for _full, plain in pairs] == [
        "available", "available", "partial", "unavailable"]
    for full, plain in pairs:
        assert {"windows", "known_windows", *MEASURES} <= set(full) and not detail_keys & set(plain)
        assert len(plain["days"]) == len(full["days"]) == 2
        assert all({"known_windows", *MEASURES} <= set(row) for row in full["days"])
        assert not any(detail_keys & set(row) for row in plain["days"])
        assert [strip(row) for row in plain["days"]] == [strip(row) for row in full["days"]]
        assert strip(dict(plain, days=None)) == strip(dict(full, days=None))
    # 已知资源日的停机时长与停机窗口只在明细读取里给。
    (_machine, machine), = [(resource, value) for resource, value in detailed.resources if resource["ref"] == MACHINE]
    assert all({"downtime_scope_hours", "downtime_available_hours", "downtime_windows"} <= set(row)
               for row in machine["days"])


def test_resource_window_over_3660_days_is_rejected():
    with pytest.raises(WorkbenchCommandRejected) as exc:
        project(archive(), "2020-01-01T00:00:00", "2031-01-01T00:00:00")
    assert exc.value.status == 422


def test_saved_archive_and_its_stored_copy_never_read_live_calendars(candidate_case):
    case = candidate_case
    saved = scoped_archive(case.conn)
    stored = json.loads(content_text(saved))
    resources = [{"kind": kind, "ref": case.ref(kind, key), "saved_id": key}
                 for kind, key in (("machine", "M1"), ("operator", "O1"))]
    case.conn.execute("UPDATE Machines SET status='inactive' WHERE machine_id='M1'")
    case.conn.execute("UPDATE WorkbenchCalendarDefaults SET periods_json=?",
                      ('[{"start":"09:00","end":"12:00","day_offset":0}]',))
    case.conn.commit()
    case.conn.execute("BEGIN")
    current_snapshot = archived_calendar_tables(scoped_archive(case.conn))
    case.conn.rollback()
    saved_tables, stored_tables = archived_calendar_tables(saved), archived_calendar_tables(stored)
    statements = []
    start, end = datetime(2026, 10, 12, 8), datetime(2026, 10, 12, 16)
    case.conn.set_trace_callback(statements.append)
    try:
        run = by_ref(ArchivedCalendar(saved_tables).project(resources, start, end))
        reread = by_ref(ArchivedCalendar(stored_tables).project(resources, start, end))
        current = by_ref(ArchivedCalendar(current_snapshot, metadata_basis="current_transaction_snapshot").project(
            resources, start, end))
    finally:
        case.conn.set_trace_callback(None)
    assert statements == []
    assert run == reread
    assert all(row["available_hours"] == 8 for row in run.values())
    assert all(row["source"]["metadata_basis"] == "saved_archive" for row in run.values())
    assert current[resources[0]["ref"]]["available_hours"] == 0
    assert current[resources[1]["ref"]]["available_hours"] == 3
    assert all(row["source"]["metadata_basis"] == "current_transaction_snapshot" for row in current.values())


def _day_policies(encoder):
    """The global, M1 and O1 day policies of 2026-09-30 and 2026-10-01 through ``encoder``, each period set named by
    its stored periods (indexes are local to a frame)."""
    frame = ProjectFrame(("M1",), ("O1",))
    frame.calendar(encoder)
    days = CalendarDayQueries(frame)
    handles = [days.policy(kind, key, epoch_day(date(2026, 9, 30)), 2)
               for kind, key in (("global", None), ("machine", "M1"), ("operator", "O1"))]
    days.submit(need_pieces=False, need_owned=False)
    result = days.decode(frame.run())
    return [[policy._replace(period_set=None if policy.period_set is None
                             else encoder.period_sets[policy.period_set].periods_json)
             for policy in result.policy(handle)] for handle in handles]


def test_live_and_archived_calendar_rows_give_the_same_days_and_a_date_naming_no_day_applies_to_none(candidate_case):
    """现场库连接与归档捕获都把 DATE 列按存储原文给出：同一组日历行两路得到同样的日子。
    规范日期的行生效；记成不存在的「2026-09-31」的行不作用于任何一天。"""
    case = candidate_case
    stray = '[{"start":"10:00","end":"11:00","day_offset":0}]'
    case.conn.execute("INSERT INTO WorkCalendar(date,day_type,efficiency_bp,allow_normal,allow_urgent,periods_json) "
                      "VALUES ('2026-10-01','holiday',10000,'no','no','[]'), ('2026-09-31','workday',10000,'yes','yes',?)",
                      (stray,))
    case.conn.execute("INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency_bp,allow_normal,allow_urgent,"
                      "periods_json) VALUES ('O1','2026-09-30','workday',10000,'yes','yes',?), "
                      "('O1','2026-09-31','workday',10000,'yes','yes',?)",
                      ('[{"start":"09:00","end":"12:00","day_offset":0}]', stray))
    case.conn.commit()
    start, end = datetime(2026, 9, 30), datetime(2026, 10, 2)
    live = CalendarFacts(case.conn)
    live.calendar("2026-09-30", "2026-10-01", ["O1"])
    live.resource_states(["M1"], ["O1"], start, end)
    saved = archived_calendar_tables(scoped_archive(case.conn))
    for name, table, stored in (("global", "WorkCalendar", ["2026-09-31", "2026-10-01"]),
                                ("personal", "OperatorCalendar", ["2026-09-30", "2026-09-31"])):
        assert sorted(row["date"] for row in live.rows[name]) == stored
        assert set(stored) <= {row["date"] for row in saved[table]}
        assert {type(row["date"]) for row in live.rows[name] + saved[table]} == {str}
    resources = [{"kind": kind, "ref": case.ref(kind, key), "saved_id": key} for kind, key in (("machine", "M1"),
                                                                                               ("operator", "O1"))]

    def days(calendar):
        # 两路只差来源说明：当前事务读取，或保存的归档。
        projected = by_ref(calendar.project(resources, start, end))
        return [[{key: value for key, value in day.items() if key != "source"} for day in projected[item["ref"]]["days"]]
                for item in resources]

    current = days(calendar_from_sources(
        live.rows, schema_version=saved["SchemaVersion"], plan_ref=None, start=start, end=end,
        identities={item["kind"]: [(item["saved_id"], item["ref"])] for item in resources}))
    assert [[day["available_hours"] for day in resource] for resource in current] == [[8, 0], [3, 0]]
    assert current == days(ArchivedCalendar(saved))
    live_encoder, saved_encoder = facts_calendar_encoder(live.rows), ArchivedCalendar(saved).calendar_encoder()
    assert _day_policies(live_encoder) == _day_policies(saved_encoder)
    assert stray not in {facts.periods_json for encoder in (live_encoder, saved_encoder) for facts in encoder.period_sets}


def test_one_archive_encodes_every_frame_from_rows_read_once(monkeypatch):
    """同一份归档日历跨多帧投影：日历行的日期、班次锚日与保存的时段原文各只解析一次，没有帧用到的时段不解码；视界与
    人员目录各不相同的帧，投影结果和帧后的时段集都与每帧新建编码器的逐项相同。"""
    saved = archive()
    extra = (("c" * 48, "O2"), ("d" * 48, "O3"))
    for ref, key in extra:
        saved["WorkbenchEntityRefs"].append({"kind": "operator", "ref": ref, "entity_key": key, "active": 1})
        saved["Operators"].append({"operator_id": key, "name": key, "status": "active", "max_concurrent_machines": 1})
    saved["WorkbenchCalendarDefaults"] = [{"singleton": 1, "periods_json":
        '[{"start":"08:00","end":"16:00","day_offset":0}]'}]
    unused = day("2027-01-05", "10:00", "12:00")["periods_json"]
    saved["WorkCalendar"] = [day("2026-10-12", "09:00", "15:00"), day("2026-10-21", "07:00", "11:00"),
                             day("2027-01-05", "10:00", "12:00")]
    saved["OperatorCalendar"] = [day("2026-10-13", "22:00", "06:00", efficiency_bp=5000, operator="O1"),
                                 day("2026-10-22", "13:00", "17:00", operator="O3")]
    saved["WorkbenchOperatorProfiles"] = [{"operator_id": "O2", "shift_profile_id": "ROT"},
                                          {"operator_id": "O3", "shift_profile_id": "OFF"}]
    saved["WorkbenchShiftProfiles"] = [
        {"profile_id": "ROT", "anchor_date": "2026-10-01", "cycle_days": 2, "status": "active"},
        {"profile_id": "OFF", "anchor_date": "2026-10-01", "cycle_days": 1, "status": "inactive"}]
    retired = '[{"start":"06:00","end":"14:00","day_offset":0}]'
    saved["WorkbenchShiftPatternDays"] = [
        {"profile_id": "ROT", "day_offset": 0, "is_rest": 0, "periods_json": '[{"start":"20:00","end":"04:00","day_offset":0}]'},
        {"profile_id": "ROT", "day_offset": 1, "is_rest": 1, "periods_json": "[]"},
        {"profile_id": "OFF", "day_offset": 0, "is_rest": 0, "periods_json": retired}]
    saved["MachineDowntimes"] = [downtime("2026-10-12T10:00:00", "2026-10-12T11:00:00")]
    second, third = ({"kind": "operator", "ref": ref, "saved_id": key} for ref, key in extra)
    whole_days = (datetime(2026, 10, 12), datetime(2026, 10, 15))
    frames = [(RESOURCES, whole_days), ([second, third], (datetime(2026, 10, 20), datetime(2026, 10, 23))),
              ([RESOURCES[0], second, RESOURCES[1]], (datetime(2026, 10, 13, 8), datetime(2026, 10, 13, 16))),
              (RESOURCES, whole_days)]

    def frame(calendar, resources, bounds):
        projection = calendar.project(resources, *bounds, include_global=True)
        return projection, [facts.periods_json for facts in calendar.calendar_encoder().period_sets]

    fresh = [frame(ArchivedCalendar(saved), resources, bounds) for resources, bounds in frames]
    read = {"days": [], "periods": []}
    for name, module, attr in (("days", calendar_inputs, "stored_day"), ("periods", calendar_periods, "decode_period_facts")):
        def counted(value, name=name, original=getattr(module, attr)):
            read[name].append(value)
            return original(value)
        monkeypatch.setattr(module, attr, counted)
    calendar = ArchivedCalendar(saved)
    shared = [frame(calendar, resources, bounds) for resources, bounds in frames]
    assert shared == fresh
    # 三种视界与目录的帧各有各的时段集：帧后只剩本帧用到的，不带前一帧的。
    assert len({tuple(period_sets) for _projection, period_sets in shared}) == 3
    # 日历行日期与班次锚日都经 ``stored_day``：每个只读一次（锚日只有启用的 ROT 一份）。
    assert sorted(read["days"]) == sorted([row["date"] for row in saved["WorkCalendar"] + saved["OperatorCalendar"]]
                                          + ["2026-10-01"])
    used = set().union(*(period_sets for _projection, period_sets in shared))
    assert len(used) == 7 and Counter(read["periods"]) == Counter(used)
    assert unused not in used and retired not in used


def test_an_inactive_shared_shift_leaves_every_bound_operator_unknown():
    second_ref = "c" * 48
    operators = [RESOURCES[1], {"kind": "operator", "ref": second_ref, "saved_id": "O2"}]
    saved = archive()
    saved["WorkbenchEntityRefs"].append({"kind": "operator", "ref": second_ref, "entity_key": "O2", "active": 1})
    saved["Operators"].append({"operator_id": "O2", "name": "乙", "status": "active", "max_concurrent_machines": 1})
    saved["WorkbenchOperatorProfiles"] = [{"operator_id": who, "shift_profile_id": "S"} for who in ("O1", "O2")]
    saved["WorkbenchShiftProfiles"] = [{"profile_id": "S", "anchor_date": "2026-10-12", "cycle_days": 1,
                                        "status": "inactive"}]
    saved["WorkbenchShiftPatternDays"] = [{"profile_id": "S", "day_offset": 0, "is_rest": 0,
                                           "periods_json": '[{"start":"09:00","end":"17:00","day_offset":0}]'}]
    shift_res = project(saved, "2026-10-12T00:00:00", "2026-10-13T00:00:00", resources=operators)
    assert shift_res[OPERATOR]["state"] == "unavailable"
    assert shift_res[OPERATOR]["basis"] == "personal_or_operator_shift_calendar"
    assert shift_res[OPERATOR]["issues"] == [{"code": "calendar_invalid", "policy_date": "2026-10-12",
                                              "message": shift_res[OPERATOR]["issues"][0]["message"]}]
    assert shift_res[second_ref]["basis"] == shift_res[OPERATOR]["basis"]
    assert shift_res[second_ref]["issues"] == shift_res[OPERATOR]["issues"]
