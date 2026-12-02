"""Report catalog windows, single-operation details, projection outside the read transaction and CSV streaming."""

import codecs
import csv
import io
import sqlite3
from contextlib import contextmanager
from datetime import datetime

import openpyxl
import pytest
from flask import Blueprint, Flask, g

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_report import ReportScope
from core.services.report import report_engine
from core.services.report.report_engine import ReportEngine
from core.services.workbench.calibration.service import WorkbenchCalibrationService
from core.services.workbench.execution.actual_gantt_scope import ActualGanttScope
from core.services.workbench.master import overview as master_overview
from core.services.workbench.master.overview_facts import MasterOverviewFactScope
from core.services.workbench.report import facts as report_facts
from core.services.workbench.report import review_summary
from core.services.workbench.report.columns import SUMMARY_FIELDS
from core.services.workbench.report.exports import ensure_export_size, export_table
from core.shared.local_datetime import datetime_to_us
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.template_lineage_support import ledger_fixture as _ledger_fixture  # noqa: F401
from tests.workbench.template_lineage_support import lineage_case as _lineage_case  # noqa: F401
from web.routes.workbench import reports, reports_catalog
from web.routes.workbench.calibration import register_calibration_routes
from web.routes.workbench.master_overview import register_master_overview_routes
from web.routes.workbench.read_budget import PLAN_READ_SLOTS
from web.routes.workbench.reports import register_report_routes
from web.runtime_host import install_wall_clock

CATALOG = "/api/workbench/v1/reports/"
ANALYTICS = "/api/workbench/v1/analytics"
# 专题 XLSX「范围与计算方式」页按中文项目名（单位）写摘要：逐次报工数、有反馈工序与三种工时。
SUMMARY_HOUR_ITEMS = ("逐次报工数（条）", "有报工记录的工序（道）", "有效加工工时（小时）",
                      "已知加工工时小计（小时）", "工时未知记录（条）")


def _client(case, *registrations):
    app = Flask("report-window-read-scope")
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY="report-window-read-scope-test")
    bp = Blueprint("report_window_read_scope", __name__)
    for register in registrations:
        register(bp)
    app.register_blueprint(bp)

    @app.before_request
    def database():
        g.db = case.conn

    return app.test_client()


def _plan_over_65_days(case):
    """Version 2: one task on 2026-09-01 and one on 2026-11-04, so the whole plan spans 65 days."""
    second = case.op("OP2", seq=2)
    publish_official_plan(case.conn, 2, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-01T08:00:00", "end_time": "2026-09-01T09:00:00"},
        {"op_id": second, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-11-04T08:00:00", "end_time": "2026-11-04T09:00:00"},
    ])
    case.conn.commit()
    return second


