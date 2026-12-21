"""One dashboard capture supplies its projections and calendar source reads."""

import json
import re
from collections import Counter
from datetime import date, datetime, timedelta

import pytest

from core.infrastructure.kernel_session import KernelSession
from core.infrastructure.wire_codec import BIT_DOWNTIME_OVERLAP
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import DashboardAnalysisQuery
from core.services.workbench.dashboard import calendar_capture, downtime
from core.services.workbench.dashboard import facts as facts_module
from core.services.workbench.dashboard.analysis import read_dashboard_analysis
from core.services.workbench.dashboard.analysis_projection import project_dashboard_analysis
from core.services.workbench.dashboard.service import WorkbenchDashboardService
from core.services.workbench.facts.calendar_days import CalendarDayQueries
from core.services.workbench.facts.calendar_facts import MAX_FACT_ROWS, CalendarFacts, ProjectionLimit
from core.services.workbench.facts.calendar_inputs import facts_calendar_encoder
from core.services.workbench.facts.project_frame import ProjectFrame
from core.shared.local_datetime import datetime_to_us, us_to_datetime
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
    assert normalized and not any(" FROM SQLITE_MASTER" in statement for statement in normalized)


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
    reader = WorkbenchDashboardService(case.conn)
    with monkeypatch.context() as cal_patch:
        cal_patch.setattr(
            CalendarFactsRepository,
            "downtimes",
            lambda *_a, **_kw: pytest.fail("看板仅走自身窄查询，不触发 CalendarFactsRepository.downtimes 二次查停机"),
        )
        with reader.read_snapshot():
            sources = reader.load(NOW)
        # 日历工厂只在读快照结束后按已读来源投影一次。
        assert seen == []
        scope = sources.facts.pressure["time_scope"]
    captured, = seen
    start, end = datetime.fromisoformat(scope["range_start"]), datetime.fromisoformat(scope["range_end"])
    expected = CalendarFactsRepository(case.conn).downtimes(["DM1"], end, start, limit=100)
    # Only the window's machine, its active rows that overlap the window: the calendar repository's own condition.
    assert len(expected) == 2
    assert (sorted((row["machine_id"], row["start_us"], row["end_us"]) for row in captured["downtimes"])
            == sorted((row["machine_id"], row["start_us"], row["end_us"]) for row in expected))
    assert [row["machine_id"] for row in captured["machines"]] == ["DM1"]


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
            repo = CalendarFactsRepository(case.conn)
            reader.captured("machines", repo.machines(["DM1"], limit=1))
            reader.captured("operators", repo.operators(["DO1"], limit=1))
            reader.resources(["DM1"], ["DO1"], [], start, end)
        else:
            reader.resource_states(["DM1"], ["DO1"], start, end)
        assert [(row["start_us"], row["end_us"]) for row in reader.rows["downtimes"]] == expected_sorted
        # 两种读法读出的来源在同一帧日历里投影出同一份合并后的停机窗。
        frame = ProjectFrame(["DM1"], ["DO1"])
        frame.calendar(facts_calendar_encoder(reader.rows))
        days = CalendarDayQueries(frame)
        handle = days.projection("machine", "DM1", datetime_to_us(start), datetime_to_us(end))
        days.submit(need_pieces=True, need_owned=False)
        projection = days.decode(frame.run()).projection(handle)
        windows = [{"start": us_to_datetime(low), "end": us_to_datetime(high)}
                   for low, high in projection.merged_downtimes()]
        assert windows == expected_merged
        projections.append((windows, projection.downtime_totals()))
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
    facts.task_rows = [{"schedule_id": index, "task_ref": task["task_ref"], "source": "internal",
                        "basis_kind": "planned", "machine_id": key,
                        "start_us": _us(2026, 10, 17, 8), "end_us": _us(2026, 10, 17, 9)}
                       for index, (task, key) in enumerate(zip(facts.tasks, ("M1", "M1", "M2")), start=1)]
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


@pytest.mark.parametrize(("section", "need_hit_details"), [("delivery", False), ("downtime", True)])
def test_analysis_records_counts_and_overlaps_share_one_kernel_scan(dashboard_case, monkeypatch, section, need_hit_details):
    """一次分析读取只做一次停机重叠扫描：停机分区要命中明细，其余分区只按计数模式数重叠任务。"""
    from tests.workbench.dashboard_support import NOW

    scans, original = [], KernelSession.project

    def tracked(session, request):
        if request.output_mask & BIT_DOWNTIME_OVERLAP:
            scans.append(request.need_hit_details)
        return original(session, request)

    monkeypatch.setattr(KernelSession, "project", tracked)
    data, *_ = read_dashboard_analysis(
        dashboard_case.conn, query=DashboardAnalysisQuery(section), as_of=NOW
    )
    assert scans == [need_hit_details]
    assert (data["pagination"]["totals"]["downtimes"], data["pagination"]["totals"]["overlaps"]) == (1, 1)


def test_downtime_created_at_is_converted_once_per_active_record(dashboard_case, monkeypatch):
    from tests.workbench.dashboard_support import NOW
    from tests.workbench.execution_ledger_support import publish_official_plan

    case = dashboard_case
    case.conn.execute(
        "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_status) "
        "VALUES ('DB2','DP1','Part',2,'2026-09-12','yes')"
    )
    second_op = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_us,setup_us) "
        "VALUES ('DOP2','DB2',1,'DT1','Turning','internal',1800000000,0)"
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
    original = facts_module.stored_time

    def tracked(value):
        calls.append(value)
        return original(value)

    monkeypatch.setattr(facts_module, "stored_time", tracked)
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


def test_dashboard_delivery_and_its_single_item_count_version_deferred_operations_by_batch_identity(dashboard_case):
    """看板整版交付与单条交付项都按这一版待料工序的批次永久编号索引读待料工序，交出同一份待料计数。"""
    from tests.workbench.dashboard_support import NOW
    from tests.workbench.test_dashboard_pending_pool import _publish_stage_v2

    case = dashboard_case
    # 新建独立双工序批次 DB_DEF（一道排入 v2，一道待料），不在 v1 发布后给已在 v1 的 DB1 裸插工序。
    case.conn.execute(
        "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_status) "
        "VALUES ('DB_DEF','DP1','Part',2,'2026-09-12','no')"
    )
    def_scheduled_op = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_us,setup_us) "
        "VALUES ('DOP_DEF1','DB_DEF',1,'DT1','Turning','internal',1800000000,0)"
    ).lastrowid
    deferred_op = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_us,setup_us) "
        "VALUES ('DOP_DEF2','DB_DEF',2,'DT1','Turning','internal',1800000000,0)"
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
        deferred_op_ids=[deferred_op],
    )
    case.conn.commit()

    def query_plan(statement):
        return [row[3] for row in case.conn.execute("EXPLAIN QUERY PLAN " + statement)]

    def assert_deferred_identity_read(sql):
        """这次读取里的待料工序读取走 ``(version, batch_ref)`` 索引。"""
        statement = next(stmt for stmt in sql if "FROM ScheduleDeferredOperations WHERE" in stmt)
        assert any("idx_schedule_deferred_version_batch (version=? AND batch_ref=?)" in step
                   for step in query_plan(statement)), statement

    def deferred_counts(item):
        return (item["operation_count"], item["scheduled_operation_count"], item["deferred_operation_count"],
                item["completion_state"])

    sql = []
    case.conn.set_trace_callback(sql.append)
    try:
        data, *_ = read_dashboard_analysis(
            case.conn, query=DashboardAnalysisQuery("delivery"), as_of=NOW
        )
    finally:
        case.conn.set_trace_callback(None)
    assert_deferred_identity_read(sql)
    delivery = next(item for item in data["deliveries"] if item["batch_id"] == "DB_DEF")
    assert deferred_counts(delivery) == (2, 1, 1, "deferred")

    sql.clear()
    single = facts_module.DashboardFacts(case.conn, NOW)
    case.conn.set_trace_callback(sql.append)
    try:
        with WorkbenchDashboardService(case.conn).read_snapshot():
            single.load_plan_item({"category": "delivery", "batch_ref": delivery["batch_ref"]})
    finally:
        case.conn.set_trace_callback(None)
    assert_deferred_identity_read(sql)
    assert [deferred_counts(item) for item in single.delivery_items] == [deferred_counts(delivery)]

    def marked_plan(marker):
        return query_plan(next(stmt for stmt in sql if marker in stmt))

    # 单条交付项只按点查读这一批：批头走主键，排程行走 (version, batch_id) 索引，不沿 (version, start_us, id)
    # 走整版排程行。
    assert any("sqlite_autoindex_ScheduleVersionBatches_1 (version=? AND batch_ref=?)" in step
               for step in marked_plan("FROM ScheduleVersionBatches WHERE")), sql
    rows_plan = marked_plan("FROM Schedule s WHERE")
    assert any("idx_schedule_version_batch (version=? AND batch_id=?)" in step for step in rows_plan), rows_plan
    assert not any("idx_schedule_version_page" in step for step in rows_plan), rows_plan


