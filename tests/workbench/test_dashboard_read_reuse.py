"""One dashboard capture supplies its projections and calendar source reads."""

import json
import re
from collections import Counter
from datetime import date, datetime, timedelta

import pytest

from core.models.workbench_dashboard import DashboardAnalysisQuery
from core.services.capacity.plan_calendar_io import MAX_FACT_ROWS, CalendarFacts, ProjectionLimit
from core.services.capacity.plan_calendar_windows import project_resource_calendars
from core.services.scheduler.calendar.engine import CalendarEngine
from core.services.workbench.dashboard import calendar_capture, downtime
from core.services.workbench.dashboard import facts as facts_module
from core.services.workbench.dashboard.analysis import read_dashboard_analysis
from core.services.workbench.dashboard.analysis_projection import project_dashboard_analysis
from core.services.workbench.dashboard.service import WorkbenchDashboardService
from core.services.workbench.facts.calendar_inputs import calendar_inputs_from_facts
from core.shared.local_datetime import datetime_to_us
from data.repositories.calendar_facts_repo import _DOWNTIMES_SQL, CalendarFactsRepository
from data.repositories.workbench_dashboard_source_repo import DashboardSourceRepository
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository


@pytest.fixture
def dashboard_case(tmp_path):
    from tests.workbench.dashboard_support import dashboard_case as existing_case
    yield from existing_case.__wrapped__(tmp_path)


def test_one_capture_reuses_projections_and_only_reads_new_identity_keys(dashboard_case, monkeypatch):
    from tests.workbench.dashboard_support import NOW
    case, calls, keys, sql = dashboard_case, Counter(), [], []
    for name in ("actual", "downtime"):
        original = getattr(facts_module, name)

        def tracked(*args, _name=name, _original=original):
            calls[_name] += 1
            return _original(*args)

        monkeypatch.setattr(facts_module, name, tracked)
    original_refs = WorkbenchIdentityRepository.active_map

    def refs(repo, kind, requested):
        keys.append((kind, list(requested)))
        return original_refs(repo, kind, requested)

    monkeypatch.setattr(WorkbenchIdentityRepository, "active_map", refs)
    case.conn.set_trace_callback(sql.append)
    reader = WorkbenchDashboardService(case.conn)
    with reader.read_snapshot():
        sources = reader.load(NOW)
        facts = sources.facts
        assert facts.plan_state == "loaded" and len(facts.tasks) == 1
    monkeypatch.setattr(facts_module, "candidate_catalog", lambda _: pytest.fail("Analysis read candidate catalog"))
    data = reader.project(sources)
    assert sorted(item["category"] for item in data["items"]) == ["actual", "delivery", "downtime", "material"]
    assert data["categories"]["external"]["state"] == "no_data"
    assert [requested for kind, requested in keys if kind in ("batch", "material")] == []
    rows, _ = facts.observations("actual")
    assert facts.observations("actual")[0] is rows
    facts.observations("downtime")
    projected = project_dashboard_analysis(facts, query=DashboardAnalysisQuery("actual"))
    assert len(projected["tasks"]) == 1 and calls == {"actual": 1, "downtime": 1}
    normalized = [" ".join(statement.upper().replace('"', '').split()) for statement in sql]
    assert sum(" FROM SQLITE_MASTER" in statement for statement in normalized) == 0
    assert sum(
        "SELECT D.*, R.REF, R.REVISION FROM JSON_EACH(" in statement
        for statement in normalized
    ) == 1
    assert not any("FROM WORKBENCHDASHBOARDDOWNTIMEREFS WHERE" in statement for statement in normalized)
    assert sum("FROM SCHEMAVERSION " in statement for statement in normalized) == 1


def _us(*args):
    return datetime_to_us(datetime(*args))


def _iso_us(text):
    return datetime_to_us(datetime.fromisoformat(text))


def test_captured_rows_count_against_the_same_calendar_fact_budget(schema_conn):
    reader = CalendarFacts(schema_conn)
    reader.count = MAX_FACT_ROWS - 2
    reader.captured("machines", [{"machine_id": "M1"}])
    with pytest.raises(ProjectionLimit, match="calendar_fact_limit"):
        reader.captured("downtimes", [{"machine_id": "M1"}, {"machine_id": "M1"}])
    assert "downtimes" not in reader.rows and reader.count == MAX_FACT_ROWS - 1