def test_catalog_default_plan_window_may_exceed_62_days_but_typed_windows_may_not(ledger_case, monkeypatch):
    case = ledger_case
    _plan_over_65_days(case)
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id, start_time, end_time, start_us, end_us, reason_code) "
        "VALUES ('M1', '2026-10-01 08:00:00', '2026-10-01 10:00:00', ?, ?, 'maintenance')",
        (datetime_to_us(datetime(2026, 10, 1, 8)), datetime_to_us(datetime(2026, 10, 1, 10))),
    )
    case.conn.commit()
    client = _client(case, register_report_routes)

    for kind in ("utilization", "downtime"):
        whole = client.get(CATALOG + kind)
        assert whole.status_code == 200, whole.get_json()
        scope = whole.get_json()["data"]["scope"]
        assert (scope["window_date_from"], scope["window_date_to"]) == ("2026-09-01", "2026-11-04")
    downtime = client.get(CATALOG + "downtime").get_json()["data"]["rows"]
    assert [(row["resource_label"], row["downtime_hours"], row["downtime_count"]) for row in downtime] == [("Lathe", 2.0, 1)]

    typed = client.get(CATALOG + "utilization", query_string={"window_date_from": "2026-09-01", "window_date_to": "2026-11-04"})
    assert typed.status_code == 422 and typed.get_json()["error"]["message"] == "日期范围不能超过 62 天"
    single = client.get(CATALOG + "downtime", query_string={"window_date_from": "2026-09-01"})
    assert single.status_code == 400 and single.get_json()["error"]["code"] == "invalid_input"
    assert single.get_json()["error"]["message"].startswith("统计范围的起日和止日必须同时填写")
    reversed_window = client.get(CATALOG + "downtime", query_string={"window_date_from": "2026-09-02", "window_date_to": "2026-09-01"})
    assert reversed_window.status_code == 400
    assert reversed_window.get_json()["error"]["message"].startswith("统计范围的日期无效或起日晚于止日")
    overdue = client.get(CATALOG + "overdue", query_string={"window_date_to": "2026-09-01"})
    assert overdue.status_code == 400 and overdue.get_json()["error"]["message"].startswith("超期清单按正式计划的全部批次统计")

    # 停机记录和计划工序都多读一行判断超限，整份计划的长范围也不会无界读取。
    monkeypatch.setattr(report_engine, "MAX_WINDOW_DOWNTIMES", 0)
    too_many = client.get(CATALOG + "downtime")
    assert too_many.status_code == 413 and too_many.get_json()["error"]["message"].startswith("这个统计范围里的停机记录太多")
    monkeypatch.setattr(report_engine, "MAX_WINDOW_DOWNTIMES", 1)
    monkeypatch.setattr(report_engine, "MAX_WINDOW_OPERATIONS", 1)
    for kind in ("utilization", "downtime"):
        too_many = client.get(CATALOG + kind)
        assert too_many.status_code == 413 and too_many.get_json()["error"]["message"].startswith("这个统计范围里的正式计划工序太多")


def test_finish_date_pairs_share_one_rule_and_keep_each_entrys_message(ledger_case):
    message = "计划完工日期必须同时提供，开始日不得晚于结束日。"
    plan_ref = ledger_case.plan_ref(1)
    for dates in ({}, {"plan_finish_date_from": "2026-09-01", "plan_finish_date_to": "2026-09-01"},
                  {"plan_finish_date_from": "2026-10-01", "plan_finish_date_to": "2026-10-02"}):
        assert ActualGanttScope(plan_ref, **dates).plan_finish_date_to == dates.get("plan_finish_date_to")
    for dates in ({"plan_finish_date_from": "2026-09-01"}, {"plan_finish_date_to": "2026-09-01"},
                  {"plan_finish_date_from": "2026-09-02", "plan_finish_date_to": "2026-09-01"},
                  {"plan_finish_date_from": "2026-02-30", "plan_finish_date_to": "2026-03-01"},
                  {"plan_finish_date_from": "2026-9-1", "plan_finish_date_to": "2026-09-01"}):
        with pytest.raises(WorkbenchCommandRejected) as rejected:
            ActualGanttScope(plan_ref, **dates)
        assert (rejected.value.code, rejected.value.status, str(rejected.value)) == ("invalid_input", 400, message)
    # 现场分析的计划完工日同一规则：无命中任务的合法闭区间正常返回 0 道工序。
    client = _client(ledger_case, register_report_routes)
    empty = client.get(ANALYTICS, query_string={"plan_finish_date_from": "2026-10-01", "plan_finish_date_to": "2026-10-02"})
    assert empty.status_code == 200 and empty.get_json()["data"]["summary"]["operations"] == 0


