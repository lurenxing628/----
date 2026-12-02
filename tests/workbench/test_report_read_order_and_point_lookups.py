"""报表的读取次序、单工序点查的索引、读事务外的统计计算、CSV 流式下载与准入定型。"""

import codecs
import csv
import io
import re
from contextlib import contextmanager
from datetime import date, datetime

import pytest
from flask import Blueprint, Flask, g
from werkzeug.http import parse_options_header

from core.models.workbench_plan_scope import PlanReadScope
from core.models.workbench_report import REPORT_SCOPE_KEYS, ReportScope
from core.models.workbench_report_catalog import ReportCatalogScope
from core.services.common.excel_templates import sanitize_export_cell
from core.services.report import report_engine, utilization_calendars
from core.services.workbench.execution.actual_gantt_scope import ActualGanttScope
from core.services.workbench.facts.export_names import export_stamp
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from core.services.workbench.report import exports
from core.shared.local_datetime import LocalWindow, datetime_to_us, plan_finish_bounds_us
from data.repositories.machine_downtime_repo import MachineDowntimeRepository
from data.repositories.workbench_report_facts_repo import WorkbenchReportFactsRepository
from tests.workbench.execution_ledger_support import ledger_case as ledger_fixture  # noqa: F401
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.schedule_batch_support import capture_statements
from web import public_token_registry
from web.routes.workbench.read_budget import PLAN_READ_SLOTS
from web.routes.workbench.reports import register_report_routes
from web.runtime_host import install_wall_clock

CATALOG = "/api/workbench/v1/reports/"
ANALYTICS = "/api/workbench/v1/analytics"
# 含两端 65 天，超过手填日期 62 天的上限。
LONG_FROM, LONG_TO = "2026-09-01", "2026-11-04"
_DETAIL_READ = re.compile(r"FROM Schedule s\b|MachineDowntimes|WorkbenchProductionReports|WorkCalendar")


def _client(case):
    app = Flask("report-read-order")
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY="report-read-order-test")
    bp = Blueprint("report_read_order", __name__)
    register_report_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def database():
        g.db = case.conn

    return app.test_client()


@contextmanager
def _statements(conn):
    seen = []
    conn.set_trace_callback(seen.append)
    try:
        yield seen
    finally:
        conn.set_trace_callback(None)


@contextmanager
def _tracked_slot(monkeypatch):
    held = []

    @contextmanager
    def slot(*_):
        held.append(True)
        try:
            yield
        finally:
            held.pop()

    monkeypatch.setattr(PLAN_READ_SLOTS, "slot", slot)
    yield held


def test_stale_tokens_fail_before_the_62_day_limit_and_long_typed_ranges_read_no_details(ledger_case):
    case = ledger_case
    machine_ref = case.ref("machine", "M1")
    client = _client(case)
    catalog_long = {"window_date_from": LONG_FROM, "window_date_to": LONG_TO}
    analytics_long = {"plan_finish_date_from": LONG_FROM, "plan_finish_date_to": LONG_TO}
    requests = [(CATALOG + "utilization", catalog_long), (CATALOG + "downtime", catalog_long), (ANALYTICS, analytics_long),
                # 带活跃设备筛选时，整份计划的报工资源目录也在 62 天核验之后才读。
                (ANALYTICS, {**analytics_long, "resource_type": "machine", "resource_ref": machine_ref})]
    for url, long_range in requests:
        token = client.get(url).get_json()["meta"]["snapshot_ref"]
        # 拿旧票改了范围：先报数据已更新，而不是跨度超限。
        stale = client.get(url, query_string={**long_range, "snapshot_ref": token})
        assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale", (url, stale.get_json())
        with _statements(case.conn) as statements:
            fresh = client.get(url, query_string=long_range)
        assert fresh.status_code == 422 and fresh.get_json()["error"]["message"] == "日期范围不能超过 62 天"
        assert [sql for sql in statements if _DETAIL_READ.search(sql)] == [], url


def _query_plan(conn, sql, params):
    return [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)]


def test_operation_detail_is_a_point_lookup(ledger_case, monkeypatch):
    case = ledger_case
    operation_ref = case.conn.execute("SELECT operation_ref FROM Schedule WHERE version = 1").fetchone()[0]
    case.command("create", case.task(1, case.op_id), case.values(1))
    repo = WorkbenchReportFactsRepository(case.conn)
    statements = capture_statements(monkeypatch, repo)

    day = date(2026, 9, 9)
    rows = repo.operation_plan_rows(1, operation_ref, finish_bounds_us=plan_finish_bounds_us(day, day), batch_id="B1")
    assert [row["operation_ref"] for row in rows] == [operation_ref]

    ((detail_sql, detail_params),) = statements
    detail_plan = _query_plan(case.conn, detail_sql, detail_params)
    # 单道工序只核这一道是否在对照范围（仍在 V 里，或它所属的那一批已结案退出），计划基准行按工序反向点查计划行的
    # 部分索引，跳转身份按工序反向点查全量 (operation_ref, version) 索引；不按版本扫整版，也不扫整表。
    assert any("idx_schedule_operation_ref_version (operation_ref=? AND version=?)" in step for step in detail_plan)
    for index in ("idx_schedule_planned_op_ver", "idx_schedule_operation_ref_version"):
        assert any(index + " (operation_ref=? AND version<?)" in step for step in detail_plan), detail_plan
    assert not any(re.search(r"idx_schedule_version_(page|span)|^SCAN TABLE", step) for step in detail_plan), detail_plan