def test_dashboard_calendar_takes_the_calendar_downtime_set_from_its_one_capture(dashboard_case, monkeypatch):
    from tests.workbench.dashboard_support import NOW

    case = dashboard_case
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('DM2','Mill')")
    rows = [("DM1", 8, 9, "cancelled"), ("DM1", 6, 7, "active"), ("DM1", 8, 8, "active"), ("DM2", 8, 9, "active")]
    case.conn.executemany(
        "INSERT INTO MachineDowntimes(machine_id,start_time,end_time,start_us,end_us,reason_code,status) "
        "VALUES (?,?,?,?,?,'maintenance',?)",
        [(machine, f"2026-09-09 {start:02d}:00:00", f"2026-09-09 {end:02d}:30:00", _us(2026, 9, 9, start),
          _us(2026, 9, 9, end, 30), status) for machine, start, end, status in rows])
    case.conn.commit()
    seen, original = [], calendar_capture.calendar_from_sources

    def tracked(sources, **kwargs):
        seen.append(sources)
        return original(sources, **kwargs)

    monkeypatch.setattr(calendar_capture, "calendar_from_sources", tracked)
    sql = []
    case.conn.set_trace_callback(sql.append)
    reader = WorkbenchDashboardService(case.conn)
    with monkeypatch.context() as cal_patch:
        cal_patch.setattr(
            CalendarFactsRepository,
            "downtimes",
            lambda *_a, **_kw: pytest.fail("看板仅走自身窄查询，不触发 CalendarFactsRepository.downtimes 二次查停机"),
        )
        with reader.read_snapshot():
            sources = reader.load(NOW)
    case.conn.set_trace_callback(None)
    captured, = seen
    scope = sources.facts.pressure["time_scope"]
    start, end = datetime.fromisoformat(scope["range_start"]), datetime.fromisoformat(scope["range_end"])
    expected = CalendarFactsRepository(case.conn).downtimes(["DM1"], end, start, limit=100)
    # Only the window's machine, its active rows that overlap the window: the calendar repository's own condition.
    assert len(expected) == 2
    assert (sorted((row["machine_id"], row["start_us"], row["end_us"]) for row in captured["downtimes"])
            == sorted((row["machine_id"], row["start_us"], row["end_us"]) for row in expected))
    assert [row["machine_id"] for row in captured["machines"]] == ["DM1"]
    normalized = [" ".join(statement.upper().replace('"', '').split()) for statement in sql]
    assert sum(
        "SELECT D.*, R.REF, R.REVISION FROM JSON_EACH(" in statement
        for statement in normalized
    ) == 1
    assert not any("SELECT MACHINE_ID,START_US,END_US,STATUS FROM MACHINEDOWNTIMES" in s for s in normalized)


def test_downtime_reads_avoid_temp_btree_and_both_read_modes_project_the_same_windows(dashboard_case):
    case = dashboard_case
    for keys in (("DM1",), ("DM1", "DM2")):
        plan_rows = case.conn.execute(
            "EXPLAIN QUERY PLAN " + _DOWNTIMES_SQL,
            (json.dumps(list(keys)), _us(2026, 9, 10), _us(2026, 9, 9)),
        ).fetchall()
        assert all("TEMP B-TREE" not in " ".join(str(col) for col in row).upper() for row in plan_rows), plan_rows

    case.conn.executemany(
        "INSERT INTO MachineDowntimes(machine_id,start_time,end_time,start_us,end_us,status,reason_code,reason_detail) "
        "VALUES ('DM1',?,?,?,?,'active','maintenance',?)",
        [
            ("2026-09-09 15:00:00", "2026-09-09 16:00:00", _us(2026, 9, 9, 15), _us(2026, 9, 9, 16), "Afternoon calibration"),
            ("2026-09-09 10:00:00", "2026-09-09 12:00:00", _us(2026, 9, 9, 10), _us(2026, 9, 9, 12), "Late morning overlap"),
            ("2026-09-09 08:00:00", "2026-09-09 09:30:00", _us(2026, 9, 9, 8), _us(2026, 9, 9, 9, 30), "Early morning overlap"),
        ],
    )
    case.conn.commit()

    first, last = date(2026, 9, 8), date(2026, 9, 9)
    start, end = datetime(2026, 9, 9, 0, 0), datetime(2026, 9, 10, 0, 0)
    expected_sorted = [
        (_us(2026, 9, 9, 8), _us(2026, 9, 9, 9, 30)),
        (_us(2026, 9, 9, 9), _us(2026, 9, 9, 11)),
        (_us(2026, 9, 9, 10), _us(2026, 9, 9, 12)),
        (_us(2026, 9, 9, 15), _us(2026, 9, 9, 16)),
    ]
    direct_head = CalendarFactsRepository(case.conn).downtimes(["DM1"], end, start, limit=2)
    assert [(row["start_us"], row["end_us"]) for row in direct_head] == expected_sorted[:2]
    expected_merged = [
        {"start": datetime(2026, 9, 9, 8, 0), "end": datetime(2026, 9, 9, 12, 0)},
        {"start": datetime(2026, 9, 9, 15, 0), "end": datetime(2026, 9, 9, 16, 0)},
    ]
    projections = []
    for mode in ("resources", "resource_states"):
        reader = CalendarFacts(case.conn)
        reader.calendar(first.isoformat(), last.isoformat(), ["DO1"])
        if mode == "resources":
            reader.resources(["DM1"], ["DO1"], [case.op], start, end)
        else:
            reader.resource_states(["DM1"], ["DO1"], start, end)
        assert [(row["start_us"], row["end_us"]) for row in reader.rows["downtimes"]] == expected_sorted
        engine = CalendarEngine(calendar_inputs_from_facts(reader.rows))
        projected = {
            (kind, key): item
            for kind, key, _raw, item in project_resource_calendars(
                engine, reader.rows, {"machine": ["DM1"], "operator": ["DO1"]}, first, last, start, end
            )
        }
        assert projected["machine", "DM1"]["downtime_windows"] == expected_merged
        projections.append(projected["machine", "DM1"])
    assert projections[0] == projections[1]