def test_operation_detail_reads_only_its_operation_and_resource_filters_skip_whole_plan_choices(ledger_case, monkeypatch):
    case = ledger_case
    second = _plan_over_65_days(case)
    client = _client(case, register_report_routes)
    listing = client.get(ANALYTICS)
    assert listing.status_code == 200, listing.get_json()
    token = listing.get_json()["meta"]["snapshot_ref"]
    target = next(row["operation_ref"] for row in listing.get_json()["data"]["rows"] if row["planned_end"].startswith("2026-11-04"))
    with monkeypatch.context() as patch:
        patch.setattr(report_facts, "MAX_WINDOW_OPERATIONS", 1)
        whole = client.get(ANALYTICS)
        detail = client.get(ANALYTICS + "/operations/" + target, query_string={"snapshot_ref": token})
    assert whole.status_code == 413 and whole.get_json()["error"]["code"] == "query_too_large"
    assert detail.status_code == 200, detail.get_json()
    assert detail.get_json()["data"]["detail"]["operation"]["operation_ref"] == target

    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Active lathe'), ('M3','Never used lathe')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    case.conn.commit()
    active_machine, unused = case.ref("machine", "M2"), case.ref("machine", "M3")
    case.command("create", case.task(2, second), case.values(1, actual_machine_ref=active_machine))
    case.conn.execute("DELETE FROM Machines WHERE machine_id = 'M3'")
    case.conn.commit()
    with monkeypatch.context() as patch:
        patch.setattr(report_facts.WorkbenchReportFactsRepository, "actual_resource_refs",
                      lambda *_: pytest.fail("whole-plan choices are not needed without date or batch filters"))
        used = client.get(ANALYTICS, query_string={"resource_type": "machine", "resource_ref": active_machine})
    assert used.status_code == 200, used.get_json()
    assert [row["operation_ref"] for row in used.get_json()["data"]["rows"]] == [target]
    with monkeypatch.context() as patch:
        patch.setattr(report_facts.WorkbenchReportFactsRepository, "actual_resource_refs",
                      lambda *_: pytest.fail("deleted resource filter must fail before reading whole-plan choices"))
        patch.setattr(report_facts.WorkbenchReportFactsRepository, "closed_out_batch_ids",
                      lambda *_: pytest.fail("deleted resource filter must fail before scanning closed-out batches"))
        missing = client.get(ANALYTICS, query_string={"resource_type": "machine", "resource_ref": unused})
    assert missing.status_code == 404 and missing.get_json()["error"]["code"] == "entity_not_found"


def test_report_projections_run_after_the_read_transaction_inside_the_read_slot(ledger_case, monkeypatch):
    case = ledger_case
    client = _client(case, register_report_routes)
    held, seen = [], []

    @contextmanager
    def tracked_slot(*_):
        held.append(True)
        try:
            yield
        finally:
            held.pop()

    def tracked(name, original):
        def projection(*args, **kwargs):
            seen.append((name, case.conn.in_transaction, bool(held)))
            return original(*args, **kwargs)
        return projection

    monkeypatch.setattr(PLAN_READ_SLOTS, "slot", tracked_slot)
    monkeypatch.setattr(reports, "report_workspace", tracked("analytics", reports.report_workspace))
    monkeypatch.setattr(reports, "report_detail", tracked("detail", reports.report_detail))
    monkeypatch.setattr(reports_catalog, "report_workspace", tracked("official", reports_catalog.report_workspace))
    monkeypatch.setattr(reports_catalog, "catalog_workspace", tracked("catalog", reports_catalog.catalog_workspace))
    listing = client.get(ANALYTICS).get_json()
    token, operation_ref = listing["meta"]["snapshot_ref"], listing["data"]["rows"][0]["operation_ref"]
    responses = [client.get(ANALYTICS + "/operations/" + operation_ref, query_string={"snapshot_ref": token}),
                 client.get(CATALOG + "utilization"), client.get(CATALOG + "official-review")]
    assert all(response.status_code == 200 for response in responses), [response.get_json() for response in responses]
    assert seen == [(name, False, True) for name in ("analytics", "detail", "catalog", "official")]