def test_single_material_item_reads_its_batch_identity_by_ref(dashboard_case):
    """R3-OD-11：单条齐套项载入时真实发出的活跃批次强关联查询按身份 ref 与批次主键点查、不扫表，单条载入的齐套项来源仍为
    当前；单条交期项只载入这一批。"""
    from tests.workbench.dashboard_support import NOW

    case = dashboard_case
    reader = WorkbenchDashboardService(case.conn)
    with reader.read_snapshot():
        sources = reader.load(NOW)
    projected_items = reader.project(sources)["items"]
    item = next(row for row in projected_items if row["category"] == "material")
    sql = []
    case.conn.set_trace_callback(sql.append)
    try:
        with reader.read_snapshot():
            captured = reader.load_command_item(item["item_ref"], reader.item_identity(item["item_ref"]), NOW)
    finally:
        case.conn.set_trace_callback(None)
    single = reader.project_command_item(captured)
    # trace 记下的是代入了参数的真实语句：按这一批的身份 ref 读 Batches 的那条。
    batch_reads = [stmt for stmt in sql if re.search(r"\bBatches\b", stmt) and item["source"]["batch_ref"] in stmt]
    assert batch_reads, sql
    for statement in batch_reads:
        eqp = [row[3] for row in case.conn.execute("EXPLAIN QUERY PLAN " + statement)]
        assert any("sqlite_autoindex_WorkbenchEntityRefs_1 (ref=?)" in step for step in eqp), eqp
        assert any("sqlite_autoindex_Batches_1 (batch_id=?)" in step for step in eqp), eqp
        assert not any("SCAN " in step for step in eqp), eqp
    assert single["item_ref"] == item["item_ref"] and single["source_state"] == "current"

    single_delivery = facts_module.DashboardFacts(case.conn, NOW)
    with reader.read_snapshot():
        single_delivery.load_plan_item({"category": "delivery", "batch_ref": item["source"]["batch_ref"]})
    assert [item["batch_ref"] for item in single_delivery.delivery_items] == [item["source"]["batch_ref"]]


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
                                         "basis_kind": "execution_seed"}])
        conn.commit()
        reader = WorkbenchDashboardService(conn)
        with reader.read_snapshot():
            sources = reader.load(NOW)
        item = next(row for row in reader.project(sources)["items"] if row["category"] == "actual")
        assert item["risk"]["code"] == "finish_late"
        from core.services.workbench.plan.read_context import PlanReadContext

        monkeypatch.setattr(PlanReadContext, "version_occupancy",
                            lambda *args, **kwargs: pytest.fail("单条处置不该展开版本冻结分段"))
        with reader.read_snapshot():
            captured = reader.load_command_item(item["item_ref"], reader.item_identity(item["item_ref"]), NOW)
        single = reader.project_command_item(captured)
        # 整页条目公开时才落写票快照；落完后处置条目连同写票快照与整页那条一字不差。
        assert reader.public_item(single) == reader.public_item(item) and single == item
    finally:
        conn.close()


def test_reported_batches_look_up_each_reported_operation_identity_by_primary_key(dashboard_case):
    """已离开待排池的批次里“已有报工”这一支：真实发出的查询逐条台账行按 ref 主键点查工序身份，不扫身份表。"""
    case = dashboard_case
    case.report()
    sql = []
    case.conn.set_trace_callback(sql.append)
    try:
        assert DashboardSourceRepository(case.conn).reported_active_batch_ids() == frozenset({"DB1"})
    finally:
        case.conn.set_trace_callback(None)
    identity_reads = [stmt for stmt in sql if "OperationExecutionStates" in stmt and "WorkbenchPlanSourceRefs" in stmt]
    assert identity_reads, sql
    for statement in identity_reads:
        steps = [row[3] for row in case.conn.execute("EXPLAIN QUERY PLAN " + statement)]
        identity_steps = [step for step in steps if re.search(r"WorkbenchPlanSourceRefs AS psr\b|^(SEARCH|SCAN) psr\b", step)]
        assert identity_steps, steps
        assert all("sqlite_autoindex_WorkbenchPlanSourceRefs_1 (ref=?)" in step for step in identity_steps), steps


def test_stale_snapshot_rejects_before_loading_sources_and_projects_outside_transaction(dashboard_case, monkeypatch):
    from core.infrastructure.transaction import has_active_transaction_on_current_thread
    from tests.workbench.dashboard_support import api, connect
    from web.routes.workbench import dashboard as dashboard_route
    from web.routes.workbench import dashboard_analysis as analysis_route

    case, sql, in_tx = dashboard_case, [], []
    original_board_project = dashboard_route.build_dashboard_board
    original_analysis_project = analysis_route.project_dashboard_analysis_from_chassis

    def tracked_board_project(*args, **kwargs):
        in_tx.append(("list", has_active_transaction_on_current_thread()))
        return original_board_project(*args, **kwargs)

    def tracked_analysis_project(*args, **kwargs):
        in_tx.append(("analysis", has_active_transaction_on_current_thread()))
        return original_analysis_project(*args, **kwargs)

    monkeypatch.setattr(dashboard_route, "build_dashboard_board", tracked_board_project)
    monkeypatch.setattr(analysis_route, "project_dashboard_analysis_from_chassis", tracked_analysis_project)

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
        assert selects, sql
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
        {"schedule_id": 1, "task_ref": format(1, "048x"), "source": "internal", "basis_kind": "planned",
         "machine_id": "M1", "start_us": _us(2026, 10, 17, 15, 0), "end_us": _us(2026, 10, 17, 16, 0)},
        {"schedule_id": 2, "task_ref": format(2, "048x"), "source": "internal", "basis_kind": "planned",
         "machine_id": "M1", "start_us": _us(2026, 10, 17, 9, 45), "end_us": _us(2026, 10, 17, 10, 15)},
    ]
    facts.raw = {
        "MachineDowntimes": records,
        "Machines": [{"machine_id": "M1"}],
        "machine_downtime_revisions": {},
    }
    assert facts.downtime_overlap_count() == 2
    rows, state = downtime.downtime(facts)
    assert state["assessed_count"] == 2
    tail_hit, multi_hit = rows
    assert tail_hit["source"]["known_overlap_hours"] == 1.0
    assert [item["downtime_ref"] for item in tail_hit["source"]["downtimes"]] == [format(11, "048x")]
    assert tail_hit["source"]["downtimes"][0]["overlap_start"] == "2026-10-17T15:00:00"
    assert tail_hit["source"]["downtimes"][0]["overlap_end"] == "2026-10-17T16:00:00"
    # Hits come in downtime id order (10, 11, 16) with union hours (0.5h), excluding touching windows (14, 15).
    assert multi_hit["source"]["known_overlap_hours"] == 0.5
    assert [item["downtime_ref"] for item in multi_hit["source"]["downtimes"]] == [
        format(10, "048x"),
        format(11, "048x"),
        format(16, "048x"),
    ]
    assert multi_hit["source"]["downtimes"][2]["overlap_start"] == "2026-10-17T10:00:00"
    assert multi_hit["source"]["downtimes"][2]["overlap_end"] == "2026-10-17T10:15:00"

    # 一条覆盖全程的长停机加 4,999 条短停机、1,000 道任务：每道任务恰命中长停机与自己那条短停机。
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
        bulk_facts.task_rows.append({"schedule_id": n, "task_ref": format(n, "048x"), "source": "internal",
                                     "basis_kind": "planned", "machine_id": "M1",
                                     "start_us": datetime_to_us(start), "end_us": datetime_to_us(end)})
    bulk_facts.raw = {
        "MachineDowntimes": bulk_records,
        "Machines": [{"machine_id": "M1"}],
        "machine_downtime_revisions": {},
    }
    assert bulk_facts.downtime_overlap_count() == 1000
    bulk_rows, bulk_state = downtime.downtime(bulk_facts)
    assert bulk_state["assessed_count"] == 1000
    assert sum(len(row["source"]["downtimes"]) for row in bulk_rows) == 2000
    assert [item["downtime_ref"] for item in bulk_rows[0]["source"]["downtimes"]] == [
        format(1, "048x"),
        format(2, "048x"),
    ]