def test_nonrisk_tasks_share_complete_machine_downtime_identity_evidence(schema_conn):
    from tests.workbench.dashboard_support import NOW

    schema_conn.executemany("INSERT INTO Machines(machine_id,name) VALUES (?,?)", [("M1", "Lathe"), ("M2", "Mill")])
    schema_conn.executemany(
        "INSERT INTO MachineDowntimes(machine_id,start_time,end_time,start_us,end_us,reason_code,reason_detail,status,created_at) "
        "VALUES (?,?,?,?,?,'maintenance',?,?,?)",
        [
            ("M1", "2020-01-01 08:00:00", "2020-01-01 09:00:00", _us(2020, 1, 1, 8), _us(2020, 1, 1, 9), "Cancelled history", "cancelled", "2020-01-01 00:00:00"),
            ("M1", "2020-01-02 08:00:00", "2020-01-02 09:00:00", _us(2020, 1, 2, 8), _us(2020, 1, 2, 9), "Earlier maintenance", "active", "2020-01-02 00:00:00"),
        ],
    )
    schema_conn.commit()
    machine_revisions = DashboardSourceRepository(schema_conn).machine_downtime_revisions(["M1", "M2"])
    task = {"plan_ref": "a" * 48, "operation_ref": "b" * 48, "machine_ref": "c" * 48,
            "start": "2026-10-17T08:00:00", "end": "2026-10-17T09:00:00", "batch_id": "B1", "process_label": "Turning"}
    facts = facts_module.DashboardFacts(None, NOW)
    facts.plan_state = "loaded"
    facts.tasks = [dict(task, task_ref=format(index, "048x")) for index in range(10, 13)]
    facts.task_rows = [{"schedule_id": index, "source": "internal", "basis_kind": "planned", "machine_id": key,
                        "start_us": _us(2026, 10, 17, 8), "end_us": _us(2026, 10, 17, 9)}
                       for index, key in enumerate(("M1", "M1", "M2"), start=1)]
    facts.raw = {
        "MachineDowntimes": [],
        "Machines": [{"machine_id": key} for key in ("M1", "M2")],
        "machine_downtime_revisions": machine_revisions,
    }
    rows, state = downtime.downtime(facts)
    assert state["assessed_count"] == 3 and all(row["risk"]["active"] is False for row in rows)
    assert all("_facts" not in row and "source_revision" in row["_guard"] for row in rows)
    assert rows[0]["_guard"]["source_revision"]["downtime_revisions"] == rows[1]["_guard"]["source_revision"]["downtime_revisions"]
    assert rows[0]["_guard"]["source_revision"]["downtime_revisions"] != rows[2]["_guard"]["source_revision"]["downtime_revisions"]


@pytest.mark.parametrize("section", ["delivery", "downtime"])
def test_analysis_records_counts_and_overlaps_share_one_downtime_parse(dashboard_case, monkeypatch, section):
    from tests.workbench.dashboard_support import NOW

    built, original = [], downtime.downtime_index

    def tracked(raw, machine_revisions):
        built.append(len(raw))
        return original(raw, machine_revisions)

    monkeypatch.setattr(facts_module, "downtime_index", tracked)
    data, *_ = read_dashboard_analysis(
        dashboard_case.conn, query=DashboardAnalysisQuery(section), as_of=NOW
    )
    assert built == [1]
    assert (data["pagination"]["totals"]["downtimes"], data["pagination"]["totals"]["overlaps"]) == (1, 1)


def test_downtime_created_at_is_converted_once_per_active_record_in_index(dashboard_case, monkeypatch):
    from tests.workbench.dashboard_support import NOW
    from tests.workbench.execution_ledger_support import publish_official_plan

    case = dashboard_case
    case.conn.execute(
        "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_status) "
        "VALUES ('DB2','DP1','Part',2,'2026-09-12','yes')"
    )
    second_op = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_hours,setup_hours) "
        "VALUES ('DOP2','DB2',1,'DT1','Turning','internal',0.5,0)"
    ).lastrowid
    assert second_op is not None
    publish_official_plan(
        case.conn,
        2,
        [
            {"op_id": case.op, "machine_id": "DM1", "operator_id": "DO1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
            {"op_id": second_op, "machine_id": "DM1", "operator_id": "DO1",
             "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T12:00:00"},
        ],
        adopted_at="2026-09-08T12:00:00",
    )
    case.conn.execute("UPDATE MachineDowntimes SET created_at='2026-09-09 00:30:00'")
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('DM2','Mill')")
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id,start_time,end_time,start_us,end_us,reason_code,status,created_at) "
        "VALUES ('DM1','2026-09-09 13:00:00','2026-09-09 14:00:00',?,?,'maintenance','cancelled','2026-09-09 01:00:00')",
        (_us(2026, 9, 9, 13), _us(2026, 9, 9, 14)),
    )
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id,start_time,end_time,start_us,end_us,reason_code,status,created_at) "
        "VALUES ('DM2','2026-09-09 08:00:00','2026-09-09 10:00:00',?,?,'breakdown','active','2026-09-08 02:00:00')",
        (_us(2026, 9, 9, 8), _us(2026, 9, 9, 10)),
    )
    case.conn.commit()

    calls = []
    original = downtime.stored_time

    def tracked(value):
        calls.append(value)
        return original(value)

    monkeypatch.setattr(downtime, "stored_time", tracked)
    delivery, *_ = read_dashboard_analysis(
        case.conn, query=DashboardAnalysisQuery("delivery"), as_of=NOW
    )
    assert calls == []
    assert (delivery["pagination"]["totals"]["downtimes"], delivery["pagination"]["totals"]["overlaps"]) == (1, 2)

    data, *_ = read_dashboard_analysis(
        case.conn, query=DashboardAnalysisQuery("downtime"), as_of=NOW
    )
    assert calls == ["2026-09-09 00:30:00"]
    assert len(data["downtimes"]) == 1 and len(data["overlaps"]) == 2
    assert data["downtimes"][0]["recorded_at"] == "2026-09-09T08:30:00"
    assert [row["source"]["downtimes"][0]["recorded_at"] for row in data["overlaps"]] == [
        "2026-09-09T08:30:00",
        "2026-09-09T08:30:00",
    ]