def test_review_full_labels_are_built_only_for_exported_operations(ledger_case, monkeypatch):
    from core.services.workbench.report import review_projection

    case = ledger_case
    client = _client(case, register_report_routes)
    calls, original = [], review_projection.planned_review_labels
    monkeypatch.setattr(review_projection, "planned_review_labels",
                        lambda row: (calls.append(row["operation_ref"]), original(row))[1])
    listing = client.get(ANALYTICS).get_json()
    token, operation_ref = listing["meta"]["snapshot_ref"], listing["data"]["rows"][0]["operation_ref"]
    detail = client.get(ANALYTICS + "/operations/" + operation_ref, query_string={"snapshot_ref": token})
    official = client.get(CATALOG + "official-review")
    assert detail.status_code == official.status_code == 200
    # 列表、详情和复盘页只用工序名，不为每行算一份整行导出标签。
    assert calls == []
    exported = client.get(CATALOG + "official-review/export",
                          query_string={"snapshot_ref": official.get_json()["meta"]["snapshot_ref"]})
    assert exported.status_code == 200, exported.get_json()
    assert calls == [operation_ref]


def test_report_topics_assemble_only_the_rows_their_columns_and_summary_use(ledger_case, monkeypatch):
    from core.services.workbench.report import queries, review_projection

    case = ledger_case
    client = _client(case, register_report_routes)
    displayed, built = [], []
    original_display, original_records = queries.display_operation, review_projection.project_records
    monkeypatch.setattr(queries, "display_operation", lambda operation, reports, directory: (
        displayed.append(operation["operation_ref"]), original_display(operation, reports, directory))[1])
    monkeypatch.setattr(review_projection, "project_records", lambda projection, operation, directory: (
        built.append(operation["operation_ref"]), original_records(projection, operation, directory))[1])

    def export(topic, format_name):
        listing = client.get(ANALYTICS, query_string={"topic": topic})
        assert listing.status_code == 200 and listing.get_json()["data"]["rows"], topic
        displayed.clear()
        built.clear()
        exported = client.get(ANALYTICS + "/export", query_string={
            "topic": topic, "format": format_name, "snapshot_ref": listing.get_json()["meta"]["snapshot_ref"]})
        assert exported.status_code == 200, (topic, exported.get_json())
        return exported, (list(displayed), list(built))

    def quality_gap_cells():
        """数据完整性专题这道工序的“数据缺口”：接口展示格、CSV 与 XLSX 三处。"""
        (listed,) = client.get(ANALYTICS, query_string={"topic": "quality"}).get_json()["data"]["rows"]
        (from_csv,) = csv.DictReader(io.StringIO(export("quality", "csv")[0].data.decode("utf-8-sig")))
        workbook = openpyxl.load_workbook(io.BytesIO(export("quality", "xlsx")[0].data), read_only=True)
        try:
            header, values = list(workbook["范围全部结果"].iter_rows(values_only=True))
        finally:
            workbook.close()
        return listed["data_gaps_text"], from_csv["数据缺口"], dict(zip(header, values))["数据缺口"]

    # 第一次报工前：没有报工、也没有具体原因，“数据缺口”留空（接口空串、CSV 空串、XLSX 空格子），不写“无”也不写“未知”。
    assert quality_gap_cells() == ("", "", None)
    case.command("create", case.task(1, case.op_id), case.values(3))
    (row,) = client.get(ANALYTICS).get_json()["data"]["rows"]
    operation_ref = row["operation_ref"]
    assert row["actual_machine_label"] == "Lathe" and row["production_report_count"] == 1
    # 数据完整性导出只用计数与缺口：不构造逐次报工展示行，也不装配工序行的工时合计与实际资源。
    quality_csv, assembled = export("quality", "csv")
    assert assembled == ([], [])
    (quality,) = csv.DictReader(io.StringIO(quality_csv.data.decode("utf-8-sig")))
    # 这道工序核过没有数据缺口：原因列表为空，展示格与两种文件的“数据缺口”都写“无”。
    assert (row["data_gaps"], row["data_gaps_text"]) == ([], "无")
    assert (quality["工序编号"], quality["逐次报工数"], quality["数据缺口"]) == (operation_ref, "1", "无")
    quality_xlsx, assembled = export("quality", "xlsx")
    assert assembled == ([], [])
    # XLSX 摘要仍按这批有效报工数条数、合计工时（已知小计与未知工时）。
    workbook = openpyxl.load_workbook(io.BytesIO(quality_xlsx.data), read_only=True)
    try:
        summary = {row[0]: row[1] for row in workbook["范围与计算方式"].iter_rows(values_only=True)}
        header, values = list(workbook["范围全部结果"].iter_rows(values_only=True))
    finally:
        workbook.close()
    assert dict(zip(header, values))["数据缺口"] == "无"
    assert [summary[name] for name in SUMMARY_HOUR_ITEMS] == [1, 1, 1.5, 1.5, 0]
    # 工序完成情况导出要三种工时，按有效报工合计，同样不构造逐次报工展示行；报工、设备、人员专题才构造。
    delivery_csv, assembled = export("delivery", "csv")
    assert assembled == ([operation_ref], [])
    (delivery,) = csv.DictReader(io.StringIO(delivery_csv.data.decode("utf-8-sig")))
    assert [delivery[key] for key in ("有效加工工时（小时）", "已知加工工时小计（小时）", "工时未知记录")] == ["1.5", "1.5", "0"]
    for topic in ("records", "machines", "people"):
        assert export(topic, "csv")[1] == ([], [operation_ref]), topic
        # 这三类专题的 XLSX 摘要直接用已构造的全量展示行：每笔有效报工恰一行、工时原样。
        topic_xlsx, assembled = export(topic, "xlsx")
        assert assembled == ([], [operation_ref]), topic
        workbook = openpyxl.load_workbook(io.BytesIO(topic_xlsx.data), read_only=True)
        try:
            summary = {row[0]: row[1] for row in workbook["范围与计算方式"].iter_rows(values_only=True)}
        finally:
            workbook.close()
        assert [summary[name] for name in SUMMARY_HOUR_ITEMS] == [1, 1, 1.5, 1.5, 0], topic
    # 正式执行复盘不带摘要，整行标签照样要实际设备人员名。
    official = client.get(CATALOG + "official-review")
    reviewed = client.get(CATALOG + "official-review/export", query_string={"snapshot_ref": official.get_json()["meta"]["snapshot_ref"]})
    assert reviewed.status_code == 200, reviewed.get_json()
    workbook = openpyxl.load_workbook(io.BytesIO(reviewed.data), read_only=True)
    try:
        header, values = list(workbook["计划和现场实际"].iter_rows(max_row=2, values_only=True))
    finally:
        workbook.close()
    assert dict(zip(header, values))["实际资源"] == "Lathe / Operator"
    # 再报一笔没填有效工时的：有具体原因，三处都写这条原因。
    case.command("create", case.task(1, case.op_id), case.values(1, effective_processing_hours=None))
    message = "这条逐次报工还有必填项没填，系统按记录不完整处理，请补齐。"
    assert quality_gap_cells() == (message, message, message)


