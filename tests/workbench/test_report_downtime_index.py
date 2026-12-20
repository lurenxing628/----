"""Downtime reports keep touching windows, task multiplicity and source diagnostics."""

import itertools
from datetime import date, datetime

import pytest

from core.models.workbench_capacity_issues import issue
from core.models.workbench_report import ReportPage
from core.models.workbench_report_catalog import ReportCatalogScope
from core.services.common.plan_query import SchedulePlanQueryService
from core.services.report.report_engine import ReportEngine, downtime_report, utilization_report
from core.services.workbench.facts.project_frame import ProjectFrame
from core.services.workbench.report.catalog import (
    CATALOG_COLUMNS,
    catalog_export_cohort,
    catalog_workspace,
    project_catalog_facts,
)
from core.shared.local_datetime import datetime_to_us
from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository
from tests.workbench.execution_ledger_support import publish_official_plan


def _us(text):
    return datetime_to_us(datetime.fromisoformat(text))


def _downtime(machine, start, end, name=None):
    """A stored active downtime row as MachineDowntimeRepository returns it."""
    return {"machine_id": machine, "machine_name": machine if name is None else name,
            "start_us": _us(start), "end_us": _us(end)}


def _times(start, end):
    """Stored Schedule instants as the plan detail query returns them."""
    start_us, end_us = _us(start), _us(end)
    return {"start_us": start_us, "end_us": end_us, "is_point_event": int(start_us == end_us)}


def _calendar_day(day, start, end, operator=None):
    row = {"date": day, "day_type": "workday", "periods_json": f'[{{"start":"{start}","end":"{end}","day_offset":0}}]',
           "efficiency_bp": 10000, "allow_normal": "yes", "allow_urgent": "yes", "remark": None}
    return row if operator is None else {"operator_id": operator, **row}


def _utilization_facts(schedule_rows, start_dt, end_dt_excl, *, global_days=(), personal_days=(), machines=(),
                       operators=()):
    """``ReportEngine.utilization_facts`` 读出的事实：占用资源与它们日历上下文要用的原始行（``CalendarFacts`` 口径）。"""
    resource_ids = {kind: sorted({row[kind + "_id"] for row in schedule_rows if row[kind + "_id"] is not None})
                    for kind in ("machine", "operator")}
    calendar_rows = {"defaults": [], "global": list(global_days), "personal": list(personal_days), "profiles": [],
                     "shift_profiles": [], "patterns": [],
                     "machines": [{"machine_id": key, "status": "active"} for key in machines],
                     "operators": [{"operator_id": key, "status": "active", "max_concurrent_machines": 1} for key in operators], "downtimes": []}
    return {"schedule_rows": schedule_rows, "resource_ids": resource_ids, "calendar_rows": calendar_rows,
            "calendar_limit": None, "start_dt": start_dt, "end_dt_excl": end_dt_excl}


def test_downtime_report_keeps_raw_count_merge_diagnostics_and_overlapping_tasks():
    downtime = _downtime

    def task(machine, start, end):
        """A positive-duration plan span as the downtime machine-span query returns it."""
        return {"machine_id": machine, "start_us": _us(start), "end_us": _us(end)}

    day = "2026-10-17T"
    result = downtime_report({
        "downtime_rows": [downtime("M1", day + "08:00:00", day + "09:00:00"),
                          downtime("M1", day + "09:00:00", day + "10:00:00"),
                          downtime("M2", day + "08:00:00", day + "10:00:00"),
                          downtime("M2", day + "09:00:00", day + "11:00:00"),
                          downtime("M3", day + "08:00:00", day + "09:00:00")],
        "schedule_rows": [task("M1", day + "07:00:00", day + "08:00:00"),
                          task("M1", day + "08:00:00", day + "10:00:00"),
                          task("M1", day + "08:30:00", day + "09:30:00"),
                          task("M1", day + "10:00:00", day + "11:00:00"),
                          task("M2", day + "08:30:00", day + "09:30:00")],
        "start_dt": datetime(2026, 10, 17, 7), "end_dt_excl": datetime(2026, 10, 17, 12),
    })["machines"]
    assert result == [
        {"machine_id": "M2", "machine_name": "M2", "downtime_hours": 3.0, "downtime_count": 2,
         "schedule_overlap_hours": 1.0, "schedule_overlap_count": 1},
        {"machine_id": "M1", "machine_name": "M1", "downtime_hours": 2.0, "downtime_count": 2,
         "schedule_overlap_hours": 3.0, "schedule_overlap_count": 4},
        {"machine_id": "M3", "machine_name": "M3", "downtime_hours": 1.0, "downtime_count": 1,
         "schedule_overlap_hours": 0.0, "schedule_overlap_count": 0},
    ]