def test_dashboard_and_its_delivery_read_decode_the_plan_deferred_operations_once(dashboard_case, monkeypatch):
    """看板和它调用的交付读取共读同一版正式计划的延后清单：一次看板读取只解码一次，单条交付项读取也只解码一次。"""
    from tests.workbench.dashboard_support import NOW
    from tests.workbench.test_dashboard_pending_pool import _publish_stage_v2

    case = dashboard_case
    # 新建独立双工序批次 DB_DEF（一道排入 v2，一道待料），不在 v1 发布后给已在 v1 的 DB1 裸插工序。
    case.conn.execute(
        "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_status) "
        "VALUES ('DB_DEF','DP1','Part',2,'2026-09-12','no')"
    )
    def_scheduled_op = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_hours,setup_hours) "
        "VALUES ('DOP_DEF1','DB_DEF',1,'DT1','Turning','internal',0.5,0)"
    ).lastrowid
    deferred_op = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_hours,setup_hours) "
        "VALUES ('DOP_DEF2','DB_DEF',2,'DT1','Turning','internal',0.5,0)"
    ).lastrowid
    req_id = case.conn.execute(
        "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status) "
        "VALUES ('DB_DEF','DMAT',4,0,'no')"
    ).lastrowid
    case.conn.execute(
        "INSERT INTO BatchMaterialStages(requirement_id,operation_id) VALUES (?,?)",
        (req_id, deferred_op),
    )
    _publish_stage_v2(
        case.conn,
        [
            {"op_id": case.op, "machine_id": "DM1", "operator_id": "DO1",
             "start_time": "2026-09-10T08:00:00", "end_time": "2026-09-10T10:00:00"},
            {"op_id": def_scheduled_op, "machine_id": "DM1", "operator_id": "DO1",
             "start_time": "2026-09-10T10:00:00", "end_time": "2026-09-10T11:00:00"},
        ],
        deferred_operation_ids=[deferred_op],
    )
    case.conn.commit()
    deferred_text = f"[{deferred_op}]"
    decoded = []
    original_decode = json.JSONDecoder.decode

    def counted(decoder, text, *args, **kwargs):
        if text == deferred_text:
            decoded.append(text)
        return original_decode(decoder, text, *args, **kwargs)

    # 按文本计数：json.loads 与存储严格解码都经 JSONDecoder.decode，哪条路解都会被数到。
    monkeypatch.setattr(json.JSONDecoder, "decode", counted)
    data, *_ = read_dashboard_analysis(
        case.conn, query=DashboardAnalysisQuery("delivery"), as_of=NOW
    )
    assert len(decoded) == 1
    delivery = next(item for item in data["deliveries"] if item["batch_id"] == "DB_DEF")
    assert delivery["deferred_operation_count"] == 1

    decoded.clear()
    single = facts_module.DashboardFacts(case.conn, NOW)
    with WorkbenchDashboardService(case.conn).read_snapshot():
        single.load_plan_item({"category": "delivery", "batch_ref": delivery["batch_ref"]})
    assert len(decoded) == 1
    assert [item["deferred_operation_count"] for item in single.delivery_items] == [1]


def test_single_material_item_reads_its_batch_identity_once_by_ref(dashboard_case):
    """R3-OD-11：单条齐套项与单条交期项均通过单条强关联 SQL 一次取回活跃批次行与 (ref, revision)，零二次分查与手工回填。"""
    from data.repositories.workbench_dashboard_source_repo import _ACTIVE_BATCH_BY_REF_SQL
    from tests.workbench.dashboard_support import NOW

    case = dashboard_case
    reader = WorkbenchDashboardService(case.conn)
    with reader.read_snapshot():
        sources = reader.load(NOW)
    projected_items = reader.project(sources)["items"]
    item = next(row for row in projected_items if row["category"] == "material")
    sql = []
    case.conn.set_trace_callback(sql.append)
    with reader.read_snapshot():
        single = reader.read_command_item(item["item_ref"], NOW)
    case.conn.set_trace_callback(None)
    batch_identity_reads = [stmt for stmt in sql if "WorkbenchEntityRefs" in stmt and "kind = 'batch'" in stmt]
    assert len(batch_identity_reads) == 1, sql
    assert 'CROSS JOIN "Batches" b ON b.batch_id = r.entity_key' in batch_identity_reads[0], batch_identity_reads
    assert not any('FROM "Batches" WHERE' in stmt for stmt in sql), sql
    assert not any("FROM WorkbenchEntityRefs WHERE ref =" in stmt for stmt in sql), sql
    eqp = [
        row[3]
        for row in case.conn.execute(
            "EXPLAIN QUERY PLAN " + _ACTIVE_BATCH_BY_REF_SQL,
            (item["source"]["batch_ref"],),
        ).fetchall()
    ]
    assert any("sqlite_autoindex_WorkbenchEntityRefs_1 (ref=?)" in step for step in eqp), eqp
    assert any("sqlite_autoindex_Batches_1 (batch_id=?)" in step for step in eqp), eqp
    assert not any("SCAN " in step for step in eqp), eqp
    assert single["item_ref"] == item["item_ref"] and single["source_state"] == "current"

    delivery_sql = []
    single_delivery = facts_module.DashboardFacts(case.conn, NOW)
    case.conn.set_trace_callback(delivery_sql.append)
    try:
        with reader.read_snapshot():
            single_delivery.load_plan_item({"category": "delivery", "batch_ref": item["source"]["batch_ref"]})
    finally:
        case.conn.set_trace_callback(None)
    delivery_batch_reads = [stmt for stmt in delivery_sql if "WorkbenchEntityRefs" in stmt and "kind = 'batch'" in stmt]
    assert len(delivery_batch_reads) == 1, delivery_sql
    assert 'CROSS JOIN "Batches" b ON b.batch_id = r.entity_key' in delivery_batch_reads[0], delivery_batch_reads
    assert not any('FROM "Batches" WHERE' in stmt for stmt in delivery_sql), delivery_sql