def _closed_out_history(case):
    """B2 在第 2 版排过、按台账整批完工，第 3 版从次日起只排 B1：B2 合法结案退出当前正式计划。返回 B2 那道工序的编号。"""
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',1)")
    closed = case.op("OP2", batch="B2")
    publish_official_plan(case.conn, 2, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
        {"op_id": closed, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T12:00:00"},
    ])
    case.conn.commit()
    case.command("create", case.task(2, closed), case.values(1, actual_start="2026-09-09T10:00:00",
                                                             actual_end="2026-09-09T12:00:00"))
    case.plan(3, [case.op_id], start="2026-09-10T08:00:00", end="2026-09-10T10:00:00")
    return case.conn.execute("SELECT operation_ref FROM Schedule WHERE op_id = ?", (closed,)).fetchone()[0]


def _history_scans(conn, statements):
    """读取里扫历史排程（按版本范围读或整表扫 Schedule）或整表扫台账执行状态的查询步骤。"""
    steps = []
    for sql in statements:
        if sql.lstrip().upper().startswith(("SELECT", "WITH")):
            steps += [step for step in _query_plan(conn, sql, ()) if re.search(
                r"idx_schedule_version_(page|span) \(version<|SCAN TABLE (Schedule|OperationExecutionStates)\b", step)]
    return steps


def test_closed_out_batches_are_computed_once_per_read_and_the_operation_detail_reads_no_history(ledger_case, monkeypatch):
    case = ledger_case
    machine_ref = case.ref("machine", "M1")
    closed_ref = _closed_out_history(case)
    case.command(
        "create",
        case.task(3, case.op_id),
        case.values(
            1,
            actual_start="2026-09-10T08:00:00",
            actual_end="2026-09-10T10:00:00",
            actual_machine_ref=machine_ref,
        ),
    )
    client = _client(case)
    calls, original = [], WorkbenchReportFactsRepository.closed_out_batch_ids

    def counted(repo, version, *, batch_id=None):
        calls.append((version, batch_id))
        return original(repo, version, batch_id=batch_id)

    monkeypatch.setattr(WorkbenchReportFactsRepository, "closed_out_batch_ids", counted)
    whole = client.get(ANALYTICS)
    assert whole.status_code == 200, whole.get_json()
    # 已结案退出第 3 版的 B2 仍在分析范围里。
    assert sorted(row["batch_label"] for row in whole.get_json()["data"]["rows"]) == ["B1", "B2"]
    # 批次筛选、活跃设备筛选与整范围的选项目录：明细、计划资源和报工资源各次读取共用一次算出的
    # 结案批次，哪一次都不扫历史排程；台账执行状态只在算结案批次时读一遍。
    calls.clear()
    b1_ref = case.ref("batch", "B1")
    with _statements(case.conn) as statements:
        filtered = client.get(ANALYTICS, query_string={"batch_ref": b1_ref,
                                                       "resource_type": "machine", "resource_ref": machine_ref})
    assert filtered.status_code == 200, filtered.get_json()
    assert [row["batch_label"] for row in filtered.get_json()["data"]["rows"]] == ["B1"]
    assert calls == [(3, None)]
    assert _history_scans(case.conn, statements) == ["SCAN TABLE OperationExecutionStates AS e"]
    assert sum("FROM ScheduleHistory" in sql for sql in statements) == 1
    assert sum("FROM ScheduleHistory WHERE version =" in sql for sql in statements) == 0
    assert sum("FROM WorkbenchEntityRefs e" in sql for sql in statements) == 1
    # 按单批次导出 CSV 不取整范围选项目录：把 batch_id 下推给 closed_out_batch_ids，只点查该批，不整表扫 OperationExecutionStates。
    calls.clear()
    with _statements(case.conn) as statements:
        exported = client.get(
            ANALYTICS + "/export",
            query_string={
                "batch_ref": b1_ref,
                "resource_type": "machine",
                "resource_ref": machine_ref,
                "snapshot_ref": filtered.get_json()["meta"]["snapshot_ref"],
                "format": "csv",
            },
        )
    assert exported.status_code == 200, exported.get_data(as_text=True)
    assert calls == [(3, "B1")]
    assert _history_scans(case.conn, statements) == []
    # 单道工序详情：只点查这道工序和它所属的那一批，不算整窗结案批次，也不扫历史排程和执行状态表。
    calls.clear()
    with _statements(case.conn) as statements:
        detail = client.get(ANALYTICS + "/operations/" + closed_ref,
                            query_string={"snapshot_ref": whole.get_json()["meta"]["snapshot_ref"]})
    assert detail.status_code == 200, detail.get_json()
    assert detail.get_json()["data"]["detail"]["operation"]["operation_ref"] == closed_ref
    assert calls == [] and _history_scans(case.conn, statements) == []


def test_deleted_or_wrong_kind_resource_filter_is_rejected_without_reading_details(ledger_case):
    """已正常删除的无引用设备、以及传错类型的活跃设备，在入口直接 404 拒绝，不读明细与报工。"""
    case = ledger_case
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Unused lathe')")
    case.conn.commit()
    deleted_ref = case.ref("machine", "M2")
    case.conn.execute("DELETE FROM Machines WHERE machine_id = 'M2'")
    case.conn.commit()
    assert case.conn.execute("SELECT active FROM WorkbenchEntityRefs WHERE ref = ?", (deleted_ref,)).fetchone()[0] == 0

    active_machine = case.ref("machine", "M1")
    client = _client(case)
    for query in (
        {"resource_type": "machine", "resource_ref": deleted_ref},
        {"resource_type": "operator", "resource_ref": active_machine},
    ):
        with _statements(case.conn) as statements:
            rejected = client.get(ANALYTICS, query_string=query)
        assert rejected.status_code == 404 and rejected.get_json()["error"]["code"] == "entity_not_found", query
        assert [sql for sql in statements if _DETAIL_READ.search(sql)] == [], query