def test_utilization_report_is_degraded_exactly_when_resource_capacity_cannot_be_computed(schema_conn):
    conn = schema_conn
    conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','turning')")
    conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P1','part')")
    conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B1','P1',1)")
    rows = []
    # 320 台设备、320 名人员：62 天的报表窗口要投影 63 天 ×(1+640) 格，超过日历投影上限 40000 格，容量算不出来。
    for index in range(320):
        machine, operator = f"M{index:03d}", f"O{index:03d}"
        conn.execute("INSERT INTO Machines(machine_id,name) VALUES (?,?)", (machine, machine))
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES (?,?)", (operator, operator))
        op_id = conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
            "VALUES (?,'B1',?,'T1','turning','internal',0,0)", (f"OP{index:03d}", index + 1)).lastrowid
        rows.append({"op_id": op_id, "machine_id": machine, "operator_id": operator,
                     "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T09:00:00"})
    publish_official_plan(conn, 1, rows)
    engine = ReportEngine(conn)
    repo = SchedulePlanQueryRepository(conn)
    resolution = SchedulePlanQueryService(repo).resolve_existing_plan(repo.get_history_row(1))

    day = utilization_report(engine.utilization_facts(resolution, date(2026, 9, 9), date(2026, 9, 9)))
    assert day["report_degraded"] is False
    assert len(day["machines"]) == len(day["operators"]) == 320
    assert all(row["capacity_hours"] is not None for row in day["machines"] + day["operators"])

    window = utilization_report(engine.utilization_facts(resolution, date(2026, 9, 1), date(2026, 11, 1)))
    assert window["report_degraded"] is True
    assert len(window["machines"]) == len(window["operators"]) == 320
    assert all(row["capacity_hours"] is None for row in window["machines"] + window["operators"])


def test_downtime_overlap_clips_to_query_window_and_zero_duration_point_events_do_not_degrade():
    start_dt = datetime(2026, 10, 17, 0, 0)
    end_dt_excl = datetime(2026, 10, 18, 0, 0)

    downtime_rows = [_downtime("M1", "2026-10-16T20:00:00", "2026-10-17T04:00:00")]
    # 停机对照与利用率查询都在 SQL 层排除了外协与零时长点事件，这里只收到正时长本厂工序。
    schedule_rows = [
        {
            "op_id": 1,
            "machine_id": "M1",
            "machine_name": "M1",
            "operator_id": "OP1",
            "operator_name": "OP1",
            **_times("2026-10-16T22:00:00", "2026-10-17T02:00:00"),
        },
    ]

    impact = downtime_report({
        "downtime_rows": downtime_rows,
        "schedule_rows": schedule_rows,
        "start_dt": start_dt,
        "end_dt_excl": end_dt_excl,
    })["machines"]
    assert impact == [
        {
            "machine_id": "M1",
            "machine_name": "M1",
            "downtime_hours": 4.0,
            "downtime_count": 1,
            "schedule_overlap_hours": 2.0,
            "schedule_overlap_count": 1,
        }
    ]

    report = utilization_report(_utilization_facts(
        schedule_rows, start_dt, end_dt_excl, global_days=[_calendar_day("2026-10-17", "00:00", "08:00")],
        machines=["M1"], operators=["OP1"]))
    machines, operators = report["machines"], report["operators"]
    assert len(machines) == 1 and machines[0]["hours"] == 2.0 and machines[0]["task_count"] == 1
    assert len(operators) == 1 and operators[0]["hours"] == 2.0 and operators[0]["task_count"] == 1
    assert machines[0]["outside_calendar_hours"] == 0.0 and report["report_degraded"] is False