def test_single_execution_item_of_a_seed_operation_skips_its_occupied_segments(tmp_path, monkeypatch):
    """单条报工处置只评估这道工序的报工：保留实绩的执行种子按自己的安排行投影，不展开报工分段，也不读分段的实际设备人员
    身份；处置条目与整页读到的同一条完全相同。"""
    from tests.workbench.execution_ledger_support import NOW, LedgerCase, current_database, publish_official_plan

    conn = current_database(tmp_path / "single-seed-item.sqlite")
    try:
        conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','Turning')")
        conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M1','Lathe')")
        conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T1')")
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O1','Operator')")
        conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M1')")
        conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P1','Part')")
        conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B1','P1',10)")
        case = LedgerCase(conn)
        case.op_id = case.op()
        case.plan(1, [case.op_id])
        # 计划 08:00–10:00，现场 08:00–11:30 报完整批：晚完工 90 分钟，重排时这道工序保留为执行种子。
        outcome = case.command("create", case.task(1, case.op_id), case.values(10, actual_end="2026-09-09T11:30:00"))
        assert outcome["result"] == "committed", outcome
        publish_official_plan(conn, 2, [{"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
                                         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:30:00",
                                         "lock_status": "locked", "basis_kind": "execution_seed"}])
        conn.commit()
        reader = WorkbenchDashboardService(conn)
        with reader.read_snapshot():
            sources = reader.load(NOW)
        item = next(row for row in reader.project(sources)["items"] if row["category"] == "actual")
        assert item["risk"]["code"] == "finish_late"
        monkeypatch.setattr(facts_module, "read_execution_seed_segments",
                            lambda *args, **kwargs: pytest.fail("单条处置不该展开执行种子分段"))
        with reader.read_snapshot():
            single = reader.read_command_item(item["item_ref"], NOW)
        # 整页条目公开时才落写票快照；落完后处置条目连同写票快照与整页那条一字不差。
        assert reader.public_item(single) == reader.public_item(item) and single == item
    finally:
        conn.close()


def test_reported_batches_look_up_each_reported_operation_identity_by_primary_key(dashboard_case):
    """已离开待排池的批次里“已有报工”这一支：逐条台账行按 ref 主键点查工序身份，不扫身份表；值班台整页加载不重复扫 Schedule。"""
    case = dashboard_case
    case.report()
    repo = DashboardSourceRepository(case.conn)
    sql = []
    case.conn.set_trace_callback(sql.append)
    batch_ids = repo.reported_active_batch_ids()
    case.conn.set_trace_callback(None)
    assert batch_ids == frozenset({"DB1"})
    (statement,) = sql
    assert 'FROM "Schedule"' not in statement and "ScheduleHistory" not in statement
    steps = [row[3] for row in case.conn.execute("EXPLAIN QUERY PLAN " + statement)]
    identity_steps = [step for step in steps if re.search(r"WorkbenchPlanSourceRefs AS psr\b|^(SEARCH|SCAN) psr\b", step)]
    assert identity_steps, steps
    assert all("sqlite_autoindex_WorkbenchPlanSourceRefs_1 (ref=?)" in step for step in identity_steps), steps
    sql = []
    case.conn.set_trace_callback(sql.append)
    try:
        case.read()
    finally:
        case.conn.set_trace_callback(None)
    assert not any('SELECT batch_id FROM "Schedule"' in stmt for stmt in sql), [
        stmt for stmt in sql if "Schedule" in stmt
    ]
    assert sum("FROM Schedule s LEFT JOIN Machines" in stmt for stmt in sql) == 1


def test_stale_snapshot_rejects_before_loading_sources_and_projects_outside_transaction(dashboard_case, monkeypatch):
    from core.services.workbench.dashboard import analysis as analysis_module
    from core.services.workbench.dashboard.service import WorkbenchDashboardService
    from tests.workbench.dashboard_support import api, connect

    case, sql, in_tx = dashboard_case, [], []
    original_service_project = WorkbenchDashboardService.project
    original_analysis_project = analysis_module.project_dashboard_analysis

    def tracked_service_project(service, sources):
        in_tx.append(("list", sources.facts.conn.in_transaction))
        return original_service_project(service, sources)

    def tracked_analysis_project(facts, *, query):
        in_tx.append(("analysis", facts.conn.in_transaction))
        return original_analysis_project(facts, query=query)

    monkeypatch.setattr(WorkbenchDashboardService, "project", tracked_service_project)
    monkeypatch.setattr(analysis_module, "project_dashboard_analysis", tracked_analysis_project)

    def traced_connect(path):
        conn = connect(path)
        conn.set_trace_callback(sql.append)
        return conn

    client = api(case, connect_factory=traced_connect)
    listed = client.get("/api/workbench/v1/dashboard")
    assert listed.status_code == 200, listed.get_json()
    list_token = listed.get_json()["meta"]["snapshot_ref"]
    analyzed_delivery = client.get("/api/workbench/v1/dashboard/analysis", query_string={"section": "delivery"})
    assert analyzed_delivery.status_code == 200, analyzed_delivery.get_json()
    delivery_token = analyzed_delivery.get_json()["meta"]["snapshot_ref"]
    analyzed_material = client.get("/api/workbench/v1/dashboard/analysis", query_string={"section": "material"})
    assert analyzed_material.status_code == 200, analyzed_material.get_json()
    material_token = analyzed_material.get_json()["meta"]["snapshot_ref"]
    assert in_tx == [("list", False), ("analysis", False), ("analysis", False)]

    case.conn.execute("UPDATE Materials SET remark='updated remark' WHERE material_id='DMAT'")
    case.conn.commit()

    for path, params in (
        ("/api/workbench/v1/dashboard", {"snapshot_ref": list_token}),
        ("/api/workbench/v1/dashboard/analysis", {"section": "material", "snapshot_ref": material_token}),
    ):
        sql.clear()
        in_tx.clear()
        stale = client.get(path, query_string=params)
        assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"
        selects = [stmt for stmt in sql if stmt.lstrip().upper().startswith("SELECT")]
        assert 1 <= len(selects) <= 2, selects
        assert all("WORKBENCHSOURCEREVISIONS" in stmt.upper() for stmt in selects), selects
        assert in_tx == []

    fresh_delivery = client.get(
        "/api/workbench/v1/dashboard/analysis",
        query_string={"section": "delivery", "snapshot_ref": delivery_token},
    )
    assert fresh_delivery.status_code == 200, fresh_delivery.get_json()