def test_old_snapshot_of_a_replaced_plan_reports_stale_before_the_official_check(ledger_case):
    """新的正式计划发布后：拿旧计划的旧票续读先报数据已更新；不带票新读选旧计划才报不是当前正式计划。"""
    case = ledger_case
    old_plan = case.plan_ref(1)
    client = _client(case)
    tokens = {url: client.get(url).get_json()["meta"]["snapshot_ref"]
              for url in (ANALYTICS, CATALOG + "utilization", CATALOG + "overdue")}
    case.plan(2, [case.op_id])
    for url, token in tokens.items():
        stale = client.get(url, query_string={"plan_ref": old_plan, "snapshot_ref": token})
        assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale", (url, stale.get_json())
        fresh = client.get(url, query_string={"plan_ref": old_plan})
        assert fresh.status_code == 409, (url, fresh.get_json())
        assert fresh.get_json()["error"]["code"] == "plan_not_current_official", url


def test_utilization_and_downtime_calculations_run_after_the_read_transaction(ledger_case, monkeypatch):
    case = ledger_case
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id, start_time, end_time, start_us, end_us, reason_code) "
        "VALUES ('M1', '2026-09-09 09:00:00', '2026-09-09 11:00:00', ?, ?, 'maintenance')",
        (datetime_to_us(datetime(2026, 9, 9, 9)), datetime_to_us(datetime(2026, 9, 9, 11))),
    )
    case.conn.commit()
    client = _client(case)
    seen = []
    with _tracked_slot(monkeypatch) as held:
        def tracked(name, original):
            def call(*args, **kwargs):
                seen.append((name, case.conn.in_transaction, bool(held)))
                return original(*args, **kwargs)
            return call

        for owner, name, label in ((utilization_calendars, "_read_calendar_facts", "calendar rows"),
                                   (MachineDowntimeRepository, "list_active_overlaps_with_machine_names", "downtime rows"),
                                   (report_engine, "group_utilization_rows", "grouping"),
                                   (utilization_calendars, "_project_resources", "calendar projection"),
                                   (report_engine, "utilization_from_groups", "utilization"),
                                   (report_engine, "compute_downtime_impact", "downtime impact")):
            monkeypatch.setattr(owner, name, tracked(label, getattr(owner, name)))
        utilization = client.get(CATALOG + "utilization")
        downtime = client.get(CATALOG + "downtime")
    assert utilization.status_code == downtime.status_code == 200, (utilization.get_json(), downtime.get_json())
    # 原始行在读事务里读；区间裁切与按资源分组、日历投影、占用并集和停机重叠都在读事务外、读额度内算。
    assert seen == [("calendar rows", True, True), ("grouping", False, True), ("calendar projection", False, True),
                    ("utilization", False, True), ("downtime rows", True, True), ("downtime impact", False, True)]
    assert [row["capacity_hours"] is not None for row in utilization.get_json()["data"]["rows"]] == [True, True]
    assert [(row["downtime_hours"], row["schedule_overlap_hours"]) for row in downtime.get_json()["data"]["rows"]] == [(2.0, 1.0)]


def test_downtime_report_reads_plan_spans_only_for_machines_with_downtime(ledger_case):
    """统计窗口里没有停机：不发任何计划行查询。有停机：只按停机设备读一次计划区间，不连人员、批次与批次工序。"""
    case = ledger_case
    client = _client(case)
    with _statements(case.conn) as statements:
        empty = client.get(CATALOG + "downtime")
    assert empty.status_code == 200 and empty.get_json()["data"]["rows"] == [], empty.get_json()
    assert [sql for sql in statements if re.search(r"\bSchedule s\b", sql)] == []
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id, start_time, end_time, start_us, end_us, reason_code) "
        "VALUES ('M1', '2026-09-09 09:00:00', '2026-09-09 11:00:00', ?, ?, 'maintenance')",
        (datetime_to_us(datetime(2026, 9, 9, 9)), datetime_to_us(datetime(2026, 9, 9, 11))),
    )
    case.conn.commit()
    with _statements(case.conn) as statements:
        hit = client.get(CATALOG + "downtime")
    assert hit.status_code == 200, hit.get_json()
    assert [(row["downtime_hours"], row["schedule_overlap_hours"]) for row in hit.get_json()["data"]["rows"]] == [(2.0, 1.0)]
    (span_sql,) = [sql for sql in statements if re.search(r"\bSchedule s\b", sql)]
    assert "CROSS JOIN Schedule s" in span_sql and "json_each('[\"M1\"]')" in span_sql
    assert all(table not in span_sql for table in ("Operators", "Batches", "BatchOperations", "Machines"))