def test_utilization_ratio_and_percent_each_round_once_from_the_exact_microsecond_ratio():
    """占用 3 601 441 000 微秒、可用 8 小时（28 800 000 000 微秒）：精确比值 0.12505003…，百分比 12.505003…% 舍入一次
    得 12.51；先舍成 0.12505 再乘 100 会落到 12.504999… 舍成 12.5。"""
    start_dt, end_dt_excl = datetime(2026, 10, 17), datetime(2026, 10, 18)
    rows = [{"op_id": 1, "machine_id": "M1", "machine_name": "M1", "operator_id": None, "operator_name": None,
             **_times("2026-10-17T08:00:00", "2026-10-17T09:00:01.441000")}]
    assert rows[0]["end_us"] - rows[0]["start_us"] == 3_601_441_000
    report = utilization_report(_utilization_facts(
        rows, start_dt, end_dt_excl, global_days=[_calendar_day("2026-10-17", "08:00", "16:00")], machines=["M1"]))
    machine, = report["machines"]
    assert machine["capacity_hours"] == 8.0 and report["operators"] == []
    assert machine["utilization"] == 0.12505
    assert machine["utilization_percent"] == 12.51


def test_report_hours_round_once_from_the_exact_microseconds_at_half_values():
    """停机 1 小时 0 分 54 秒（精确 1.015 小时）与 90 秒重叠（精确 0.025 小时）按两位五成双得 1.02、0.02；占用 1 小时
    1.8 毫秒（精确 1.0000005 小时）按六位得 1.0。先换 float 再 round 会得 1.01、0.03、1.000001。"""
    day = "2026-10-17T"
    start_dt, end_dt_excl = datetime(2026, 10, 17), datetime(2026, 10, 18)
    impact, = downtime_report({
        "downtime_rows": [_downtime("M1", day + "08:00:00", day + "09:00:54")],
        "schedule_rows": [{"machine_id": "M1", **_times(day + "08:00:00", day + "08:01:30")}],
        "start_dt": start_dt, "end_dt_excl": end_dt_excl,
    })["machines"]
    assert (impact["downtime_hours"], impact["schedule_overlap_hours"]) == (1.02, 0.02)
    rows = [{"op_id": 1, "machine_id": "M1", "machine_name": "M1", "operator_id": None, "operator_name": None,
             **_times(day + "08:00:00", day + "09:00:00.001800")}]
    machine, = utilization_report(_utilization_facts(
        rows, start_dt, end_dt_excl, global_days=[_calendar_day("2026-10-17", "08:00", "16:00")], machines=["M1"],
    ))["machines"]
    assert (machine["hours"], machine["summed_load_hours"], machine["capacity_hours"]) == (1.0, 1.0, 8.0)