def test_downtime_binary_search_finds_enclosing_interval_and_preserves_capture_order():
    from tests.workbench.dashboard_support import NOW

    records = [
        {"id": 10, "machine_id": "M1", "status": "active", "start_us": _iso_us("2026-10-17T09:30:00"),
         "end_us": _iso_us("2026-10-17T10:30:00"), "reason_code": "maintenance", "reason_detail": "Captured first",
         "created_at": "2026-10-17 07:00:00", "ref": format(10, "048x"), "revision": 1},
        {"id": 11, "machine_id": "M1", "status": "active", "start_us": _iso_us("2026-10-17T08:00:00"),
         "end_us": _iso_us("2026-10-17T18:00:00"), "reason_code": "maintenance", "reason_detail": "Long enclosing downtime",
         "created_at": "2026-10-17 07:00:00", "ref": format(11, "048x"), "revision": 1},
        {"id": 12, "machine_id": "M1", "status": "active", "start_us": _iso_us("2026-10-17T08:10:00"),
         "end_us": _iso_us("2026-10-17T08:20:00"), "reason_code": "maintenance", "reason_detail": "Nested early 1",
         "created_at": "2026-10-17 07:00:00", "ref": format(12, "048x"), "revision": 1},
        {"id": 13, "machine_id": "M1", "status": "active", "start_us": _iso_us("2026-10-17T08:30:00"),
         "end_us": _iso_us("2026-10-17T08:40:00"), "reason_code": "maintenance", "reason_detail": "Nested early 2",
         "created_at": "2026-10-17 07:00:00", "ref": format(13, "048x"), "revision": 1},
        {"id": 14, "machine_id": "M1", "status": "active", "start_us": _iso_us("2026-10-17T09:15:00"),
         "end_us": _iso_us("2026-10-17T09:45:00"), "reason_code": "maintenance", "reason_detail": "Left touching",
         "created_at": "2026-10-17 07:00:00", "ref": format(14, "048x"), "revision": 1},
        {"id": 15, "machine_id": "M1", "status": "active", "start_us": _iso_us("2026-10-17T10:15:00"),
         "end_us": _iso_us("2026-10-17T10:45:00"), "reason_code": "maintenance", "reason_detail": "Right touching",
         "created_at": "2026-10-17 07:00:00", "ref": format(15, "048x"), "revision": 1},
        {"id": 16, "machine_id": "M1", "status": "active", "start_us": _iso_us("2026-10-17T10:00:00"),
         "end_us": _iso_us("2026-10-17T10:20:00"), "reason_code": "maintenance", "reason_detail": "Partial overlap",
         "created_at": "2026-10-17 07:00:00", "ref": format(16, "048x"), "revision": 1},
    ]
    base_task = {"plan_ref": "a" * 48, "operation_ref": "b" * 48, "machine_ref": "c" * 48, "batch_id": "B1", "process_label": "Turning"}
    facts = facts_module.DashboardFacts(None, NOW)
    facts.plan_state = "loaded"
    facts.tasks = [
        {**base_task, "task_ref": format(1, "048x"), "start": "2026-10-17T15:00:00", "end": "2026-10-17T16:00:00"},
        {**base_task, "task_ref": format(2, "048x"), "start": "2026-10-17T09:45:00", "end": "2026-10-17T10:15:00"},
    ]
    facts.task_rows = [
        {"schedule_id": 1, "source": "internal", "basis_kind": "planned", "machine_id": "M1",
         "start_us": _us(2026, 10, 17, 15, 0), "end_us": _us(2026, 10, 17, 16, 0)},
        {"schedule_id": 2, "source": "internal", "basis_kind": "planned", "machine_id": "M1",
         "start_us": _us(2026, 10, 17, 9, 45), "end_us": _us(2026, 10, 17, 10, 15)},
    ]
    facts.raw = {
        "MachineDowntimes": records,
        "Machines": [{"machine_id": "M1"}],
        "machine_downtime_revisions": {},
    }
    assert downtime.downtime_overlap_count(facts) == 2
    rows, state = downtime.downtime(facts)
    assert state["assessed_count"] == 2
    tail_hit, multi_hit = rows
    assert tail_hit["source"]["known_overlap_hours"] == 1.0
    assert [item["downtime_ref"] for item in tail_hit["source"]["downtimes"]] == [format(11, "048x")]
    assert tail_hit["source"]["downtimes"][0]["overlap_start"] == "2026-10-17T15:00:00"
    assert tail_hit["source"]["downtimes"][0]["overlap_end"] == "2026-10-17T16:00:00"
    # Preserves original raw capture order (10, 11, 16) and union hours (0.5h) while excluding touching windows (14, 15).
    assert multi_hit["source"]["known_overlap_hours"] == 0.5
    assert [item["downtime_ref"] for item in multi_hit["source"]["downtimes"]] == [
        format(10, "048x"),
        format(11, "048x"),
        format(16, "048x"),
    ]
    assert multi_hit["source"]["downtimes"][2]["overlap_start"] == "2026-10-17T10:00:00"
    assert multi_hit["source"]["downtimes"][2]["overlap_end"] == "2026-10-17T10:15:00"

    class _CountedSeq:
        def __init__(self, items, counter):
            self._items = items
            self._counter = counter

        def __iter__(self):
            self._counter[0] += len(self._items)
            return iter(self._items)

        def __getitem__(self, item):
            sliced = self._items[item]
            self._counter[0] += len(sliced)
            return sliced

    def _wrap_tree(node, counter):
        if node is None:
            return None
        center, span_starts, by_start, span_ends, by_end, left, right = node
        return (
            center,
            span_starts,
            _CountedSeq(by_start, counter),
            span_ends,
            _CountedSeq(by_end, counter),
            _wrap_tree(left, counter),
            _wrap_tree(right, counter),
        )

    first = datetime(2026, 1, 1)
    bulk_records = [
        {"id": 1, "machine_id": "M1", "status": "active", "start_us": datetime_to_us(first),
         "end_us": datetime_to_us(first + timedelta(minutes=10000)), "reason_code": "maintenance", "reason_detail": "Full-span enclosing",
         "created_at": "2026-10-17 07:00:00", "ref": format(1, "048x"), "revision": 1}
    ]
    for n in range(1, 5000):
        start = first + timedelta(minutes=2 * n)
        bulk_records.append({
            "id": n + 1, "machine_id": "M1", "status": "active",
            "start_us": datetime_to_us(start), "end_us": datetime_to_us(start + timedelta(minutes=1)),
            "reason_code": "maintenance", "reason_detail": "Short window", "created_at": "2026-10-17 07:00:00",
            "ref": format(n + 1, "048x"), "revision": 1,
        })
    bulk_facts = facts_module.DashboardFacts(None, NOW)
    bulk_facts.plan_state = "loaded"
    bulk_facts.tasks = []
    bulk_facts.task_rows = []
    for n in range(1, 1001):
        start = first + timedelta(minutes=2 * n)
        end = start + timedelta(minutes=1)
        bulk_facts.tasks.append({
            **base_task, "task_ref": format(n, "048x"), "start": start.isoformat(), "end": end.isoformat(),
        })
        bulk_facts.task_rows.append({"schedule_id": n, "source": "internal", "basis_kind": "planned", "machine_id": "M1",
                                     "start_us": datetime_to_us(start), "end_us": datetime_to_us(end)})
    bulk_facts.raw = {
        "MachineDowntimes": bulk_records,
        "Machines": [{"machine_id": "M1"}],
        "machine_downtime_revisions": {},
    }
    assert downtime.downtime_overlap_count(bulk_facts) == 1000
    index = bulk_facts.downtime_index()
    starts, sorted_ends, tree = index["search"]["M1"]
    candidate_hits = [0]
    index["search"]["M1"] = (starts, sorted_ends, _wrap_tree(tree, candidate_hits))
    bulk_rows, bulk_state = downtime.downtime(bulk_facts)
    assert bulk_state["assessed_count"] == 1000
    assert candidate_hits[0] == 2000
    assert sum(len(row["source"]["downtimes"]) for row in bulk_rows) == 2000
    assert [item["downtime_ref"] for item in bulk_rows[0]["source"]["downtimes"]] == [
        format(1, "048x"),
        format(2, "048x"),
    ]