def test_report_ledger_projection_and_choices_run_after_the_read_transaction(ledger_case, monkeypatch):
    from core.services.workbench.execution import ledger as ledger_module
    from core.services.workbench.report import facts as report_facts
    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository

    case = ledger_case
    case.command("create", case.task(1, case.op_id), case.values(1))
    client = _client(case)
    seen, outside = [], []

    def trace(sql):
        if not case.conn.in_transaction and sql.lstrip().upper().startswith("SELECT"):
            outside.append(sql)

    with _tracked_slot(monkeypatch) as held:
        def tracked(name, original):
            def call(*args, **kwargs):
                seen.append((name, case.conn.in_transaction, bool(held)))
                return original(*args, **kwargs)
            return call

        for owner, name, label in ((WorkbenchExecutionRepository, "active_reports", "report rows"),
                                   (WorkbenchExecutionRepository, "resources", "resource identities"),
                                   (ledger_module, "project_loaded_operation", "ledger projection"),
                                   (report_facts, "choice_directory", "choices")):
            monkeypatch.setattr(owner, name, tracked(label, getattr(owner, name)))
        case.conn.set_trace_callback(trace)
        try:
            listing = client.get(ANALYTICS)
        finally:
            case.conn.set_trace_callback(None)
    assert listing.status_code == 200, listing.get_json()
    assert listing.get_json()["data"]["summary"]["production_reports"] == 1
    # 原始报工和资源身份在读事务里读；修订链校验与投影、筛选选项组装都在读事务外、读额度内做，不再查库。
    assert seen == [("report rows", True, True), ("resource identities", True, True),
                    ("ledger projection", False, True), ("choices", False, True)]
    assert outside == []


@pytest.mark.parametrize(
    ("issued_token", "expected_token_cell"),
    [
        ("A" * 32, "A" * 32),
        ("-" + "a" * 31, "'-" + "a" * 31),
    ],
    ids=["plain-token", "dash-prefixed-token"],
)
def test_csv_export_streams_after_the_read_slot_with_the_download_headers(
    ledger_case, monkeypatch, issued_token, expected_token_cell
):
    case = ledger_case
    # 保留 v1 未完工序 B1（08:00-10:00），并排入 59 道带真实定额（10 * 0.1 = 1h）的 B60 工序，
    # 共 60 行顺排在 8 个连续工作日的真实班内不重叠时段：CSV 正文跨好几个 8 KB 发送块。
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B60','P1',10)")
    workdays = (
        "2026-09-09", "2026-09-10", "2026-09-11",
        "2026-09-14", "2026-09-15", "2026-09-16", "2026-09-17", "2026-09-18",
    )
    shift_hours = (8, 9, 10, 11, 13, 14, 15, 16)
    slots = [
        (f"{day}T{hour:02d}:00:00", f"{day}T{hour + 1:02d}:00:00")
        for day in workdays
        for hour in shift_hours
    ]
    schedule_rows = [{
        "op_id": case.op_id,
        "machine_id": "M1",
        "operator_id": "O1",
        "start_time": "2026-09-09T08:00:00",
        "end_time": "2026-09-09T10:00:00",
    }]
    for index in range(1, 60):
        op_id = case.conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_hours,unit_hours) "
            "VALUES (?,'B60',?,'T1','Turning','internal',0,0.1)",
            (f"B60-OP{index:02d}", index),
        ).lastrowid
        start_time, end_time = slots[index + 1]
        schedule_rows.append({
            "op_id": op_id,
            "machine_id": "M1",
            "operator_id": "O1",
            "start_time": start_time,
            "end_time": end_time,
        })
    publish_official_plan(case.conn, 2, schedule_rows)
    case.conn.commit()
    monkeypatch.setattr(public_token_registry.secrets, "token_urlsafe", lambda _n: issued_token)
    client = _client(case)
    token = client.get(ANALYTICS).get_json()["meta"]["snapshot_ref"]
    assert token == issued_token
    encoded = []
    with _tracked_slot(monkeypatch) as held:
        original = exports._cell

        def cell(key, value):
            encoded.append((case.conn.in_transaction, bool(held)))
            return original(key, value)

        monkeypatch.setattr(exports, "_cell", cell)
        response = client.get(ANALYTICS + "/export", query_string={"snapshot_ref": token, "format": "csv"})
        assert response.status_code == 200
        # 边编码边发送，响应头里没有总长度。
        assert response.is_streamed and "Content-Length" not in response.headers
        # 测试客户端只先取了第一块；其余数据行在读正文时才编码，而且都已离开读事务和读额度。
        first_block = len(encoded)
        body = response.get_data()
    rows = int(response.headers["X-Workbench-Row-Count"])
    assert rows == 60 and 0 < first_block < len(encoded) and len(encoded) % rows == 0
    assert set(encoded) == {(False, False)}
    assert (response.mimetype, response.mimetype_params["charset"]) == ("text/csv", "utf-8")
    from core.services.workbench.report.columns import REPORT_TOPICS

    disposition, options = parse_options_header(response.headers["Content-Disposition"])
    as_of = response.headers["X-Workbench-As-Of"]
    assert (disposition, options["filename"]) == ("attachment", REPORT_TOPICS["delivery"].title + "-" + export_stamp(as_of) + ".csv")
    assert response.headers["X-Workbench-Snapshot-Ref"] == token
    assert body.startswith(codecs.BOM_UTF8) and body.count(codecs.BOM_UTF8) == 1
    text = body.decode("utf-8-sig")
    assert text.endswith("\r\n") and "\n" not in text.replace("\r\n", "")
    values = list(csv.reader(io.StringIO(text, newline="")))
    assert expected_token_cell == sanitize_export_cell(token)
    # 数据截至写空格分隔的工厂本地时刻；响应头仍给原值。
    assert "T" in as_of
    assert len(values) == rows + 1 and all(row[-5:-3] == [as_of.replace("T", " "), expected_token_cell] for row in values[1:])