def test_report_orders_machines_by_exact_microseconds_when_their_rounded_hours_tie():
    """M2 停机 1 小时 10 秒、占用 1 小时 1.8 毫秒，舍入后都与 M1 的整 1 小时同值；按真实微秒 M2 排在 M1 前，
    按舍入值再比编号会把 M1 排前。"""
    day = "2026-10-17T"
    start_dt, end_dt_excl = datetime(2026, 10, 17), datetime(2026, 10, 18)
    impacts = downtime_report({
        "downtime_rows": [_downtime("M1", day + "08:00:00", day + "09:00:00"),
                          _downtime("M2", day + "08:00:00", day + "09:00:10")],
        "schedule_rows": [], "start_dt": start_dt, "end_dt_excl": end_dt_excl,
    })["machines"]
    assert [(item["machine_id"], item["downtime_hours"]) for item in impacts] == [("M2", 1.0), ("M1", 1.0)]
    rows = [{"op_id": op_id, "machine_id": machine, "machine_name": machine, "operator_id": None,
             "operator_name": None, **_times(day + "08:00:00", end)}
            for op_id, machine, end in ((1, "M1", day + "09:00:00"), (2, "M2", day + "09:00:00.001800"))]
    machines = utilization_report(_utilization_facts(
        rows, start_dt, end_dt_excl, global_days=[_calendar_day("2026-10-17", "08:00", "16:00")],
        machines=["M1", "M2"],
    ))["machines"]
    assert [(row["machine_id"], row["hours"]) for row in machines] == [("M2", 1.0), ("M1", 1.0)]


def test_report_preserves_raw_resource_id_without_stripping_non_empty_whitespace():
    start_dt = datetime(2026, 10, 17, 0, 0)
    end_dt_excl = datetime(2026, 10, 18, 0, 0)
    schedule_rows = [
        {
            "op_id": 1,
            "machine_id": "M 1",
            "machine_name": "设备一",
            "operator_id": "OP 1",
            "operator_name": "人员一",
            **_times("2026-10-17T08:00:00", "2026-10-17T10:00:00"),
        },
    ]
    # 带空格的 "M 1" 与另一台 "M1" 是两台设备：停机与计划重叠都不串到对方头上。
    downtime_rows = [_downtime("M 1", "2026-10-17T09:00:00", "2026-10-17T11:00:00", "设备一"),
                     _downtime("M1", "2026-10-17T09:00:00", "2026-10-17T10:00:00", "设备二")]
    report = utilization_report(_utilization_facts(
        schedule_rows, start_dt, end_dt_excl, global_days=[_calendar_day("2026-10-17", "08:00", "16:00")],
        personal_days=[_calendar_day("2026-10-17", "08:00", "14:00", operator="OP 1")],
        machines=["M 1"], operators=["OP 1"]))
    machines, operators = report["machines"], report["operators"]
    assert [row["machine_id"] for row in machines] == ["M 1"]
    assert machines[0]["capacity_hours"] == 8.0
    assert [row["operator_id"] for row in operators] == ["OP 1"]
    assert operators[0]["capacity_hours"] == 6.0

    impact = downtime_report({
        "downtime_rows": downtime_rows,
        "schedule_rows": schedule_rows,
        "start_dt": start_dt,
        "end_dt_excl": end_dt_excl,
    })["machines"]
    assert impact == [
        {
            "machine_id": "M 1",
            "machine_name": "设备一",
            "downtime_hours": 2.0,
            "downtime_count": 1,
            "schedule_overlap_hours": 1.0,
            "schedule_overlap_count": 1,
        },
        {
            "machine_id": "M1",
            "machine_name": "设备二",
            "downtime_hours": 1.0,
            "downtime_count": 1,
            "schedule_overlap_hours": 0.0,
            "schedule_overlap_count": 0,
        },
    ]
    assert report["report_degraded"] is False