@pytest.mark.parametrize("limit, rejected", [(1, True), (2, False)])
def test_downtime_intersections_over_the_fact_limit_reject_both_list_and_count(monkeypatch, limit, rejected):
    """一道任务与两条停机严格相交：累计相交对数超过上限时，停机列表与重叠计数都按读取超限拒绝；恰好等于上限照常评估。"""
    from tests.workbench.dashboard_support import NOW

    monkeypatch.setattr(downtime, "MAX_FACT_ROWS", limit)
    records = [
        {"id": index, "machine_id": "M1", "status": "active", "start_us": _us(2026, 10, 17, hour),
         "end_us": _us(2026, 10, 17, hour + 2), "reason_code": "maintenance", "reason_detail": "Stop",
         "created_at": "2026-10-17 07:00:00", "ref": format(index, "048x"), "revision": 1}
        for index, hour in ((1, 8), (2, 9))
    ]

    def facts():
        loaded = facts_module.DashboardFacts(None, NOW)
        loaded.plan_state = "loaded"
        loaded.tasks = [{"plan_ref": "a" * 48, "operation_ref": "b" * 48, "machine_ref": "c" * 48, "batch_id": "B1",
                         "process_label": "Turning", "task_ref": format(1, "048x"),
                         "start": "2026-10-17T09:00:00", "end": "2026-10-17T10:00:00"}]
        loaded.task_rows = [{"schedule_id": 1, "task_ref": format(1, "048x"), "source": "internal",
                             "basis_kind": "planned", "machine_id": "M1",
                             "start_us": _us(2026, 10, 17, 9), "end_us": _us(2026, 10, 17, 10)}]
        loaded.raw = {"MachineDowntimes": records, "Machines": [{"machine_id": "M1"}], "machine_downtime_revisions": {}}
        return loaded

    if rejected:
        for evaluate in (lambda: downtime.downtime(facts()), lambda: facts().downtime_overlap_count()):
            with pytest.raises(WorkbenchCommandRejected) as error:
                evaluate()
            assert (error.value.code, error.value.status) == ("query_too_large", 413)
        return
    assert facts().downtime_overlap_count() == 1
    rows, _ = downtime.downtime(facts())
    assert [item["downtime_ref"] for item in rows[0]["source"]["downtimes"]] == [format(1, "048x"), format(2, "048x")]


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


def test_single_delivery_item_matches_the_list_revision_order(dashboard_case):
    """R2-OD-19：单条交付项读本版这批排程行按 (start_us, id) 与整页守卫 100% 一致，且看板单次检查与单条齐套零冗余物化。"""
    from tests.workbench.dashboard_support import NOW
    from tests.workbench.execution_ledger_support import publish_official_plan

    case = dashboard_case
    conn = case.conn
    extra_ops = []
    for seq in (2, 3, 4):
        op_id = conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_us,setup_us) "
            "VALUES (?,'DB1',?,'DT1','Turning','internal',1800000000,0)",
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

    reader = WorkbenchDashboardService(conn)
    with reader.read_snapshot():
        sources = reader.load(NOW)
    projected = reader.project(sources)
    delivery_item = next(row for row in projected["items"] if row["category"] == "delivery")
    material_item = next(row for row in projected["items"] if row["category"] == "material")
    batch_ref = delivery_item["anchor_ref"]
    plan_batch_refs = set(sources.facts.raw["analysis_batch_refs"].values())
    assert batch_ref in plan_batch_refs
    assert ("f" * 48) not in plan_batch_refs

    # 单条交付与整页列表的 _delivery_revisions 任务序列 100% 一致。
    with reader.read_snapshot():
        captured_delivery = reader.load_command_item(
            delivery_item["item_ref"], reader.item_identity(delivery_item["item_ref"]), NOW)
    single_delivery = reader.project_command_item(captured_delivery)
    assert reader.public_item(single_delivery) == reader.public_item(delivery_item)
    assert single_delivery["_guard"]["source_revision"] == delivery_item["_guard"]["source_revision"]

    # 单条齐套与整页列表的齐套来源版本一致。
    material_facts = facts_module.DashboardFacts(conn, NOW)
    with reader.read_snapshot():
        single_mat = material_facts.load_material_item(material_item["anchor_ref"])
    assert len(single_mat) == 1 and single_mat[0]["_guard"]["source_revision"] == material_item["_guard"]["source_revision"]