def test_csv_reader_close_ends_the_row_generator_at_once():
    """下载断开时响应关闭文件：逐行生成立即结束，没发出的块不再留着。"""
    finished = []

    def chunks():
        try:
            yield codecs.BOM_UTF8 + b"header\r\n"
            yield b"row-1\r\n"
            yield b"row-2\r\n"
        finally:
            finished.append(True)

    stream = io.BufferedReader(exports._ChunkReader(chunks()))
    assert stream.read(3) == codecs.BOM_UTF8
    stream.close()
    assert finished == [True]


def test_scopes_carry_their_admitted_values_outside_the_request_parameters(ledger_case, monkeypatch):
    from core.services.workbench.plan import read_context

    plan_ref = ledger_case.plan_ref(1)
    report = ReportScope(plan_finish_date_from="2026-09-01", plan_finish_date_to="2026-09-02")
    assert report.finish_days == (date(2026, 9, 1), date(2026, 9, 2)) and ReportScope().finish_days is None
    assert "finish_days" not in REPORT_SCOPE_KEYS and "finish_days" not in report.scope()
    resolved_report = report.with_plan_ref(plan_ref)
    assert type(resolved_report) is ReportScope and resolved_report.finish_days == report.finish_days
    catalog = ReportCatalogScope("utilization", window_date_from="2026-09-01", window_date_to="2026-09-02")
    assert catalog.window_days == (date(2026, 9, 1), date(2026, 9, 2)) and "window_days" not in catalog.scope()
    resolved_catalog = catalog.with_resolved(plan_ref=plan_ref)
    assert type(resolved_catalog) is ReportCatalogScope and resolved_catalog.window_days == catalog.window_days
    window = ("2026-09-09T00:00:00", "2026-09-10T00:00:00")
    plan_scope = PlanReadScope(plan_ref, range_start=window[0], range_end=window[1])
    admitted_window = LocalWindow(datetime(2026, 9, 9), datetime(2026, 9, 10), end_inclusive=False)
    assert plan_scope.window == admitted_window
    assert plan_scope.window.bounds_us == (
        datetime_to_us(datetime(2026, 9, 9)), datetime_to_us(datetime(2026, 9, 10))
    )
    assert PlanReadScope(plan_ref).window is None
    assert "window" not in plan_scope.scope()
    gantt = ActualGanttScope(plan_ref, range_start=window[0], range_end=window[1], batch_ids=("B2", "B1"))
    assert gantt.batch_ids == ("B1", "B2") and gantt.scope()["batch_ids"] == ["B1", "B2"]
    finished = ActualGanttScope(plan_ref, plan_finish_date_from="2026-09-01", plan_finish_date_to="2026-09-02")
    assert gantt.finish_bounds_us is None and finished.finish_bounds_us == (
        datetime_to_us(datetime(2026, 9, 1)), datetime_to_us(datetime(2026, 9, 2, 23, 59, 59, 999999)))
    # 正式计划与实际甘特两种范围共用同一个请求时间窗准入。
    assert gantt.window == admitted_window and finished.window is None
    assert "finish_bounds_us" not in finished.scope() and "window" not in gantt.scope()
    assert gantt == ActualGanttScope(plan_ref, range_start=window[0], range_end=window[1], batch_ids=("B1", "B2"))
    # 午夜 00:00:00 半开结束落在前一天，而点事件落在当天；同一读快照只读一次 ScheduleHistory。
    publish_official_plan(ledger_case.conn, 2, [{
        "op_id": ledger_case.op_id, "machine_id": "M1", "operator_id": "O1",
        "start_time": "2026-09-09T22:00:00", "end_time": "2026-09-10T00:00:00",
    }])
    publish_official_plan(ledger_case.conn, 3, [{
        "op_id": ledger_case.op_id, "machine_id": "M1", "operator_id": "O1",
        "start_time": "2026-09-10T00:00:00", "end_time": "2026-09-10T00:00:00",
    }])
    ledger_case.conn.commit()
    half_open_ref, point_ref = ledger_case.plan_ref(2), ledger_case.plan_ref(3)
    derived, window_type = [], read_context.LocalWindow

    def derive(*args, **kwargs):
        derived.append(args)
        return window_type(*args, **kwargs)

    monkeypatch.setattr(read_context, "LocalWindow", derive)
    with WorkbenchPlanQueryService(ledger_case.conn).read_snapshot() as context:
        with _statements(ledger_case.conn) as statements:
            assert context.selected_window_days(half_open_ref) == (date(2026, 9, 9), date(2026, 9, 9))
            assert context.selected_window_days(point_ref) == (date(2026, 9, 10), date(2026, 9, 10))
            # 计划跨度的两种终点都来自真实计划：止于点事件的跨度含终点，其余是半开窗。
            assert context.selected_window(half_open_ref) == LocalWindow(
                datetime(2026, 9, 9, 22), datetime(2026, 9, 10), end_inclusive=False)
            assert context.selected_window(point_ref) == LocalWindow(
                datetime(2026, 9, 10), datetime(2026, 9, 10), end_inclusive=True)
            assert len(statements) == 3, statements
            assert sum("FROM ScheduleHistory WHERE plan_ref =" in sql for sql in statements) == 2, statements
            assert sum("FROM ScheduleHistory WHERE version =" in sql for sql in statements) == 0, statements
            assert not any("FROM Schedule " in sql for sql in statements), statements
            # 每份计划的跨度只从公开跨度推导一次，四次取用共用它。
            assert derived == [(datetime(2026, 9, 9, 22), datetime(2026, 9, 10)), (datetime(2026, 9, 10), datetime(2026, 9, 10))]
    # 准入时派生的字段不是请求参数。
    rejected = _client(ledger_case).get(ANALYTICS, query_string={"finish_days": "2026-09-01"})
    assert rejected.status_code == 400 and rejected.get_json()["error"]["code"] == "invalid_input"