def test_resource_calendars_only_project_resources_occupying_the_report_window(schema_conn):
    conn = schema_conn
    conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','turning')")
    conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P1','part')")
    conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B1','P1',1)")
    rows, sequence = [], itertools.count(1)

    def row(machine, start, end):
        operator = machine.replace("M", "OP", 1)
        conn.execute("INSERT INTO Machines(machine_id,name) VALUES (?,?)", (machine, machine))
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES (?,?)", (operator, operator))
        seq = next(sequence)
        op_id = conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
            "VALUES (?,'B1',?,'T1','turning','internal',0,0)", (f"OP{seq:04d}", seq)).lastrowid
        rows.append({"op_id": op_id, "machine_id": machine, "operator_id": operator,
                     "start_time": start, "end_time": end})

    row("M1", "2026-10-17T08:00:00", "2026-10-17T10:00:00")
    row("M-OUTSIDE", "2026-11-03T08:00:00", "2026-11-03T10:00:00")
    # 700 个点事件各带一台设备一个人，另加一道窗口内正时长外协工序：均在 SQL 层被排除，不读出也不投影日历。
    for index in range(700):
        row(f"M-POINT-{index}", "2026-10-17T08:00:00", "2026-10-17T08:00:00")
    conn.execute("INSERT INTO Suppliers(supplier_id,name,default_ext_us) VALUES ('S1','Supplier 1',172800000000)")
    ext_seq = next(sequence)
    ext_op_id = conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_us) "
        "VALUES (?,'B1',?,'T1','turning','external','S1',172800000000)",
        (f"OP{ext_seq:04d}", ext_seq),
    ).lastrowid
    rows.append({"op_id": ext_op_id, "machine_id": None, "operator_id": None, "supplier_id": "S1",
                 "start_time": "2026-10-17T08:00:00", "end_time": "2026-10-19T08:00:00"})
    publish_official_plan(conn, 1, rows)
    # 走报表引擎的真实入口：读事务内按统计窗口里真正占用时间的资源读日历，读事务外再分组算占用率。
    repo = SchedulePlanQueryRepository(conn)
    resolution = SchedulePlanQueryService(repo).resolve_existing_plan(repo.get_history_row(1))
    facts = ReportEngine(conn).utilization_facts(resolution, date(2026, 10, 1), date(2026, 10, 31))
    assert len(facts["schedule_rows"]) == 1
    assert facts["schedule_rows"][0]["machine_id"] == "M1"
    assert facts["resource_ids"] == {"machine": ["M1"], "operator": ["OP1"]}
    assert [row["machine_id"] for row in facts["calendar_rows"]["machines"]] == ["M1"]
    assert [row["operator_id"] for row in facts["calendar_rows"]["operators"]] == ["OP1"]
    report = utilization_report(facts)
    assert report["report_degraded"] is False
    assert [item["machine_id"] for item in report["machines"]] == ["M1"]
    assert [item["operator_id"] for item in report["operators"]] == ["OP1"]
    assert report["machines"][0]["capacity_hours"] is not None and report["operators"][0]["capacity_hours"] is not None


def test_catalog_search_matches_rows_only_reachable_through_zero_values():
    day = "2026-10-17T"
    # M-IDLE 停机 1.5 小时、没有计划工序：只有“计划重叠 0.0 小时 / 0 次”里带 0；M-BUSY 每一格都不带 0。
    raw = {"downtime_rows": [_downtime("M-IDLE", day + "08:00:00", day + "09:30:00", "idle"),
                             _downtime("M-BUSY", day + "08:00:00", day + "09:00:00", "busy"),
                             _downtime("M-BUSY", day + "09:00:00", day + "09:30:00", "busy")],
           "schedule_rows": [{"machine_id": "M-BUSY", **_times(day + "08:00:00", day + "09:30:00")}],
           "start_dt": datetime(2026, 10, 17), "end_dt_excl": datetime(2026, 10, 18)}
    facts = project_catalog_facts(
        {
            "scope": ReportCatalogScope("downtime", query="0"),
            "plan": {},
            "raw": raw,
            "identities": {"machine": {"M-IDLE": "a" * 48, "M-BUSY": "b" * 48}},
            "fingerprint": {},
        }
    )
    page = ReportPage(1, 20, "resource_label", "asc", tuple(key for key, _ in CATALOG_COLUMNS["downtime"]))
    data = catalog_workspace(facts, page, as_of=datetime(2026, 10, 17))
    assert [row["resource_label"] for row in data["rows"]] == ["idle"]
    export_meta, ordered, selected, decision = catalog_export_cohort(
        facts, page, as_of=datetime(2026, 10, 17), include_sources=True
    )
    assert "rows" not in export_meta and "page" not in export_meta
    assert [row["resource_label"] for row in ordered] == ["idle"]
    assert [row["machine_id"] for row in selected] == ["M-IDLE"]
    assert decision is not None and decision.estimated_rows == 1