def test_report_catalog_and_calibration_exports_reject_invalid_format_before_snapshot_or_slot(monkeypatch):
    from flask import Blueprint, Flask

    from web.routes.workbench import calibration as calibration_routes
    from web.routes.workbench import read_context
    from web.routes.workbench.calibration import register_calibration_routes
    from web.routes.workbench.read_budget import PLAN_READ_SLOTS
    from web.routes.workbench.reports import register_report_routes

    monkeypatch.setattr(read_context, "read_snapshot_time", lambda *_: pytest.fail("Resolved report snapshot before format check"))
    monkeypatch.setattr(calibration_routes, "resolve_read_snapshot", lambda *_: pytest.fail("Resolved calibration snapshot before format check"))
    monkeypatch.setattr(PLAN_READ_SLOTS, "slot", lambda *_: pytest.fail("Acquired PLAN_READ_SLOTS before format check"))

    app = Flask("export-format-gate")
    app.config.update(TESTING=True, SECRET_KEY="temporary-export-format-gate")
    bp = Blueprint("workbench_export_format_gate", __name__)
    register_report_routes(bp)
    register_calibration_routes(bp)
    app.register_blueprint(bp)
    client = app.test_client()

    report_resp = client.get("/api/workbench/v1/reports/downtime/export", query_string={"snapshot_ref": "unverified", "format": "pdf"})
    report_body = report_resp.get_json()
    assert report_resp.status_code == 400 and report_body["error"]["code"] == "invalid_input"
    assert report_body["error"]["message"] == "只能导出 CSV 或 XLSX，没有开始下载。请重新选择格式。"

    cal_resp = client.get("/api/workbench/v1/calibration/export", query_string={"snapshot_ref": "unverified", "format": "pdf"})
    cal_body = cal_resp.get_json()
    assert cal_resp.status_code == 400 and cal_body["error"]["code"] == "invalid_input"
    assert cal_body["error"]["message"] == "只支持 CSV 或 XLSX 格式。"