def test_utilization_default_window_stale_token_prechecks_before_get_date_span(ledger_case, monkeypatch):
    """默认窗利用率旧票在调用 get_date_span 前零查预检拒绝；有效票续读只算一次摘要且正常放行。"""
    from data.repositories.schedule_planned_basis_repo import SchedulePlannedBasisRepository

    case = ledger_case
    client = _client(case)
    initial = client.get(CATALOG + "utilization")
    assert initial.status_code == 200, initial.get_json()
    token = initial.get_json()["meta"]["snapshot_ref"]

    span_calls, original_span = [], SchedulePlannedBasisRepository.get_date_span

    def tracked_span(repo, version):
        span_calls.append(version)
        return original_span(repo, version)

    monkeypatch.setattr(SchedulePlannedBasisRepository, "get_date_span", tracked_span)

    # 1. 同一版本下改了 query 参数的旧票：零查预检直接 409，绝不调用 get_date_span。
    with _statements(case.conn) as statements:
        changed_query = client.get(CATALOG + "utilization", query_string={"query": "M1", "snapshot_ref": token})
    assert changed_query.status_code == 409 and changed_query.get_json()["error"]["code"] == "snapshot_stale"
    assert span_calls == []
    assert [sql for sql in statements if _DETAIL_READ.search(sql)] == []

    # 2. 有效旧票续读正常通过并查一次 get_date_span。
    rebound = client.get(CATALOG + "utilization", query_string={"snapshot_ref": token})
    assert rebound.status_code == 200 and span_calls == [1]

    # 3. 带手填窗的旧票切回默认窗时，预检通过后完整范围续绑仍拒绝 409。
    typed_resp = client.get(
        CATALOG + "utilization",
        query_string={"window_date_from": "2026-09-01", "window_date_to": "2026-09-02"},
    )
    assert typed_resp.status_code == 200
    typed_token = typed_resp.get_json()["meta"]["snapshot_ref"]
    mismatch = client.get(CATALOG + "utilization", query_string={"snapshot_ref": typed_token})
    assert mismatch.status_code == 409 and mismatch.get_json()["error"]["code"] == "snapshot_stale"

    # 4. 发布新版正式计划导致旧票事实指纹失效：零查预检直接 409，绝不调用 get_date_span。
    case.plan(2, [case.op_id])
    span_calls.clear()
    with _statements(case.conn) as statements:
        stale_after_plan = client.get(CATALOG + "utilization", query_string={"snapshot_ref": token})
    assert stale_after_plan.status_code == 409 and stale_after_plan.get_json()["error"]["code"] == "snapshot_stale"
    assert span_calls == []
    assert [sql for sql in statements if _DETAIL_READ.search(sql)] == []


def test_invalid_sort_fails_at_admission_with_zero_sql_and_deferred_first_read_issues_no_token_on_failure(
    ledger_case, monkeypatch
):
    from core.services.workbench.report import facts as report_facts
    from web.routes.workbench import reports as reports_route

    case = ledger_case
    old_plan = case.plan_ref(1)
    case.plan(2, [case.op_id])
    client = _client(case)

    issued = []
    real_issue = public_token_registry.PublicTokenIssuer.issue_bound_with_expiry

    def tracked_issue(self, *args, **kwargs):
        result = real_issue(self, *args, **kwargs)
        issued.append(result[0])
        return result

    monkeypatch.setattr(public_token_registry.PublicTokenIssuer, "issue_bound_with_expiry", tracked_issue)

    # MIN-3: 非法排序列在 ReportPage 构造阶段直接拒绝（400 invalid_input），0 SQL、0 读槽占用、0 签票。
    for url, extra in (
        (ANALYTICS, {"sort": "not_a_sort"}),
        (ANALYTICS + "/export", {"sort": "not_a_sort", "snapshot_ref": "a" * 32}),
        (CATALOG + "official-review", {"sort": "not_a_sort"}),
        (CATALOG + "overdue", {"sort": "not_a_sort"}),
        (CATALOG + "utilization", {"sort": "not_a_sort"}),
        (CATALOG + "downtime", {"sort": "not_a_sort"}),
    ):
        with _tracked_slot(monkeypatch) as held, _statements(case.conn) as statements:
            bad = client.get(url, query_string=extra)
            assert held == []
        assert bad.status_code == 400 and bad.get_json()["error"]["code"] == "invalid_input", url
        assert bad.get_json()["error"]["message"] == "这个报表不支持按这一列排序。"
        assert statements == [] and issued == []

    # MIN-2: 无票首读在窗口校验、正式计划校验、分页越界或响应体积超限失败时，一律不签发读票。
    for url, query in (
        (ANALYTICS, {"plan_finish_date_from": LONG_FROM, "plan_finish_date_to": LONG_TO}),
        (CATALOG + "utilization", {"window_date_from": LONG_FROM, "window_date_to": LONG_TO}),
        (ANALYTICS, {"plan_ref": old_plan}),
        (CATALOG + "official-review", {"plan_ref": old_plan}),
        (CATALOG + "overdue", {"plan_ref": old_plan}),
        (ANALYTICS, {"page": "99"}),
        (CATALOG + "official-review", {"page": "99"}),
        (CATALOG + "utilization", {"page": "99"}),
    ):
        resp = client.get(url, query_string=query)
        assert resp.status_code in (400, 409, 422), (url, query, resp.get_json())
        assert issued == [], (url, query)

    with monkeypatch.context() as patch:
        patch.setattr(report_facts, "MAX_WINDOW_OPERATIONS", 0)
        assert client.get(ANALYTICS).status_code == 413
        assert client.get(CATALOG + "official-review").status_code == 413
        assert issued == []

    with monkeypatch.context() as patch:
        patch.setattr(reports_route, "MAX_WINDOW_RESPONSE_BYTES", 64)
        oversized = client.get(ANALYTICS)
        assert oversized.status_code == 413 and oversized.get_json()["error"]["code"] == "query_too_large"
        assert issued == []

    # 正常无票首读仅签发 1 张票，capabilities 仅保留动态 state；带票续读零新签，空串坏票 409。
    ok_analytics = client.get(ANALYTICS)
    assert ok_analytics.status_code == 200 and len(issued) == 1
    assert set(ok_analytics.get_json()["data"]["capabilities"]) == {"state"}
    token = ok_analytics.get_json()["meta"]["snapshot_ref"]
    assert client.get(ANALYTICS, query_string={"snapshot_ref": token}).status_code == 200
    assert len(issued) == 1
    assert client.get(ANALYTICS, query_string={"snapshot_ref": ""}).status_code == 409

    ok_official = client.get(CATALOG + "official-review")
    assert ok_official.status_code == 200 and len(issued) == 2
    assert set(ok_official.get_json()["data"]["capabilities"]) == {"state"}