def test_topic_xlsx_summary_names_every_item_in_chinese_and_writes_rates_as_percent(ledger_case):
    """两道到期工序都已报完，一道按时、一道晚 60 分钟：接口照旧给原键原值，XLSX 摘要逐项写中文名（单位），
    两个完成率写成百分数。"""
    case = ledger_case
    second = case.op("OP2", seq=2)
    publish_official_plan(case.conn, 2, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
        {"op_id": second, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T12:00:00"},
    ])
    case.conn.commit()
    case.command("create", case.task(2, case.op_id), case.values(10))
    case.command("create", case.task(2, second), case.values(
        10, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T13:00:00"))
    client = _client(case, register_report_routes)
    listing = client.get(ANALYTICS)
    assert listing.status_code == 200, listing.get_json()
    api = listing.get_json()["data"]["summary"]
    assert (api["due"], api["completion_rate"], api["on_time_rate"]) == (2, 1.0, 0.5)
    exported = client.get(ANALYTICS + "/export", query_string={
        "format": "xlsx", "snapshot_ref": listing.get_json()["meta"]["snapshot_ref"]})
    assert exported.status_code == 200, exported.get_json()
    workbook = openpyxl.load_workbook(io.BytesIO(exported.data), read_only=True)
    try:
        items = {row[0]: row[1] for row in workbook["范围与计算方式"].iter_rows(values_only=True)}
    finally:
        workbook.close()
    # 规格逐项覆盖接口摘要的全部键、不多不重；页面上只有中文项目名，不外露摘要键。
    assert sorted(key for key, _, _ in SUMMARY_FIELDS) == sorted(api)
    assert not set(api) & set(items)
    assert [items[name] for name in ("已到期工序（道）", "到期已确认完成工序（道）", "到期按时完成工序（道）",
                                     "到期工序完成率（%）", "到期工序按时完成率（%）")] == [2, 2, 1, 100, 50]


def test_master_overview_reads_tables_in_the_transaction_and_builds_the_graph_after_it(ledger_case, monkeypatch):
    from data.repositories.workbench_master_query_repo import WorkbenchMasterQueryRepository

    case = ledger_case
    client = _client(case, register_master_overview_routes)
    pulls, derived, builds = [], [], []
    original_pull, original_derive = WorkbenchMasterQueryRepository.overview_tables, MasterOverviewFactScope.__post_init__
    original_resources = master_overview.add_resources

    def pull(repo):
        pulls.append(case.conn.in_transaction)
        return original_pull(repo)

    def derive(scope):
        derived.append(case.conn.in_transaction)
        original_derive(scope)

    def resources(graph):
        builds.append(case.conn.in_transaction)
        original_resources(graph)

    monkeypatch.setattr(WorkbenchMasterQueryRepository, "overview_tables", pull)
    monkeypatch.setattr(MasterOverviewFactScope, "__post_init__", derive)
    monkeypatch.setattr(master_overview, "add_resources", resources)
    response = client.get("/api/workbench/v1/master-overview")
    assert response.status_code == 200, response.get_json()
    # Only the raw table pull holds the read transaction; the identity index, outsourcing diagnostics and graph follow it.
    assert (pulls, derived, builds) == ([True], [False], [False])


def test_master_overview_locate_supports_initial_entry_without_snapshot_and_validates_supplied_tokens(
    ledger_case, monkeypatch
):
    import json

    from web.routes.workbench import master_overview as master_overview_route

    case = ledger_case
    client = _client(case, register_master_overview_routes)
    machine_ref = case.ref("machine", "M1")
    locate_path = "/api/workbench/v1/master-overview/locate/equipment/" + machine_ref

    builds, bindings = [], []
    original_resources = master_overview.add_resources
    original_bind = master_overview_route.bind_read_snapshot

    def track_resources(graph):
        builds.append(True)
        original_resources(graph)

    def track_bind(scope_value, fingerprint, token=None, *, as_of):
        bindings.append((scope_value, token))
        return original_bind(scope_value, fingerprint, token, as_of=as_of)

    monkeypatch.setattr(master_overview, "add_resources", track_resources)
    monkeypatch.setattr(master_overview_route, "bind_read_snapshot", track_bind)

    # 跨页首进不带 snapshot_ref：一次建图、只为目标范围签发 1 张读票，返回目标页与可续读的有效 snapshot_ref。
    direct = client.get(locate_path)
    assert direct.status_code == 200, direct.get_json()
    payload = direct.get_json()
    assert len(builds) == 1
    assert len(bindings) == 1 and bindings[0][1] is None
    assert payload["data"]["selected"] == {"domain": "equipment", "entity_ref": machine_ref}
    assert payload["data"]["selected_detail"]["entity"]["ref"] == machine_ref
    assert any(row["ref"] == machine_ref for row in payload["data"]["rows"])
    token = payload["meta"]["snapshot_ref"]
    assert token

    target_scope = json.dumps(payload["data"]["scope"])
    detail = client.get(
        "/api/workbench/v1/master-overview/entities/equipment/" + machine_ref,
        query_string={"scope": target_scope, "snapshot_ref": token, "section": "fields"},
    )
    assert detail.status_code == 200, detail.get_json()

    # 携带空串 ?snapshot_ref= 仍按过期读票拒绝（409 snapshot_stale），且不建图。
    builds.clear()
    empty_token = client.get(locate_path, query_string={"snapshot_ref": ""})
    assert empty_token.status_code == 409 and empty_token.get_json()["error"]["code"] == "snapshot_stale"
    assert builds == []

    # 携带过期 snapshot_ref 仍返回 409 snapshot_stale，且不建图。
    case.conn.execute("UPDATE Machines SET name='Lathe v2' WHERE machine_id='M1'")
    case.conn.commit()
    stale = client.get(locate_path, query_string={"scope": target_scope, "snapshot_ref": token})
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"
    assert builds == []


def test_calibration_reads_in_the_transaction_projects_in_the_read_slot_and_encodes_after_it(lineage_case, monkeypatch):
    """List, detail, facets and export: stored rows inside the read transaction, sample evaluation and projection after
    it while the read slot is held, the export's report versions in a narrow follow-up read of only the filtered
    samples, and the export file encoded only after the slot is released."""
    from core.services.workbench.calibration import facts as calibration_facts
    from core.shared.strict_json import canonical_json
    from data.repositories.workbench_calibration_query_repo import WorkbenchCalibrationQueryRepository
    from tests.workbench.template_lineage_support import completed
    from web.routes.workbench import calibration as calibration_routes
    from web.routes.workbench import calibration_table

    case = lineage_case
    completed(case, [1, 2, 3, 4, 5], prefix="CAL-SLOT", version=2)
    client = _client(case, register_calibration_routes)
    events, original_slot = [], PLAN_READ_SLOTS.slot

    @contextmanager
    def tracked_slot(*args, **kwargs):
        with original_slot(*args, **kwargs):
            events.append("slot")
            try:
                yield
            finally:
                events.append("released")

    def tracked(name, original):
        def call(*args, **kwargs):
            events.append((name, case.conn.in_transaction))
            return original(*args, **kwargs)
        return call

    monkeypatch.setattr(PLAN_READ_SLOTS, "slot", tracked_slot)
    for owner, name, label in ((WorkbenchCalibrationService, "read", "read"),
                               (WorkbenchCalibrationService, "read_detail", "read"),
                               (calibration_facts, "project_state_calibration", "evaluate"),
                               (WorkbenchCalibrationQueryRepository, "selected_report_refs", "report_refs"),
                               (calibration_routes, "calibration_workspace", "project"),
                               (calibration_routes, "suggestion_detail", "project"),
                               (calibration_routes, "export_rows", "project"),
                               (calibration_table, "facet_data", "project"),
                               (calibration_routes, "export_calibration", "encode")):
        monkeypatch.setattr(owner, name, tracked(label, getattr(owner, name)))

    def lifecycle(response, status=200):
        assert response.status_code == status, response.get_json()
        recorded = list(events)
        events.clear()
        return recorded

    evaluated = ["slot", ("read", True), ("evaluate", False), ("project", False), "released"]
    listing = client.get("/api/workbench/v1/calibration")
    assert lifecycle(listing) == evaluated
    token = listing.get_json()["meta"]["snapshot_ref"]
    (suggestion,) = [row for row in listing.get_json()["data"]["items"] if row["status"] == "suggested"]
    detail = client.get("/api/workbench/v1/calibration/" + suggestion["suggestion_ref"], query_string={"snapshot_ref": token})
    assert lifecycle(detail) == ["slot", ("read", True), ("project", False), "released"]
    assert lifecycle(client.get("/api/workbench/v1/calibration/facets/operation_label")) == evaluated
    exported = client.get("/api/workbench/v1/calibration/export", query_string={"snapshot_ref": token, "format": "csv"})
    assert lifecycle(exported) == ["slot", ("read", True), ("evaluate", False), ("report_refs", True),
                                   ("project", False), "released", ("encode", False)]
    # 导出行里的报工版本来自续读里只为筛选命中样本点查的结果，和明细看到的是同一份。
    header, *rows = list(csv.reader(io.StringIO(exported.data.decode("utf-8-sig"))))
    detailed = detail.get_json()["data"]["suggestion"]
    (exported_row,) = [row for row in rows if row[header.index("模板工序编号")] == detailed["template_operation_ref"]]
    expected = detailed["sample_revisions"]
    assert len(expected) == 5 and all(item["report_revision_refs"] for item in expected)
    assert exported_row[header.index("完工记录版本")] == canonical_json(expected)

    # 筛选为空：评估后当场拒绝，不再开续读、不查任何报工版本。
    empty = {"snapshot_ref": token, "format": "csv", "query": "no-such-part"}
    empty_token = client.get("/api/workbench/v1/calibration", query_string={"query": "no-such-part"}).get_json()["meta"]["snapshot_ref"]
    events.clear()
    refused = client.get("/api/workbench/v1/calibration/export", query_string={**empty, "snapshot_ref": empty_token})
    assert refused.get_json()["error"]["code"] == "empty_export"
    assert lifecycle(refused, 422) == ["slot", ("read", True), ("evaluate", False), "released"]

    # 两次读取之间有人报工：续读按同一快照编号核对来源版本，报快照过期，不拿新报工拼旧建议。
    original_export_suggestions = calibration_routes.export_suggestions

    def report_between_reads(facts, query):
        completed(case, [4], prefix="CAL-BETWEEN", version=3)
        return original_export_suggestions(facts, query)

    monkeypatch.setattr(calibration_routes, "export_suggestions", report_between_reads)
    stale = client.get("/api/workbench/v1/calibration/export", query_string={"snapshot_ref": token, "format": "csv"})
    assert stale.get_json()["error"]["code"] == "snapshot_stale"
    assert lifecycle(stale, 409) == ["slot", ("read", True), ("evaluate", False), "released"]


def test_table_export_streams_csv_with_one_bom_and_rows_from_the_start():
    data = {"topic": "delivery", "columns": [{"key": "batch_label", "label": "批次"}, {"key": "hours", "label": "工时"}],
            "scope": ReportScope(plan_ref="b" * 48).scope(), "scope_labels": {}, "provenance": "来源", "data_gaps": ["说明"],
            "summary": review_summary.summary([], []), "plan": {"display_name": "正式计划", "plan_ref": "b" * 48}}
    rows = [{"batch_label": "=SUM(A1)", "hours": 7.0}, {"batch_label": "B2", "hours": 1e-07}]
    snapshot = {"as_of": "2026-09-21T16:46:05", "snapshot_ref": "a" * 48}
    conn = sqlite3.connect(":memory:")
    try:
        engine = ReportEngine(conn)
        decision = ensure_export_size(len(rows))
        exported = export_table(engine, data, rows, snapshot, "csv", decision)
        workbook_file = export_table(engine, data, rows, snapshot, "xlsx", decision)
    finally:
        conn.close()
    raw = exported.data.read()
    assert raw.startswith(codecs.BOM_UTF8) and raw.count(codecs.BOM_UTF8) == 1
    text = raw.decode("utf-8-sig")
    assert text.count("\r\n") == 3 and "\n" not in text.replace("\r\n", "")
    values = list(csv.reader(io.StringIO(text, newline="")))
    assert values[0][:2] == ["批次", "工时"]
    assert [row[:2] for row in values[1:]] == [["'=SUM(A1)", "7"], ["B2", "0.0000001"]]
    assert all(row[2:5] == ["2026-09-21 16:46:05", snapshot["snapshot_ref"], "计划编号：" + "b" * 48] for row in values[1:])
    workbook = openpyxl.load_workbook(workbook_file.data, data_only=False)
    try:
        sheet = workbook["范围全部结果"]
        assert sheet["A2"].data_type == "s" and sheet["A2"].number_format == "@"
        assert list(sheet.values)[1:] == [("=SUM(A1)", 7), ("B2", 1e-07)]
    finally:
        workbook.close()