def test_dashboard_chassis_reuses_plan_materializes_only_page_and_locks_concurrent_resource_days(
    dashboard_case, monkeypatch
):
    """共享 DashboardPlanChassis 在列表与全部分析分区间只构一次；列表续页复用板缓存且写命令 5 列身份全等；
    actual 分区仅加载当页工序报工；并发 resource_days 安全返回一致结果。"""
    from concurrent.futures import ThreadPoolExecutor

    from core.services.workbench.execution.ledger import ExecutionLedgerService
    from tests.workbench.dashboard_support import api, follow
    from tests.workbench.test_dashboard_analysis_pages import add_batch
    from web.routes.workbench import dashboard as dashboard_route
    from web.routes.workbench import dashboard_analysis as analysis_route

    case = dashboard_case
    add_batch(case, 2)
    add_batch(case, 3)
    case.conn.commit()

    chassis_builds = []
    orig_build_chassis = analysis_route.build_plan_chassis

    def tracked_chassis(*args, **kwargs):
        chassis_builds.append(True)
        return orig_build_chassis(*args, **kwargs)

    board_builds = []
    orig_build_board = dashboard_route.build_dashboard_board

    def tracked_board(*args, **kwargs):
        board_builds.append(True)
        return orig_build_board(*args, **kwargs)

    ledger_ref_counts = []
    orig_ledger_load = ExecutionLedgerService.load

    def tracked_ledger_load(self, scope, refs, **kwargs):
        ledger_ref_counts.append(len(refs))
        return orig_ledger_load(self, scope, refs, **kwargs)

    monkeypatch.setattr(analysis_route, "build_plan_chassis", tracked_chassis)
    monkeypatch.setattr(dashboard_route, "build_dashboard_board", tracked_board)
    monkeypatch.setattr(ExecutionLedgerService, "load", tracked_ledger_load)

    client = api(case)
    # 1. 首屏仅取 size=1：建 1 次底盘与 1 次板缓存。
    listed = client.get("/api/workbench/v1/dashboard", query_string={"page": 1, "size": 1})
    assert listed.status_code == 200, listed.get_json()
    listed_payload = listed.get_json()
    body = listed_payload["data"]
    token = listed_payload["meta"]["snapshot_ref"]
    assert body["page"]["total"] > 1 and len(body["items"]) == 1
    assert len(chassis_builds) == 1
    assert len(board_builds) == 1

    # 2. 固定时钟下第 2 页续第 1 页读票：命中板缓存（0 次重建底盘、0 次重建板），返回不同条目。
    page2 = client.get(
        "/api/workbench/v1/dashboard",
        query_string={"page": 2, "size": 1, "snapshot_ref": token},
    )
    assert page2.status_code == 200, page2.get_json()
    page2_items = page2.get_json()["data"]["items"]
    assert len(page2_items) == 1 and page2_items[0]["item_ref"] != body["items"][0]["item_ref"]
    assert len(chassis_builds) == 1 and len(board_builds) == 1

    # 3. 复用同一底盘跑全部 8 个分析分区（0 次重建底盘）；actual(size=1) 仅装载 1 道工序的台账！
    ledger_ref_counts.clear()
    pressure_resp = client.get("/api/workbench/v1/dashboard/analysis", query_string={"section": "pressure"})
    assert pressure_resp.status_code == 200
    resource_ref = pressure_resp.get_json()["data"]["resources"][0]["resource_ref"]
    for section in ("overview", "delivery", "timeline", "material", "downtime", "actual"):
        resp = client.get(
            "/api/workbench/v1/dashboard/analysis",
            query_string={"section": section, "page": 1, "size": 1},
        )
        assert resp.status_code == 200, (section, resp.get_json())
    assert len(chassis_builds) == 1
    assert ledger_ref_counts == [1]

    # 4. 并发多线程读同一共享底盘的 resource_days，结果 100% 一致且零竞争异常。
    baseline_days = client.get(
        "/api/workbench/v1/dashboard/analysis",
        query_string={"section": "resource_days", "resource_ref": resource_ref, "page": 1, "size": 2},
    ).get_json()["data"]["resources"][0]["days"]
    assert baseline_days

    def fetch_days(_idx):
        local_client = client.application.test_client()
        resp = local_client.get(
            "/api/workbench/v1/dashboard/analysis",
            query_string={"section": "resource_days", "resource_ref": resource_ref, "page": 1, "size": 2},
        )
        assert resp.status_code == 200, resp.get_json()
        return resp.get_json()["data"]["resources"][0]["days"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        concurrent_results = list(pool.map(fetch_days, range(8)))
    assert all(days == baseline_days for days in concurrent_results)
    assert len(chassis_builds) == 1

    # 5. 列表签出的写票据可成功提交处置（验证 5 列 identity 与 _guard 100% 匹配单条写命令）。
    first_item = body["items"][0]
    tran = client.post(
        f"/api/workbench/v1/dashboard/items/{first_item['item_ref']}/transition",
        json={
            "request_key": "chassis-guard-identity-01",
            "write_token": first_item["write_context"]["write_token"],
            "input": follow(),
        },
    )
    assert tran.status_code == 200, tran.get_json()


def test_dashboard_list_defers_db_until_after_admission_and_lane_registration(dashboard_case, monkeypatch):
    """M-01 / M-07 / M-09：在真实生产 _register_request_db_hooks 下验证非法参数（400）与坏票/同应用真实有效异域票（409）
    零真实 SQLite 开库、不推进 lane_seq；合法列表先登记 lane_seq 再按需调用 get_connection 开库。"""
    from flask import Blueprint, Flask

    from tests.workbench.dashboard_support import NOW
    from web.bootstrap import factory as factory_mod
    from web.routes.workbench.dashboard import register_dashboard_routes
    from web.routes.workbench.read_budget import PLAN_READ_SLOTS
    from web.routes.workbench.read_context import issue_read_facts, resolve_read_snapshot
    from web.runtime_host import install_wall_clock

    prod_app = Flask(__name__)
    prod_app.config["DATABASE_PATH"] = str(dashboard_case.path)
    install_wall_clock(prod_app, lambda: NOW)
    bp = Blueprint("workbench", __name__)
    register_dashboard_routes(bp)
    prod_app.register_blueprint(bp)
    factory_mod.install_workbench_request_lifecycle(prod_app)
    factory_mod._register_request_db_hooks(prod_app)

    events = []
    orig_get_connection = factory_mod.get_connection

    def tracked_get_connection(path):
        events.append("get_connection")
        return orig_get_connection(path)

    monkeypatch.setattr(factory_mod, "get_connection", tracked_get_connection)

    orig_register = PLAN_READ_SLOTS.register_lane

    def tracked_register(lane):
        events.append(("register_lane", lane))
        return orig_register(lane)

    monkeypatch.setattr(PLAN_READ_SLOTS, "register_lane", tracked_register)
    client = prod_app.test_client()

    bad_arg = client.get(
        "/api/workbench/v1/dashboard",
        query_string={"size": "999"},
        headers={"X-Workbench-Read-Lane": "lane-m01"},
    )
    assert bad_arg.status_code == 400 and events == []

    bad_token = client.get(
        "/api/workbench/v1/dashboard",
        query_string={"snapshot_ref": "not-a-valid-snapshot-token"},
        headers={"X-Workbench-Read-Lane": "lane-m01"},
    )
    assert bad_token.status_code == 409 and events == []

    # 在接收请求的同一个 Flask 应用上下文签发真实有效异域读票，先证明可解票，再验证被 dashboard binding.scope 拒绝。
    with prod_app.app_context():
        wrong_scope_token = issue_read_facts(
            {"kind": "other_scope"},
            "fp-other-domain",
            as_of="2026-09-10T12:00:00",
        )["snapshot_ref"]
        resolved = resolve_read_snapshot(wrong_scope_token)
        assert resolved.as_of == "2026-09-10T12:00:00"
    wrong_scope = client.get(
        "/api/workbench/v1/dashboard",
        query_string={"snapshot_ref": wrong_scope_token},
        headers={"X-Workbench-Read-Lane": "lane-m01"},
    )
    assert wrong_scope.status_code == 409 and events == []

    ok = client.get(
        "/api/workbench/v1/dashboard",
        headers={"X-Workbench-Read-Lane": "lane-m01"},
    )
    assert ok.status_code == 200, ok.get_json()
    assert events == [("register_lane", "lane-m01"), "get_connection"]


def test_dashboard_board_decoupled_from_chassis_gc_and_cross_version_recovery(dashboard_case, monkeypatch):
    """M-02 & M-04 & M-07：DashboardBoard 不强引用 DashboardPlanChassis；单跳发布新计划 V2 配对返回 V2
    且详情同票 200；连续双跳（V2→V3）触发 _read_paired_board_fallback 退事务调 Go 投影返回 200 且槽位恢复。"""
    import gc
    import weakref

    from tests.workbench.dashboard_support import api
    from web.read_cache import get_read_cache
    from web.routes.workbench import dashboard as dashboard_route
    from web.routes.workbench.read_budget import PLAN_READ_SLOTS

    client = api(dashboard_case)
    cache = get_read_cache(client.application)
    resp = client.get("/api/workbench/v1/dashboard")
    assert resp.status_code == 200, resp.get_json()

    chassis_key = next(k for k in cache._snapshots if isinstance(k, tuple) and k[0] == "dashboard_plan_chassis")
    board_key = next(k for k in cache._snapshots if isinstance(k, tuple) and k[0] == "dashboard_board")
    chassis_ref = weakref.ref(cache._snapshots[chassis_key].payload)
    board_obj = cache._snapshots[board_key].payload
    assert not hasattr(board_obj, "chassis")

    # 仅淘汰 chassis（保留 board 在快照槽）：底盘无强引用钉住，GC 后立即归 None。
    cache._snapshots.pop(chassis_key)
    gc.collect()
    assert chassis_ref() is None

    # 1. 单次跳变：Step 1 后真实发布正式计划 V2 -> 重取配对返回 V2，且携返回 snapshot_ref 查详情必 200。
    cache.clear()
    orig_get_chassis = dashboard_route.get_dashboard_plan_chassis
    single_hop = []

    def bump_to_v2_once(conn, **kwargs):
        result = orig_get_chassis(conn, **kwargs)
        if not single_hop:
            single_hop.append(True)
            dashboard_case.plan(2)
            dashboard_case.conn.commit()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(dashboard_route, "get_dashboard_plan_chassis", bump_to_v2_once)
        recovered = client.get("/api/workbench/v1/dashboard")
    assert recovered.status_code == 200, recovered.get_json()
    assert len(single_hop) == 1
    v2_ref = dashboard_case.conn.execute("SELECT plan_ref FROM ScheduleHistory WHERE version = 2").fetchone()[0]
    rec_body = recovered.get_json()
    assert rec_body["data"]["plan"]["plan_ref"] == v2_ref
    assert rec_body["data"]["analysis"]["plan"]["plan_ref"] == v2_ref
    first_item_ref = rec_body["data"]["items"][0]["item_ref"]
    detail = client.get(
        f"/api/workbench/v1/dashboard/items/{first_item_ref}",
        query_string={"snapshot_ref": rec_body["meta"]["snapshot_ref"]},
    )
    assert detail.status_code == 200, detail.get_json()

    # 2. 连续双跳：Step 1 后发布 V3、重试 Step 1 后再发布 V4 -> 进入 _read_paired_board_fallback 正常返回 200。
    cache.clear()
    double_hops = []

    def bump_twice(conn, **kwargs):
        result = orig_get_chassis(conn, **kwargs)
        if len(double_hops) == 0:
            double_hops.append(3)
            dashboard_case.plan(3)
            dashboard_case.conn.commit()
        elif len(double_hops) == 1:
            double_hops.append(4)
            dashboard_case.plan(4)
            dashboard_case.conn.commit()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(dashboard_route, "get_dashboard_plan_chassis", bump_twice)
        fallback_resp = client.get("/api/workbench/v1/dashboard")
    assert fallback_resp.status_code == 200, fallback_resp.get_json()
    assert double_hops == [3, 4]
    v4_ref = dashboard_case.conn.execute("SELECT plan_ref FROM ScheduleHistory WHERE version = 4").fetchone()[0]
    fb_body = fallback_resp.get_json()
    assert fb_body["data"]["plan"]["plan_ref"] == v4_ref
    assert fb_body["data"]["analysis"]["plan"]["plan_ref"] == v4_ref
    fb_detail = client.get(
        f"/api/workbench/v1/dashboard/items/{fb_body['data']['items'][0]['item_ref']}",
        query_string={"snapshot_ref": fb_body["meta"]["snapshot_ref"]},
    )
    assert fb_detail.status_code == 200, fb_detail.get_json()
    assert PLAN_READ_SLOTS._available == 2


def test_narrow_resource_days_matches_full_metrics_across_segments_concurrency_and_unread_calendar(
    tmp_path, monkeypatch
):
    """窄读 resource_days 与全量 ResourcePressureMetrics.resource_days 100% 语义一致：
    覆盖冻结实占分段/执行种子、跨天预约正反零容量扩窗、操作员并发容量、日历超限降级及板缓存去重型常驻。"""
    from core.services.material.stage_availability import MaterialReadiness
    from core.services.workbench.dashboard.execution import ActualRiskAssessment
    from core.services.workbench.dashboard.projection import MaterialBatchFact
    from tests.workbench.dashboard_support import NOW, DashboardCase, api, follow
    from tests.workbench.execution_ledger_support import LedgerCase, current_database, publish_official_plan
    from tests.workbench.plan_catalog_support import update_schedule_rows
    from web.read_cache import get_read_cache

    db_path = tmp_path / "narrow-resource-days.sqlite"
    conn = current_database(db_path)
    try:
        conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('DT1','Turning')")
        conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('DM1','Lathe 1'),('DM2','Lathe 2'),('DM3','Lathe 3')")
        conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('DM1','DT1'),('DM2','DT1'),('DM3','DT1')")
        conn.execute(
            "INSERT INTO Operators(operator_id,name,max_concurrent_machines) "
            "VALUES ('DO1','MultiOp',2),('DO2','CrossOp',1)"
        )
        conn.execute(
            "INSERT INTO OperatorMachine(operator_id,machine_id) "
            "VALUES ('DO1','DM1'),('DO1','DM2'),('DO1','DM3'),('DO2','DM2')"
        )
        conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('DP1','Part')")
        conn.execute("INSERT INTO Materials(material_id,name,unit,stock_qty) VALUES ('DMAT','Steel','kg',1000)")
        conn.execute(
            "INSERT INTO WorkCalendar(date,day_type,efficiency_bp,allow_normal,allow_urgent,periods_json) VALUES "
            "('2026-09-10','workday',10000,'yes','yes','[{\"start\":\"08:00\",\"end\":\"17:00\"}]'),"
            "('2026-09-11','holiday',10000,'no','no','[]'),"
            "('2026-09-12','workday',10000,'yes','yes','[{\"start\":\"08:00\",\"end\":\"17:00\"}]')"
        )
        conn.execute(
            "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_status) "
            "VALUES ('DB1','DP1','Part',10,'2026-09-12','yes'),('DB2','DP1','Part',10,'2026-09-12','yes')"
        )
        # 50 个已齐套批次 + 1 个缺料批次（带未来到料记录），验证 DashboardBoard 零 MaterialReadiness 常驻且只留 1 个入选批次事实。
        ready_batches = [
            (f"READY_B{idx:02d}", "DP1", f"Ready Part {idx}", 10, "2026-09-20", "yes") for idx in range(1, 51)
        ]
        conn.executemany(
            "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_status) VALUES (?,?,?,?,?,?)",
            ready_batches,
        )
        conn.executemany(
            "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status,"
            "reviewed_batch_quantity,quantity_review_required) VALUES (?,'DMAT',10,10,'yes',10,0)",
            [(row[0],) for row in ready_batches],
        )
        conn.execute(
            "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_status) "
            "VALUES ('SHORT_B01','DP1','Short Part',10,'2026-09-20','no')"
        )
        short_req_id = conn.execute(
            "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status,"
            "reviewed_batch_quantity,quantity_review_required) VALUES ('SHORT_B01','DMAT',10,2,'no',10,0)"
        ).lastrowid
        assert short_req_id is not None
        conn.execute(
            "INSERT INTO BatchMaterialArrivals(requirement_id,arrival_date,quantity) VALUES (?,'2026-09-20',8)",
            (short_req_id,),
        )

        ledger = LedgerCase(conn)
        op1 = conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_us,setup_us) "
            "VALUES ('DOP1','DB1',1,'DT1','Turning','internal',600000000,0)"
        ).lastrowid
        op2 = conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_us,setup_us) "
            "VALUES ('DOP2','DB2',1,'DT1','Turning','internal',1800000000,0)"
        ).lastrowid
        op3 = conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_us,setup_us) "
            "VALUES ('DOP3','DB1',2,'DT1','Turning','internal',1800000000,0)"
        ).lastrowid
        op4 = conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_us,setup_us) "
            "VALUES ('DOP4','DB2',2,'DT1','Turning','internal',1800000000,0)"
        ).lastrowid
        op5 = conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_us,setup_us) "
            "VALUES ('DOP5','DB1',3,'DT1','Turning','internal',720000000,0)"
        ).lastrowid
        assert op1 is not None and op2 is not None and op3 is not None and op4 is not None and op5 is not None
        publish_official_plan(
            conn,
            1,
            [
                {"op_id": op1, "machine_id": "DM1", "operator_id": "DO1",
                 "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
                {"op_id": op2, "machine_id": "DM2", "operator_id": "DO1",
                 "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
                {"op_id": op5, "machine_id": "DM3", "operator_id": "DO1",
                 "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
                {"op_id": op3, "machine_id": "DM1", "operator_id": "DO1",
                 "start_time": "2026-09-10T20:00:00", "end_time": "2026-09-11T04:00:00"},
                {"op_id": op4, "machine_id": "DM2", "operator_id": "DO2",
                 "start_time": "2026-09-11T22:00:00", "end_time": "2026-09-12T10:00:00"},
            ],
            adopted_at="2026-09-08T12:00:00",
        )
        conn.commit()
        # op1 报工晚完工，op2 部分报工（在制续占且带长备注），随后发布 v2 冻结历史实占段并带执行种子与跨天正反预约。
        r1 = ledger.command(
            "create",
            ledger.task(1, op1),
            {
                "actual_start": "2026-09-09T08:00:00",
                "actual_end": "2026-09-09T11:30:00",
                "completed_quantity": 10,
                "effective_processing_hours": 3.5,
                "actual_machine_ref": ledger.ref("machine", "DM1"),
                "actual_operator_ref": ledger.ref("operator", "DO1"),
                "remark": "长备注只存在台账，不进值班台板缓存" * 5,
            },
        )
        assert r1["result"] == "committed", r1
        r2 = ledger.command(
            "create",
            ledger.task(1, op2),
            {
                "actual_start": "2026-09-09T08:00:00",
                "actual_end": "2026-09-09T09:30:00",
                "completed_quantity": 4,
                "effective_processing_hours": 1.5,
                "actual_machine_ref": ledger.ref("machine", "DM2"),
                "actual_operator_ref": ledger.ref("operator", "DO1"),
                "remark": "在制续占长备注不驻留板缓存" * 5,
            },
        )
        assert r2["result"] == "committed", r2
        r2_report_ref = r2["data"]["rows"][0]["report_ref"]
        publish_official_plan(
            conn,
            2,
            [
                {"op_id": op1, "machine_id": "DM1", "operator_id": "DO1",
                 "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:30:00",
                 "basis_kind": "execution_seed"},
                {"op_id": op2, "machine_id": "DM2", "operator_id": "DO1",
                 "start_time": "2026-09-09T09:30:00", "end_time": "2026-09-09T11:00:00",
                 "retention_reason": "wip_continuation"},
                {"op_id": op5, "machine_id": "DM3", "operator_id": "DO1",
                 "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
                # 正组（跨天全零容量）：2026-09-10 默认班后 20:00 跨至 2026-09-11 休息日 04:00 -> zero_capacity_reservation=True
                {"op_id": op3, "machine_id": "DM1", "operator_id": "DO1",
                 "start_time": "2026-09-10T20:00:00", "end_time": "2026-09-11T04:00:00"},
                # 反组（跨天休息日延至次日工作班）：2026-09-11 休息日 22:00 跨至 2026-09-12 班内 10:00 -> zero_capacity_reservation=False
                {"op_id": op4, "machine_id": "DM2", "operator_id": "DO2",
                 "start_time": "2026-09-11T22:00:00", "end_time": "2026-09-12T10:00:00"},
            ],
            adopted_at="2026-09-09T12:00:00",
        )
        conn.commit()

        case = DashboardCase(db_path, conn, op1)
        client = api(case)
        listed = client.get("/api/workbench/v1/dashboard")
        assert listed.status_code == 200, listed.get_json()
        list_body = listed.get_json()

        # 1. 验证底盘与板缓存结构：执行种子与在制续占冻结历史段均非空；板缓存零 MaterialReadiness、零旧伪宽报工结构。
        cache = get_read_cache(client.application)
        chassis_entry = next(v.payload for k, v in cache._snapshots.items() if isinstance(k, tuple) and k[0] == "dashboard_plan_chassis")
        board_entry = next(v.payload for k, v in cache._snapshots.items() if isinstance(k, tuple) and k[0] == "dashboard_board")
        assert not hasattr(chassis_entry, "resource_days_store")
        assert not hasattr(chassis_entry, "delivery")
        assert chassis_entry.delivery_summary is not None
        assert chassis_entry.tasks_by_batch["DB1"][0] is chassis_entry.tasks[0]
        assert chassis_entry.downtime_hits is not None
        assert len(chassis_entry.downtime_hits.tasks) == 4
        assert all(any(t is item for item in chassis_entry.tasks) for t in chassis_entry.downtime_hits.tasks)
        internal_tasks = [t for t in chassis_entry.tasks if t.source == "internal"]
        assert len(internal_tasks) == 5
        assert all(t.op_code is None for t in internal_tasks)

        seed_tasks = [t for t in chassis_entry.tasks if t.retention_reason == "report_protected"]
        wip_tasks = [t for t in chassis_entry.tasks if t.retention_reason == "wip_continuation"]
        assert seed_tasks and all(any(seg.role == "actual" for seg in t.occupied_segments) for t in seed_tasks)
        assert wip_tasks and all(any(seg.role == "actual" for seg in t.occupied_segments) for t in wip_tasks)

        assert not hasattr(board_entry, "execution_facts")
        assert not hasattr(board_entry, "material_selected")
        assert not hasattr(board_entry, "material_availability")
        assert not hasattr(board_entry, "material_by_id")
        assert not any(isinstance(val, MaterialReadiness) for val in vars(board_entry).values())
        actual_entries = [entry for entry in board_entry.entries if entry.category == "actual"]
        assert actual_entries and all(isinstance(entry.payload_key[1], ActualRiskAssessment) for entry in actual_entries)
        material_entries = [entry for entry in board_entry.entries if entry.category == "material"]
        assert len(material_entries) == 1
        assert isinstance(material_entries[0].payload_key, MaterialBatchFact)
        assert material_entries[0].payload_key.batch_id == "SHORT_B01"
        assert len(material_entries[0].payload_key.requirements) == 1
        assert material_entries[0].payload_key.requirements[0].arrival_revision

        # 2a. 按真实报工 report_ref 精确选中目标 actual 风险项与 SHORT_B01 缺料项，验证详情 source 全等与写命令 _guard 字节级一致。
        actual_item = next(
            row
            for row in list_body["data"]["items"]
            if row["category"] == "actual" and r2_report_ref in row["source"]["report_refs"]
        )
        assert actual_item["source"]["report_refs"] == [r2_report_ref]
        material_item = next(
            row
            for row in list_body["data"]["items"]
            if row["category"] == "material" and row["source"]["batch_id"] == "SHORT_B01"
        )
        detail = client.get(
            f"/api/workbench/v1/dashboard/items/{actual_item['item_ref']}",
            query_string={"snapshot_ref": list_body["meta"]["snapshot_ref"]},
        )
        assert detail.status_code == 200, detail.get_json()
        assert detail.get_json()["data"]["item"]["source"] == actual_item["source"]
        mat_detail = client.get(
            f"/api/workbench/v1/dashboard/items/{material_item['item_ref']}",
            query_string={"snapshot_ref": list_body["meta"]["snapshot_ref"]},
        )
        assert mat_detail.status_code == 200, mat_detail.get_json()
        assert mat_detail.get_json()["data"]["item"]["source"] == material_item["source"]
        tran = client.post(
            f"/api/workbench/v1/dashboard/items/{actual_item['item_ref']}/transition",
            json={
                "request_key": "actual-assessment-guard-01",
                "write_token": actual_item["write_context"]["write_token"],
                "input": follow(),
            },
        )
        assert tran.status_code == 200, tran.get_json()

        # 2b. SHORT_B01 缺料风险项（含未来到料记录）写命令真实提交 200，并验证修改未来到料后旧写票被 409 拦截。
        mat_tran = client.post(
            f"/api/workbench/v1/dashboard/items/{material_item['item_ref']}/transition",
            json={
                "request_key": "material-batch-fact-guard-01",
                "write_token": material_item["write_context"]["write_token"],
                "input": follow(),
            },
        )
        assert mat_tran.status_code == 200, mat_tran.get_json()
        # 重取带新修订的写票，再修改未来到料数量，确认未来到料修订进入 _guard 并拦住旧写票（409）。
        refreshed_list = client.get("/api/workbench/v1/dashboard").get_json()
        refreshed_mat = next(
            row
            for row in refreshed_list["data"]["items"]
            if row["category"] == "material" and row["source"]["batch_id"] == "SHORT_B01"
        )
        conn.execute("UPDATE BatchMaterialArrivals SET quantity = 7 WHERE requirement_id = ?", (short_req_id,))
        conn.commit()
        stale_mat_tran = client.post(
            f"/api/workbench/v1/dashboard/items/{refreshed_mat['item_ref']}/transition",
            json={
                "request_key": "material-future-arrival-stale-01",
                "write_token": refreshed_mat["write_context"]["write_token"],
                "input": follow(remark="stale after future arrival edit"),
            },
        )
        assert stale_mat_tran.status_code == 409, stale_mat_tran.get_json()

        # 3. 差分对账：5 个资源（含跨天零容量正组 DM1/DO1 与跨天非零容量反组 DM2/DO2）在 size=1 与 size=2 下逐字段全等。
        pressure = client.get("/api/workbench/v1/dashboard/analysis", query_string={"section": "pressure"}).get_json()["data"]
        assert len(pressure["resources"]) == 5
        by_label = {row["label"]: row for row in pressure["resources"]}
        for res in pressure["resources"]:
            for page_size, page_count in ((1, 4), (2, 2)):
                for page_no in range(1, page_count + 1):
                    narrow_doc = client.get(
                        "/api/workbench/v1/dashboard/analysis",
                        query_string={
                            "section": "resource_days",
                            "resource_ref": res["resource_ref"],
                            "page": page_no,
                            "size": page_size,
                        },
                    )
                    assert narrow_doc.status_code == 200, narrow_doc.get_json()
                    full_doc, *_ = read_dashboard_analysis(
                        conn,
                        query=DashboardAnalysisQuery(
                            "resource_days", number=page_no, size=page_size, resource_ref=res["resource_ref"]
                        ),
                        as_of=NOW,
                    )
                    assert narrow_doc.get_json()["data"]["resources"] == full_doc["resources"]

        # 显式验证正反两组在单天页（size=1）上的 zero_capacity_reservation 结论非空跑。
        for positive_label in ("Lathe 1", "MultiOp"):
            day_0911 = client.get(
                "/api/workbench/v1/dashboard/analysis",
                query_string={
                    "section": "resource_days",
                    "resource_ref": by_label[positive_label]["resource_ref"],
                    "page": 3,
                    "size": 1,
                },
            ).get_json()["data"]["resources"][0]["days"][0]
            assert day_0911["date"] == "2026-09-11"
            assert day_0911["zero_capacity_reservation"] is True
        for negative_label in ("Lathe 2", "CrossOp"):
            day_0911 = client.get(
                "/api/workbench/v1/dashboard/analysis",
                query_string={
                    "section": "resource_days",
                    "resource_ref": by_label[negative_label]["resource_ref"],
                    "page": 3,
                    "size": 1,
                },
            ).get_json()["data"]["resources"][0]["days"][0]
            assert day_0911["date"] == "2026-09-11"
            assert day_0911["task_count"] >= 1
            assert day_0911["zero_capacity_reservation"] is False

        # 4. 日历超限降级（UnreadCalendar）下切到 2026-09-09 的 DO1 真实人员并发日，验证并发重叠与降级原因逐字段全等。
        update_schedule_rows(
            conn, 2, where="op_id = ?", params=(op4,), start_time="2010-01-04T08:00:00", end_time="2010-01-04T11:00:00"
        )
        conn.commit()
        cache.clear()
        unread_pressure = client.get("/api/workbench/v1/dashboard/analysis", query_string={"section": "pressure"}).get_json()["data"]
        op_res = next(row for row in unread_pressure["resources"] if row["kind"] == "operator" and row["label"] == "MultiOp")
        concurrent_page = (date(2026, 9, 9) - date(2010, 1, 4)).days + 1
        narrow_unread = client.get(
            "/api/workbench/v1/dashboard/analysis",
            query_string={
                "section": "resource_days",
                "resource_ref": op_res["resource_ref"],
                "page": concurrent_page,
                "size": 1,
            },
        )
        assert narrow_unread.status_code == 200, narrow_unread.get_json()
        full_unread, *_ = read_dashboard_analysis(
            conn,
            query=DashboardAnalysisQuery("resource_days", number=concurrent_page, size=1, resource_ref=op_res["resource_ref"]),
            as_of=NOW,
        )
        narrow_days = narrow_unread.get_json()["data"]["resources"][0]["days"]
        assert len(narrow_days) == 1
        assert narrow_days[0]["date"] == "2026-09-09"
        assert narrow_days[0]["task_count"] >= 2
        assert narrow_days[0]["span_overlap_us"] == 2 * 3600 * 1_000_000
        assert narrow_days[0]["calendar_state"] == "unavailable"
        assert narrow_unread.get_json()["data"]["resources"] == full_unread["resources"]
    finally:
        conn.close()


def test_stale_ticket_queued_behind_busy_slot_rejects_without_recomputing_chassis(dashboard_case, monkeypatch):
    """读槽占满排队期间来源修订推进：持旧票请求 /dashboard 与 /dashboard/analysis 在槽内零重查底盘、
    零污染 K=2 快照槽直接报 409；同波合法无票请求正常成功且 _inflight 归零。"""
    import threading
    import time

    from tests.workbench.dashboard_support import api
    from web.read_cache import get_read_cache
    from web.routes.workbench import dashboard as dashboard_route
    from web.routes.workbench import dashboard_analysis as dashboard_analysis_route
    from web.routes.workbench.read_budget import ReadBudget

    client = api(dashboard_case)
    app = client.application
    cache = get_read_cache(app)

    def wait_until(predicate, message: str, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        raise AssertionError(message)

    orig_capture = dashboard_analysis_route.capture_plan_chassis_facts

    def run_queued_stale_scenario(*, path: str, query_params: dict, version_to_publish: int, with_fresh_waiter: bool):
        cache.clear()
        initial = client.get(path, query_string=query_params)
        assert initial.status_code == 200, initial.get_json()
        old_token = initial.get_json()["meta"]["snapshot_ref"]
        cache.clear()

        budget = ReadBudget(1)
        blocker_holding = threading.Event()
        release_blocker = threading.Event()
        capture_calls = []
        results = {}

        def tracked_capture(conn, **kwargs):
            capture_calls.append(True)
            return orig_capture(conn, **kwargs)

        def hold_slot() -> None:
            with budget.slot():
                blocker_holding.set()
                assert release_blocker.wait(5)

        def run_stale() -> None:
            resp = app.test_client().get(path, query_string={**query_params, "snapshot_ref": old_token})
            results["stale"] = (resp.status_code, resp.get_json())

        def run_fresh() -> None:
            resp = app.test_client().get(path, query_string=query_params)
            results["fresh"] = (resp.status_code, resp.get_json())

        with monkeypatch.context() as patch:
            patch.setattr(dashboard_route, "PLAN_READ_SLOTS", budget)
            patch.setattr(dashboard_analysis_route, "PLAN_READ_SLOTS", budget)
            patch.setattr(dashboard_analysis_route, "capture_plan_chassis_facts", tracked_capture)

            t_blocker = threading.Thread(target=hold_slot)
            t_stale = threading.Thread(target=run_stale)
            t_blocker.start()
            assert blocker_holding.wait(5)

            t_stale.start()
            wait_until(lambda: len(budget._waiting) == 1, f"stale request on {path} did not queue on read slot")

            t_fresh = None
            if with_fresh_waiter:
                orig_wait = threading.Event.wait
                waiter_parked = threading.Event()

                def tracked_wait(self_ev, timeout=None):
                    if threading.current_thread() is t_fresh:
                        waiter_parked.set()
                    return orig_wait(self_ev, timeout)

                patch.setattr(threading.Event, "wait", tracked_wait)
                t_fresh = threading.Thread(target=run_fresh)
                t_fresh.start()
                assert waiter_parked.wait(5), f"fresh waiter on {path} did not join inflight flight"

            dashboard_case.plan(version_to_publish)
            dashboard_case.conn.commit()
            release_blocker.set()

            t_blocker.join(5)
            t_stale.join(5)
            if t_fresh is not None:
                t_fresh.join(5)

        assert not t_blocker.is_alive() and not t_stale.is_alive()
        assert results["stale"][0] == 409, results["stale"]
        assert results["stale"][1]["error"]["code"] == "snapshot_stale"
        assert len(cache._inflight) == 0
        if with_fresh_waiter:
            assert t_fresh is not None and not t_fresh.is_alive()
            assert results["fresh"][0] == 200, results["fresh"]
            expected_plan_ref = dashboard_case.conn.execute(
                "SELECT plan_ref FROM ScheduleHistory WHERE version = ?", (version_to_publish,)
            ).fetchone()[0]
            assert results["fresh"][1]["data"]["plan"]["plan_ref"] == expected_plan_ref
            assert len(capture_calls) == 1
        else:
            assert capture_calls == []
            assert len(cache._snapshots) == 0

    # 1. /dashboard 独自旧票排队零重查、零污染快照槽，以及同波合法无票请求正常成功。
    run_queued_stale_scenario(path="/api/workbench/v1/dashboard", query_params={}, version_to_publish=2, with_fresh_waiter=False)
    run_queued_stale_scenario(path="/api/workbench/v1/dashboard", query_params={}, version_to_publish=3, with_fresh_waiter=True)

    # 2. /dashboard/analysis 非微分区（delivery）与微分区（material）旧票排队零重查、零污染快照槽，以及同波无票成功。
    run_queued_stale_scenario(
        path="/api/workbench/v1/dashboard/analysis",
        query_params={"section": "delivery"},
        version_to_publish=4,
        with_fresh_waiter=False,
    )
    run_queued_stale_scenario(
        path="/api/workbench/v1/dashboard/analysis",
        query_params={"section": "delivery"},
        version_to_publish=5,
        with_fresh_waiter=True,
    )
    run_queued_stale_scenario(
        path="/api/workbench/v1/dashboard/analysis",
        query_params={"section": "material"},
        version_to_publish=6,
        with_fresh_waiter=False,
    )
    run_queued_stale_scenario(
        path="/api/workbench/v1/dashboard/analysis",
        query_params={"section": "material"},
        version_to_publish=7,
        with_fresh_waiter=True,
    )


def test_chassis_leader_private_admission_does_not_reject_same_wave_fresh_ticket_waiters(dashboard_case, monkeypatch):
    """A2-01：get_dashboard_plan_chassis 仅私核 Leader 票据、不向同波 Waiter 广播细粒度修订。
    验证反向时序（旧票 Leader 停在投影阶段、细修订推进后合法新票成为同波 Waiter）及三线程跨基础键等待 + 细修订推进：
    旧票 Leader 返 409，合法新票与跨基础键 Waiter 均复用 18 键底盘返 200。"""
    import threading

    from tests.workbench.dashboard_support import api
    from web.read_cache import _CACHE_EXTENSION, WorkbenchReadCache, get_read_cache
    from web.routes.workbench import dashboard as dashboard_route
    from web.routes.workbench import dashboard_analysis as dashboard_analysis_route
    from web.routes.workbench.read_budget import ReadBudget

    client = api(dashboard_case)
    app = client.application
    primary_cache = get_read_cache(app)
    orig_build_chassis = dashboard_analysis_route.build_plan_chassis
    orig_dash_revs = dashboard_route.read_source_revisions
    orig_analysis_revs = dashboard_analysis_route.read_source_revisions
    orig_event_wait = threading.Event.wait

    def issue_fresh_token_via_http(path: str, query_params: dict) -> str:
        temp_cache = WorkbenchReadCache()
        app.extensions[_CACHE_EXTENSION] = temp_cache
        try:
            resp = app.test_client().get(path, query_string=query_params)
            assert resp.status_code == 200, resp.get_json()
            return resp.get_json()["meta"]["snapshot_ref"]
        finally:
            app.extensions[_CACHE_EXTENSION] = primary_cache

    def run_reverse_order(*, path: str, query_params: dict, material_label: str) -> None:
        primary_cache.clear()
        old_token = client.get(path, query_string=query_params).get_json()["meta"]["snapshot_ref"]
        primary_cache.clear()

        budget = ReadBudget(2)
        leader_in_project = threading.Event()
        release_leader = threading.Event()
        waiter_parked = threading.Event()
        primary_builds = []
        results = {}
        holder: dict = {}

        def gated_build_chassis(facts, base_revs):
            cur = threading.current_thread()
            if cur in holder.values():
                primary_builds.append(True)
            if cur is holder.get("leader"):
                leader_in_project.set()
                assert release_leader.wait(5)
            return orig_build_chassis(facts, base_revs)

        def tracked_wait(self_ev, timeout=None):
            if threading.current_thread() is holder.get("waiter") and any(
                flight.event is self_ev for flight in primary_cache._inflight.values()
            ):
                waiter_parked.set()
            return orig_event_wait(self_ev, timeout)

        def run_leader() -> None:
            resp = app.test_client().get(path, query_string={**query_params, "snapshot_ref": old_token})
            results["leader"] = (resp.status_code, resp.get_json())

        def run_waiter(new_token: str) -> None:
            resp = app.test_client().get(path, query_string={**query_params, "snapshot_ref": new_token})
            results["waiter"] = (resp.status_code, resp.get_json())

        with monkeypatch.context() as patch:
            patch.setattr(dashboard_route, "PLAN_READ_SLOTS", budget)
            patch.setattr(dashboard_analysis_route, "PLAN_READ_SLOTS", budget)
            patch.setattr(dashboard_analysis_route, "build_plan_chassis", gated_build_chassis)
            patch.setattr(dashboard_route, "build_plan_chassis", gated_build_chassis)
            patch.setattr(threading.Event, "wait", tracked_wait)

            t_leader = threading.Thread(target=run_leader)
            holder["leader"] = t_leader
            t_leader.start()
            assert leader_in_project.wait(5), f"leader on {path} did not reach build_plan_chassis"

            # 修改 Materials 仅推进细粒度修订，18 基础键保持不变。
            dashboard_case.conn.execute(
                "UPDATE Materials SET name = ? WHERE material_id = 'DMAT'",
                (material_label,),
            )
            dashboard_case.conn.commit()
            new_token = issue_fresh_token_via_http(path, query_params)

            t_waiter = threading.Thread(target=run_waiter, args=(new_token,))
            holder["waiter"] = t_waiter
            t_waiter.start()
            assert waiter_parked.wait(5), f"fresh-ticket waiter on {path} did not join leader flight"

            release_leader.set()
            t_leader.join(5)
            t_waiter.join(5)

        assert not t_leader.is_alive() and not t_waiter.is_alive()
        assert results["leader"][0] == 409, results["leader"]
        assert results["leader"][1]["error"]["code"] == "snapshot_stale"
        assert results["waiter"][0] == 200, results["waiter"]
        if path.endswith("/dashboard"):
            mat_item = next(row for row in results["waiter"][1]["data"]["items"] if row["category"] == "material")
            assert mat_item["source"]["requirements"][0]["label"] == material_label
        assert len(primary_builds) == 1
        assert len(primary_cache._inflight) == 0
        assert budget._available == 2

    def run_three_thread_cross_base(*, path: str, query_params: dict, version_to_publish: int, material_label: str) -> None:
        primary_cache.clear()
        budget = ReadBudget(2)
        cross_probed = threading.Event()
        release_cross = threading.Event()
        leader_in_project = threading.Event()
        release_leader = threading.Event()
        cross_parked = threading.Event()
        waiter_parked = threading.Event()
        cross_paused = []
        primary_builds = []
        results = {}
        holder: dict = {}

        def wrap_revs(orig_fn):
            def gated_revs(conn, keys):
                revs = orig_fn(conn, keys)
                if threading.current_thread() is holder.get("cross") and not cross_paused:
                    cross_paused.append(True)
                    cross_probed.set()
                    assert release_cross.wait(5)
                return revs

            return gated_revs

        def gated_build_chassis(facts, base_revs):
            cur = threading.current_thread()
            if cur in holder.values():
                primary_builds.append(True)
            if cur is holder.get("leader"):
                leader_in_project.set()
                assert release_leader.wait(5)
            return orig_build_chassis(facts, base_revs)

        def tracked_wait(self_ev, timeout=None):
            cur = threading.current_thread()
            if any(flight.event is self_ev for flight in primary_cache._inflight.values()):
                if cur is holder.get("cross"):
                    cross_parked.set()
                elif cur is holder.get("waiter"):
                    waiter_parked.set()
            return orig_event_wait(self_ev, timeout)

        def run_cross() -> None:
            resp = app.test_client().get(path, query_string=query_params)
            results["cross"] = (resp.status_code, resp.get_json())

        def run_leader(old_b1_token: str) -> None:
            resp = app.test_client().get(path, query_string={**query_params, "snapshot_ref": old_b1_token})
            results["leader"] = (resp.status_code, resp.get_json())

        def run_waiter(new_b1_token: str) -> None:
            resp = app.test_client().get(path, query_string={**query_params, "snapshot_ref": new_b1_token})
            results["waiter"] = (resp.status_code, resp.get_json())

        with monkeypatch.context() as patch:
            patch.setattr(dashboard_route, "PLAN_READ_SLOTS", budget)
            patch.setattr(dashboard_analysis_route, "PLAN_READ_SLOTS", budget)
            patch.setattr(dashboard_route, "read_source_revisions", wrap_revs(orig_dash_revs))
            patch.setattr(dashboard_analysis_route, "read_source_revisions", wrap_revs(orig_analysis_revs))
            patch.setattr(dashboard_analysis_route, "build_plan_chassis", gated_build_chassis)
            patch.setattr(dashboard_route, "build_plan_chassis", gated_build_chassis)
            patch.setattr(threading.Event, "wait", tracked_wait)

            # 线程 1：在旧基础键（V_old）读完 probe_revs 后暂停，随后发布新版本推进基础键。
            t_cross = threading.Thread(target=run_cross)
            holder["cross"] = t_cross
            t_cross.start()
            assert cross_probed.wait(5), f"cross-base thread on {path} did not probe old base revisions"

            dashboard_case.plan(version_to_publish)
            dashboard_case.conn.commit()
            old_b1_token = issue_fresh_token_via_http(path, query_params)
            primary_cache.clear()

            # 线程 2：携 (B1, M0) 票成为 B1 底盘 Leader，核票后停在 build_plan_chassis。
            t_leader = threading.Thread(target=run_leader, args=(old_b1_token,))
            holder["leader"] = t_leader
            t_leader.start()
            assert leader_in_project.wait(5), f"B1 leader on {path} did not reach build_plan_chassis"

            # 推进细修订（M0 -> M1，B1 不变）并签出合法新票 (B1, M1)。
            dashboard_case.conn.execute(
                "UPDATE Materials SET name = ? WHERE material_id = 'DMAT'",
                (material_label,),
            )
            dashboard_case.conn.commit()
            new_b1_token = issue_fresh_token_via_http(path, query_params)

            # 放行线程 1 携旧 probe=B0 入槽发现 actual_key=B1 != B0 并挂上 wait_flight(B1)；同时线程 3 携新票挂上 flight(B1)。
            release_cross.set()
            assert cross_parked.wait(5), f"cross-base thread on {path} did not park on wait_flight"

            t_waiter = threading.Thread(target=run_waiter, args=(new_b1_token,))
            holder["waiter"] = t_waiter
            t_waiter.start()
            assert waiter_parked.wait(5), f"fresh-ticket waiter on {path} did not join B1 flight"

            release_leader.set()
            t_cross.join(5)
            t_leader.join(5)
            t_waiter.join(5)

        assert not t_cross.is_alive() and not t_leader.is_alive() and not t_waiter.is_alive()
        expected_plan_ref = dashboard_case.conn.execute(
            "SELECT plan_ref FROM ScheduleHistory WHERE version = ?", (version_to_publish,)
        ).fetchone()[0]
        assert results["leader"][0] == 409, results["leader"]
        assert results["leader"][1]["error"]["code"] == "snapshot_stale"
        assert results["cross"][0] == 200, results["cross"]
        assert results["cross"][1]["data"]["plan"]["plan_ref"] == expected_plan_ref
        assert results["waiter"][0] == 200, results["waiter"]
        assert results["waiter"][1]["data"]["plan"]["plan_ref"] == expected_plan_ref
        assert len(primary_builds) == 1
        assert len(primary_cache._inflight) == 0
        assert budget._available == 2

    # 1. 双线程反向时序：/dashboard 与 /dashboard/analysis?section=material。
    run_reverse_order(path="/api/workbench/v1/dashboard", query_params={}, material_label="Steel-Rev-Dash")
    run_reverse_order(
        path="/api/workbench/v1/dashboard/analysis",
        query_params={"section": "material"},
        material_label="Steel-Rev-Mat",
    )

    # 2. 三线程跨基础键等待 + 细修订推进：/dashboard 与 /dashboard/analysis?section=material。
    run_three_thread_cross_base(
        path="/api/workbench/v1/dashboard",
        query_params={},
        version_to_publish=2,
        material_label="Steel-Cross-Dash",
    )
    run_three_thread_cross_base(
        path="/api/workbench/v1/dashboard/analysis",
        query_params={"section": "material"},
        version_to_publish=3,
        material_label="Steel-Cross-Mat",
    )