def test_missing_resource_records_are_never_projected_and_shared_global_days_serve_every_resource(monkeypatch):
    start_dt, end_dt_excl = datetime(2026, 10, 17), datetime(2026, 10, 18)
    rows = [{"op_id": index, "machine_id": machine, "machine_name": machine, "operator_id": operator,
             "operator_name": operator, **_times("2026-10-17T08:00:00", "2026-10-17T09:00:00")}
            for index, (machine, operator) in enumerate((("M1", "OP1"), ("M2", "OP2"), ("M-MISSING", "OP3")))]
    report = utilization_report(_utilization_facts(
        rows, start_dt, end_dt_excl, global_days=[_calendar_day("2026-10-17", "08:00", "16:00")],
        personal_days=[_calendar_day(day, "08:00", "14:00", operator="OP1") for day in ("2026-10-16", "2026-10-17")],
        machines=["M1", "M2"], operators=["OP1", "OP2", "OP3"]))
    machines = {row["machine_id"]: row for row in report["machines"]}
    operators = {row["operator_id"]: row for row in report["operators"]}
    assert machines["M1"]["capacity_hours"] == machines["M2"]["capacity_hours"] == 8.0
    assert operators["OP1"]["capacity_hours"] == 6.0
    assert operators["OP2"]["capacity_hours"] == operators["OP3"]["capacity_hours"] == 8.0
    assert machines["M-MISSING"]["capacity_hours"] is None and machines["M-MISSING"]["hours"] is None
    assert machines["M-MISSING"]["availability_note"] == issue("resource_missing")["message"]
    assert report["report_degraded"] is True

    # 只有缺记录的资源时不调内核；归档日历同样不为身份或记录缺失的资源发查询。
    from core.services.workbench.facts.archived_calendar import ArchivedCalendar

    monkeypatch.setattr(ProjectFrame, "run", lambda _frame: pytest.fail("缺记录的资源不该调内核"))
    missing_only = utilization_report(_utilization_facts(rows[2:], start_dt, end_dt_excl))
    assert [row["capacity_hours"] for row in missing_only["machines"] + missing_only["operators"]] == [None, None]
    m_missing_ref, o_missing_ref = "a" * 48, "b" * 48
    saved_tables = {
        "SchemaVersion": [{"id": 1, "version": 45}],
        "WorkbenchEntityRefs": [
            {"kind": "machine", "ref": m_missing_ref, "entity_key": "M-GONE", "active": 1},
            {"kind": "operator", "ref": o_missing_ref, "entity_key": "OP-GONE", "active": 1},
        ],
        "Machines": [],
        "Operators": [],
        "WorkCalendar": [_calendar_day("2026-10-17", "08:00", "16:00")],
        "OperatorCalendar": [],
        "MachineDowntimes": [],
        "WorkbenchOperatorProfiles": [],
        "WorkbenchShiftProfiles": [],
        "WorkbenchShiftPatternDays": [],
        "WorkbenchCalendarDefaults": [],
    }
    archived = ArchivedCalendar(saved_tables).project(
        [{"kind": "machine", "ref": m_missing_ref, "saved_id": "M-GONE"},
         {"kind": "operator", "ref": o_missing_ref, "saved_id": "OP-GONE"}],
        datetime(2026, 10, 17), datetime(2026, 10, 18))
    assert [calendar["issues"][0]["code"] for _resource, calendar in archived.resources] == ["resource_missing"] * 2