def test_delivery_combined_lookup_streams_without_temp_btree_and_preserves_revision_order(dashboard_case, monkeypatch):
    """R2-MIN-2 + R2-OD-19：交付联合查询零 TEMP B-TREE / 零 SorterSort，超预算立即中断游标，未超限按 (start_us, id) 与整页守卫 100% 一致，且看板单次检查与单条齐套零冗余物化。"""
    from core.models.workbench_command import WorkbenchCommandRejected
    from data.repositories.workbench_plan_delivery_repo import (
        _DELIVERY_OPERATIONS_AND_TASKS_SQL,
        WorkbenchPlanDeliveryRepository,
    )
    from tests.workbench.dashboard_support import NOW
    from tests.workbench.execution_ledger_support import publish_official_plan

    case = dashboard_case
    conn = case.conn
    eqp = [
        row[3]
        for row in conn.execute(
            "EXPLAIN QUERY PLAN " + _DELIVERY_OPERATIONS_AND_TASKS_SQL,
            (json.dumps(["DB1"]), 1),
        ).fetchall()
    ]
    assert any("idx_batch_operations_batch (batch_id=?)" in step for step in eqp), eqp
    assert any("idx_schedule_version_op_unique (version=? AND op_id=?)" in step for step in eqp), eqp
    assert not any("TEMP B-TREE" in step.upper() for step in eqp), eqp
    opcodes = {
        row[1]
        for row in conn.execute(
            "EXPLAIN " + _DELIVERY_OPERATIONS_AND_TASKS_SQL,
            (json.dumps(["DB1"]), 1),
        ).fetchall()
    }
    assert not (opcodes & {"SorterSort", "SorterInsert", "OpenEphemeral"}), opcodes

    extra_ops = []
    for seq in (2, 3, 4):
        op_id = conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_hours,setup_hours) "
            "VALUES (?,'DB1',?,'DT1','Turning','internal',0.5,0)",
            (f"DOP_ORD_{seq}", seq),
        ).lastrowid
        assert op_id is not None
        extra_ops.append(op_id)
    # 故意按逆时间与同 start_us 不同插入顺序发布，检验 Python (start_us, id) 与整版 idx_schedule_version_page 完全同序。
    publish_official_plan(
        conn,
        2,
        [
            {"op_id": case.op, "machine_id": "DM1", "operator_id": "DO1",
             "start_time": "2026-09-09T12:00:00", "end_time": "2026-09-09T13:00:00"},
            {"op_id": extra_ops[0], "machine_id": "DM1", "operator_id": "DO1",
             "start_time": "2026-09-09T09:00:00", "end_time": "2026-09-09T09:00:00"},
            {"op_id": extra_ops[1], "machine_id": "DM1", "operator_id": "DO1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T09:00:00"},
            {"op_id": extra_ops[2], "machine_id": "DM1", "operator_id": "DO1",
             "start_time": "2026-09-09T09:00:00", "end_time": "2026-09-09T10:00:00"},
        ],
        adopted_at="2026-09-08T12:00:00",
    )
    conn.commit()

    # 超预算快速中断：4 道已排工序在 schedule_limit=2 时只收集前 2 道即停，不扫描剩余工序。
    delivery_repo = WorkbenchPlanDeliveryRepository(conn)
    with WorkbenchDashboardService(conn).read_snapshot():
        partial_ops, partial_sched = delivery_repo.list_delivery_operations_and_tasks(2, ["DB1"], schedule_limit=2)
    assert len(partial_sched) == 2
    assert len(partial_ops["DB1"]) == 2

    reader = WorkbenchDashboardService(conn)
    with reader.read_snapshot():
        sources = reader.load(NOW)
    projected = reader.project(sources)
    delivery_item = next(row for row in projected["items"] if row["category"] == "delivery")
    material_item = next(row for row in projected["items"] if row["category"] == "material")
    batch_ref = delivery_item["anchor_ref"]
    assert sources.facts.has_plan_batch_ref(batch_ref) is True
    assert sources.facts.has_plan_batch_ref("f" * 48) is False

    # 单条交付超预算在排序前直接被 bounded 熔断。
    with monkeypatch.context() as limit_mp:
        limit_mp.setattr(facts_module, "MAX_FACT_ROWS", 2)
        with pytest.raises(WorkbenchCommandRejected) as over_budget:
            with reader.read_snapshot():
                reader.read_command_item(delivery_item["item_ref"], NOW)
        assert over_budget.value.status == 413

    # 未超预算时单条交付与整页列表的 _delivery_revisions 任务序列 100% 一致。
    with reader.read_snapshot():
        single_delivery = reader.read_command_item(delivery_item["item_ref"], NOW)
    assert reader.public_item(single_delivery) == reader.public_item(delivery_item)
    assert single_delivery["_guard"]["source_revision"] == delivery_item["_guard"]["source_revision"]

    # 单条齐套与整页列表的齐套来源版本一致。
    material_facts = facts_module.DashboardFacts(conn, NOW)
    with reader.read_snapshot():
        single_mat = material_facts.load_material_item(material_item["anchor_ref"])
    assert len(single_mat) == 1 and single_mat[0]["_guard"]["source_revision"] == material_item["_guard"]["source_revision"]