def test_records_export_prechecks_active_report_cap_preserving_event_budget_empty_export_and_official_review(
    ledger_case, monkeypatch
):
    from core.models.workbench_report import ReportPage
    from core.services.report.report_engine import ReportEngine
    from core.services.workbench.report import facts as report_facts

    case = ledger_case
    client = _client(case)

    # 1. 空记录导出保持 422 empty_export（active_cnt == 0 不误触 413）。
    empty_snap = client.get(ANALYTICS, query_string={"topic": "records"}).get_json()["meta"]["snapshot_ref"]
    empty_export = client.get(
        ANALYTICS + "/export",
        query_string={"topic": "records", "format": "csv", "snapshot_ref": empty_snap},
    )
    assert empty_export.status_code == 422 and empty_export.get_json()["error"]["code"] == "empty_export"

    # 登记 2 条有效报工。
    case.command(
        "create",
        case.task(1, case.op_id),
        case.values(1, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=0.5),
    )
    case.command(
        "create",
        case.task(1, case.op_id),
        case.values(1, actual_start="2026-09-09T09:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=0.5),
    )
    records_snap = client.get(ANALYTICS, query_string={"topic": "records"}).get_json()["meta"]["snapshot_ref"]
    filtered_snap = client.get(ANALYTICS, query_string={"topic": "records", "query": "B1"}).get_json()["meta"]["snapshot_ref"]
    official_snap = client.get(CATALOG + "official-review").get_json()["meta"]["snapshot_ref"]
    util_snap = client.get(CATALOG + "utilization").get_json()["meta"]["snapshot_ref"]

    # B3-m28 + R2-m07：正常无后置筛选 records 导出复用已选计划行主键 schedule_id、透传唯一一次 ensure_export_size 决定，并向 workspace_window 显式传 event_limit=None。
    from core.services.workbench.execution.ledger import ExecutionLedgerService
    from core.services.workbench.report import exports as report_exports
    from core.services.workbench.report import queries as report_queries

    export_size_calls = []
    window_limits = []
    real_ensure = report_exports.ensure_export_size
    real_window = ExecutionLedgerService.workspace_window

    def tracked_ensure(count):
        export_size_calls.append(count)
        return real_ensure(count)

    def tracked_window(self, scope, plan_ref, operation_refs, *, include_history, event_limit):
        window_limits.append(event_limit)
        return real_window(
            self, scope, plan_ref, operation_refs, include_history=include_history, event_limit=event_limit
        )

    with monkeypatch.context() as patch:
        patch.setattr(report_facts, "ensure_export_size", tracked_ensure)
        patch.setattr(report_queries, "ensure_export_size", tracked_ensure)
        patch.setattr(ExecutionLedgerService, "workspace_window", tracked_window)
        with _statements(case.conn) as ok_statements:
            ok_records = client.get(
                ANALYTICS + "/export",
                query_string={"topic": "records", "format": "csv", "snapshot_ref": records_snap},
            )
    assert ok_records.status_code == 200
    assert export_size_calls == [2]
    assert window_limits == [None]
    (selected_plan_sql,) = [sql for sql in ok_statements if "WITH selected_plan(" in sql]
    assert "JOIN Schedule s ON s.id = c.schedule_id" in selected_plan_sql
    assert "basis_kind = 'planned'" not in selected_plan_sql

    # 2. 无后置筛选 records 导出：event_cnt <= MAX_WINDOW_REPORTS 且 active_cnt > EXPORT_STREAM_MAX_ROWS 时，
    #    仅执行单条按工序索引聚合计数 SQL，零修订查询、零明细排序，直接返 413 export_too_large。
    b1_ref = case.ref("batch", "B1")
    b1_records_snap = client.get(ANALYTICS, query_string={"topic": "records", "batch_ref": b1_ref}).get_json()["meta"]["snapshot_ref"]
    with monkeypatch.context() as patch:
        patch.setattr(ReportEngine, "EXPORT_DIRECT_MAX_ROWS", 0)
        patch.setattr(ReportEngine, "EXPORT_STREAM_MAX_ROWS", 1)
        with _statements(case.conn) as statements:
            too_many = client.get(
                ANALYTICS + "/export",
                query_string={"topic": "records", "format": "csv", "snapshot_ref": records_snap},
            )
        assert too_many.status_code == 413 and too_many.get_json()["error"]["code"] == "export_too_large"
        (count_sql,) = [sql for sql in statements if "WorkbenchProductionReports" in sql]
        assert "SUM(p.revision_count + p.voided)" in count_sql
        assert any("idx_wb_execution_reports_operation" in step for step in _query_plan(case.conn, count_sql, ()))
        assert not any("WorkbenchProductionReportRevisions" in sql for sql in statements), statements
        assert not any("JOIN Schedule t ON" in sql for sql in statements), statements
        assert _history_scans(case.conn, statements) == ["SCAN TABLE OperationExecutionStates AS e"]

        with _statements(case.conn) as batch_statements:
            batch_too_many = client.get(
                ANALYTICS + "/export",
                query_string={"topic": "records", "batch_ref": b1_ref, "format": "csv", "snapshot_ref": b1_records_snap},
            )
        assert batch_too_many.status_code == 413 and batch_too_many.get_json()["error"]["code"] == "export_too_large"
        assert _history_scans(case.conn, batch_statements) == []

        # 3. 带后置筛选 records 导出及目录报表 CSV 导出：统一在 ReportPage.order 全量排序前拦下 413 export_too_large，且绝不进入查询专用的 ReportPage.apply。
        patch.setattr(ReportPage, "order", lambda *_a, **_k: pytest.fail("must reject before sorting"))
        patch.setattr(ReportPage, "apply", lambda *_a, **_k: pytest.fail("exports must not slice visible page rows"))
        filtered_too_many = client.get(
            ANALYTICS + "/export",
            query_string={"topic": "records", "query": "B1", "format": "csv", "snapshot_ref": filtered_snap},
        )
        assert filtered_too_many.status_code == 413 and filtered_too_many.get_json()["error"]["code"] == "export_too_large"
        util_csv_too_many = client.get(
            CATALOG + "utilization/export",
            query_string={"format": "csv", "snapshot_ref": util_snap},
        )
        assert util_csv_too_many.status_code == 413 and util_csv_too_many.get_json()["error"]["code"] == "export_too_large"

    # 4. official-review 导出按工序数（1 道 <= 1）而非报工数（2 条 > 1）判限，不受 records 20,000 上限影响。
    with monkeypatch.context() as patch:
        patch.setattr(ReportEngine, "EXPORT_DIRECT_MAX_ROWS", 0)
        patch.setattr(ReportEngine, "EXPORT_STREAM_MAX_ROWS", 1)
        official_ok = client.get(CATALOG + "official-review")
        official_xlsx = client.get(CATALOG + "official-review/export", query_string={"snapshot_ref": official_snap})
        assert official_ok.status_code == 200 and official_xlsx.status_code == 200

    # 5. B3-M02 真实生产阈值回归：同一导出范围内 21,000 条有效报工 + 15,000 条已撤销报工
    #    （有效行 21,000 <= 50,000 但 > 20,000；总事件 21,000 + 15,000*2 = 51,000 > 50,000）时，
    #    records 导出优先返回 413 query_too_large 而非 export_too_large。
    op_ref, task_ref = case.conn.execute(
        "SELECT operation_ref, task_ref FROM Schedule WHERE version = 1"
    ).fetchone()
    plan_ref = case.plan_ref(1)
    bulk_rows = [
        (f"{idx:048x}", f"BULK-A-{idx}", op_ref, task_ref, plan_ref, 0)
        for idx in range(1, 20999)
    ] + [
        (f"{idx + 30000:048x}", f"BULK-V-{idx}", op_ref, task_ref, plan_ref, 1)
        for idx in range(1, 15001)
    ]
    with case.conn:
        case.conn.executemany(
            "INSERT INTO WorkbenchProductionReports("
            "report_ref, report_no, report_no_generated, operation_ref, "
            "recorded_against_task_ref, recorded_against_plan_ref, source, "
            "recorded_at, revision_count, voided, completed_quantity"
            ") VALUES (?, ?, 0, ?, ?, ?, 'manual', '2026-09-09T10:00:00', 1, ?, 1)",
            bulk_rows,
        )
    bulk_snap = client.get(ANALYTICS, query_string={"topic": "records"}).get_json()["meta"]["snapshot_ref"]
    over_budget = client.get(
        ANALYTICS + "/export",
        query_string={"topic": "records", "format": "csv", "snapshot_ref": bulk_snap},
    )
    assert over_budget.status_code == 413 and over_budget.get_json()["error"]["code"] == "query_too_large"
    assert report_facts.MAX_WINDOW_REPORTS == 50000 and ReportEngine.EXPORT_STREAM_MAX_ROWS == 20000
