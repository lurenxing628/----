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
from web.read_cache import get_read_cache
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
    get_read_cache(client.application).clear()
    too_many = client.get(CATALOG + "downtime")
    assert too_many.status_code == 413 and too_many.get_json()["error"]["message"].startswith("这个统计范围里的停机记录太多")
    monkeypatch.setattr(report_engine, "MAX_WINDOW_DOWNTIMES", 1)
    monkeypatch.setattr(report_engine, "MAX_WINDOW_OPERATIONS", 1)
    get_read_cache(client.application).clear()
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
        get_read_cache(client.application).clear()
        whole = client.get(ANALYTICS)
        detail = client.get(ANALYTICS + "/operations/" + target, query_string={"snapshot_ref": token})
    assert whole.status_code == 413 and whole.get_json()["error"]["code"] == "query_too_large"
    assert detail.status_code == 200, detail.get_json()
    assert detail.get_json()["data"]["detail"]["operation"]["operation_ref"] == target

    case.conn.execute(
        "INSERT INTO Machines(machine_id,name) VALUES ('M2','Active lathe'), ('M3','Never used lathe'), ('M4','Actual only lathe')"
    )
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Actual only operator')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1'), ('M4','T1')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2'), ('O2','M4')")
    case.conn.commit()
    active_machine, unused = case.ref("machine", "M2"), case.ref("machine", "M3")
    actual_only_machine, actual_only_operator = case.ref("machine", "M4"), case.ref("operator", "O2")
    # 未命中筛选的工序（case.op_id）使用仅在实际报工中出现的专属设备 M4 与专属人员 O2。
    case.command(
        "create",
        case.task(2, case.op_id),
        case.values(1, actual_machine_ref=actual_only_machine, actual_operator_ref=actual_only_operator),
    )
    case.command("create", case.task(2, second), case.values(1, actual_machine_ref=active_machine))
    case.conn.execute("DELETE FROM Machines WHERE machine_id = 'M3'")
    case.conn.commit()
    # 前置过滤按关联资源收窄只装载命中工序的台账，同时保真护栏 B 补全整版实际资源目录，下拉框不丢失未命中工序的实际专属资源。
    used = client.get(ANALYTICS, query_string={"resource_type": "machine", "resource_ref": active_machine})
    assert used.status_code == 200, used.get_json()
    used_data = used.get_json()["data"]
    assert [row["operation_ref"] for row in used_data["rows"]] == [target]
    assert {item["ref"] for item in used_data["choices"]["machine"]} == {
        case.ref("machine", "M1"),
        active_machine,
        actual_only_machine,
    }
    assert {item["ref"] for item in used_data["choices"]["operator"]} == {
        case.ref("operator", "O1"),
        actual_only_operator,
    }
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
    monkeypatch.setattr(reports_catalog, "project_report_facts", tracked("report_facts", reports_catalog.project_report_facts))
    monkeypatch.setattr(reports_catalog, "project_catalog_facts", tracked("catalog_facts", reports_catalog.project_catalog_facts))
    monkeypatch.setattr(reports, "report_workspace", tracked("analytics", reports.report_workspace))
    monkeypatch.setattr(reports, "report_detail", tracked("detail", reports.report_detail))
    monkeypatch.setattr(reports_catalog, "report_workspace", tracked("official", reports_catalog.report_workspace))
    monkeypatch.setattr(reports_catalog, "catalog_workspace", tracked("catalog", reports_catalog.catalog_workspace))
    listing = client.get(ANALYTICS).get_json()
    token, operation_ref = listing["meta"]["snapshot_ref"], listing["data"]["rows"][0]["operation_ref"]
    responses = [client.get(ANALYTICS + "/operations/" + operation_ref, query_string={"snapshot_ref": token}),
                 client.get(CATALOG + "utilization"), client.get(CATALOG + "official-review")]
    assert all(response.status_code == 200 for response in responses), [response.get_json() for response in responses]
    # 缓存底盘的台账/内核投影在读事务外、读槽内完成；单工序详情脱槽直读；工作区按 as_of/topic/page 切片在槽外执行。
    assert seen == [
        ("report_facts", False, True),
        ("analytics", False, False),
        ("detail", False, False),
        ("catalog_facts", False, True),
        ("catalog", False, False),
        ("report_facts", False, True),
        ("official", False, False),
    ]


def test_review_full_labels_are_built_only_for_exported_operations(ledger_case, monkeypatch):
    from core.services.workbench.report import review_projection

    case = ledger_case
    client = _client(case, register_report_routes)
    calls, original = [], review_projection.planned_review_labels
    monkeypatch.setattr(review_projection, "planned_review_labels",
                        lambda row: (calls.append(row.operation_ref), original(row))[1])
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
    monkeypatch.setattr(queries, "display_operation", lambda operation, reports, directory, *, all_reports: (
        displayed.append(operation["operation_ref"]),
        original_display(operation, reports, directory, all_reports=all_reports),
    )[1])
    monkeypatch.setattr(review_projection, "project_records", lambda operation, directory, reports, report_gaps: (
        built.append(operation["operation_ref"]), original_records(operation, directory, reports, report_gaps))[1])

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
    # 工序完成情况导出要三种工时，按有效报工合计，同样不构造逐次报工展示行；仅报工记录专题才构造。
    delivery_csv, assembled = export("delivery", "csv")
    assert assembled == ([operation_ref], [])
    (delivery,) = csv.DictReader(io.StringIO(delivery_csv.data.decode("utf-8-sig")))
    assert [delivery[key] for key in ("有效加工工时（小时）", "已知加工工时小计（小时）", "工时未知记录")] == ["1.5", "1.5", "0"]
    # 报工记录专题构造逐次报工展示行；设备、人员工时专题直接按 cohort 分桶汇总，不构造无用的逐次报工展示行。
    for topic, expected_built in (("records", [operation_ref]), ("machines", []), ("people", [])):
        assert export(topic, "csv")[1] == ([], expected_built), topic
        topic_xlsx, assembled = export(topic, "xlsx")
        assert assembled == ([], expected_built), topic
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
    # 再报一笔没填有效工时的（接着上一笔的时段）：有具体原因，三处都写这条原因。
    case.command("create", case.task(1, case.op_id), case.values(
        1, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T11:00:00", effective_processing_hours=None))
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
    # 规格逐项覆盖接口摘要的全部展示指标键（processing_hours_applicable 仅决定工时项是否写“不适用”，不单列成行）；
    # 页面上只有中文项目名，不外露摘要键。
    assert sorted(key for key, _, _ in SUMMARY_FIELDS) == sorted(key for key in api if key != "processing_hours_applicable")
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
                               (calibration_routes, "populate_selected_revisions", "project"),
                               (calibration_table, "facet_data", "project"),
                               (calibration_routes, "export_calibration", "encode")):
        monkeypatch.setattr(owner, name, tracked(label, getattr(owner, name)))

    def lifecycle(response, status=200):
        assert response.status_code == status, response.get_json()
        recorded = list(events)
        events.clear()
        return recorded

    evaluated_cold = ["slot", ("read", True), ("evaluate", False), "released", ("project", False)]
    listing = client.get("/api/workbench/v1/calibration")
    assert lifecycle(listing) == evaluated_cold
    token = listing.get_json()["meta"]["snapshot_ref"]
    (suggestion,) = [row for row in listing.get_json()["data"]["items"] if row["status"] == "suggested"]
    detail = client.get("/api/workbench/v1/calibration/" + suggestion["suggestion_ref"], query_string={"snapshot_ref": token})
    assert lifecycle(detail) == ["slot", ("read", True), ("project", False), "released"]
    # 同修订共享前置底盘：列筛选项命中热底盘，不重占槽、不重读库也不重评估，仅在槽外投影。
    assert lifecycle(client.get("/api/workbench/v1/calibration/facets/operation_label")) == [("project", False)]
    # 导出第一段复用同一热底盘，仅在槽内为命中样本点查报工版本，并在槽外投影和编码导出文件。
    exported = client.get("/api/workbench/v1/calibration/export", query_string={"snapshot_ref": token, "format": "csv"})
    assert lifecycle(exported) == ["slot", ("report_refs", True), "released", ("project", False), ("encode", False)]
    # 导出行里的报工版本来自续读里只为筛选命中样本点查的结果，和明细看到的是同一份。
    header, *rows = list(csv.reader(io.StringIO(exported.data.decode("utf-8-sig"))))
    detailed = detail.get_json()["data"]["suggestion"]
    (exported_row,) = [row for row in rows if row[header.index("模板工序编号")] == detailed["template_operation_ref"]]
    expected = detailed["sample_revisions"]
    assert len(expected) == 5 and all(item["report_revision_refs"] for item in expected)
    assert exported_row[header.index("完工记录版本")] == canonical_json(expected)

    # 筛选为空：首次查询已缓存该前置范围底盘；导出命中底盘后当场拒绝，不再开续读、不查任何报工版本。
    empty = {"snapshot_ref": token, "format": "csv", "query": "no-such-part"}
    empty_token = client.get("/api/workbench/v1/calibration", query_string={"query": "no-such-part"}).get_json()["meta"]["snapshot_ref"]
    events.clear()
    refused = client.get("/api/workbench/v1/calibration/export", query_string={**empty, "snapshot_ref": empty_token})
    assert refused.get_json()["error"]["code"] == "empty_export"
    assert lifecycle(refused, 422) == []

    # 两次读取之间有人报工：续读按同一快照编号核对来源版本，报快照过期，不拿新报工拼旧建议。
    original_export_suggestions = calibration_routes.export_suggestions

    def report_between_reads(facts, query, **kwargs):
        completed(case, [4], prefix="CAL-BETWEEN", version=3)
        return original_export_suggestions(facts, query, **kwargs)

    monkeypatch.setattr(calibration_routes, "export_suggestions", report_between_reads)
    stale = client.get("/api/workbench/v1/calibration/export", query_string={"snapshot_ref": token, "format": "csv"})
    assert stale.get_json()["error"]["code"] == "snapshot_stale"
    assert lifecycle(stale, 409) == ["slot", "released"]


def test_table_export_streams_csv_with_one_bom_and_rows_from_the_start():
    data = {"topic": "delivery", "columns": [{"key": "batch_label", "label": "批次"}, {"key": "hours", "label": "工时"}],
            "scope": ReportScope(plan_ref="b" * 48).scope(), "scope_labels": {}, "provenance": "来源", "data_gaps": ["说明"],
            "summary": review_summary.summary([], []), "plan": {"display_name": "正式计划", "plan_ref": "b" * 48}}
    rows = [
        {"batch_label": "=SUM(A1)", "hours": 7.0, "processing_hours_applicable": True},
        {"batch_label": "B2", "hours": 1e-07, "processing_hours_applicable": True},
    ]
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


def test_actual_resource_drilldown_orthogonal_reconciliation_and_exports(ledger_case, monkeypatch):
    """契约 4：actual_machine_ref × actual_operator_ref 同条报工交集钻取、单次资源目录、official-review 按需装配与精确工时对账。"""
    from werkzeug.datastructures import MultiDict

    from core.services.workbench.report import facts as report_facts
    from core.services.workbench.report import queries as report_queries
    from web.routes.workbench.navigation_boot import WorkbenchNavigationInvalid, read_navigation

    case = ledger_case
    case.conn.execute("INSERT INTO Machines(machine_id, name) VALUES ('M2', '数控二号')")
    case.conn.execute("INSERT INTO Machines(machine_id, name) VALUES ('M3', '数控三号')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M2', 'T1')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M3', 'T1')")
    case.conn.execute("INSERT INTO Operators(operator_id, name) VALUES ('O2', '李四')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id, machine_id) VALUES ('O1', 'M2')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id, machine_id) VALUES ('O2', 'M2')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id, machine_id) VALUES ('O2', 'M3')")
    case.conn.execute("INSERT INTO OpTypes(op_type_id, name) VALUES ('T-EXT', '电镀')")
    case.conn.execute("INSERT INTO Batches(batch_id, part_no, quantity) VALUES ('B2', 'P1', 10)")
    case.conn.execute("INSERT INTO Batches(batch_id, part_no, quantity) VALUES ('B3', 'P1', 5)")
    case.conn.execute("INSERT INTO Batches(batch_id, part_no, quantity) VALUES ('B4', 'P1', 5)")
    op2_id = case.conn.execute(
        "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_id, op_type_name, source, setup_us, unit_us) "
        "VALUES ('OP2', 'B2', 1, 'T1', 'Turning', 'internal', 1800000000, 1800000000)"
    ).lastrowid
    op3_id = case.conn.execute(
        "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_id, op_type_name, source, setup_us, unit_us) "
        "VALUES ('OP3', 'B3', 1, 'T1', 'Turning', 'internal', 1800000000, 3600000000)"
    ).lastrowid
    op4_id = case.conn.execute(
        "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_id, op_type_name, source, setup_us, unit_us) "
        "VALUES ('OP4', 'B4', 1, 'T-EXT', '电镀', 'external', 0, 0)"
    ).lastrowid
    publish_official_plan(
        case.conn,
        2,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T12:00:00"},
            {"op_id": op2_id, "machine_id": "M2", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T12:00:00"},
            {"op_id": op3_id, "machine_id": "M2", "operator_id": "O2",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T12:00:00"},
            {"op_id": op4_id, "machine_id": None, "operator_id": None,
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T12:00:00"},
        ],
    )
    case.conn.commit()
    m1_ref = case.ref("machine", "M1")
    m2_ref = case.ref("machine", "M2")
    m3_ref = case.ref("machine", "M3")
    o1_ref = case.ref("operator", "O1")
    o2_ref = case.ref("operator", "O2")
    op1_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]
    op2_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op2_id),)
    ).fetchone()[0]
    op3_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op3_id),)
    ).fetchone()[0]

    # B1 OP1（目标 10 件，计划设备 M1）：两笔报工，M2×O1 干 4 件 3.5h + M3×O2 干 6 件 6.5h -> 整道累计 10 件已完工
    case.command(
        "create",
        case.task(2, case.op_id),
        case.values(
            4,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T11:30:00",
            effective_processing_hours=3.5,
            actual_machine_ref=m2_ref,
            actual_operator_ref=o1_ref,
        ),
    )
    case.command(
        "create",
        case.task(2, case.op_id),
        case.values(
            6,
            actual_start="2026-09-09T11:30:00",
            actual_end="2026-09-09T18:00:00",
            effective_processing_hours=6.5,
            actual_machine_ref=m3_ref,
            actual_operator_ref=o2_ref,
        ),
    )
    # B3 OP3（目标 5 件，计划设备 M2）：两笔精确小数工时报工，M2×O2 干 0.0625h + 0.0625h = 0.125h，外加 1 秒正工时（0.000277h <= 1/3600）
    case.command(
        "create",
        case.task(2, op3_id),
        case.values(
            2,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T08:03:45",
            effective_processing_hours=0.0625,
            actual_machine_ref=m2_ref,
            actual_operator_ref=o2_ref,
        ),
    )
    case.command(
        "create",
        case.task(2, op3_id),
        case.values(
            2,
            actual_start="2026-09-09T08:04:00",
            actual_end="2026-09-09T08:07:45",
            effective_processing_hours=0.0625,
            actual_machine_ref=m2_ref,
            actual_operator_ref=o2_ref,
        ),
    )
    case.command(
        "create",
        case.task(2, op3_id),
        case.values(
            1,
            actual_start="2026-09-09T08:08:00",
            actual_end="2026-09-09T08:08:01",
            effective_processing_hours=0.000277,
            actual_machine_ref=m2_ref,
            actual_operator_ref=o2_ref,
        ),
    )
    # B4 OP4（外协）：已报工 5 件
    case.command(
        "create",
        case.task(2, op4_id),
        case.external_values(
            5,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T12:00:00",
        ),
    )
    client = _client(case, register_report_routes)

    # 1. 旧配对参数被严格拒绝；类型不符的实际设备/人员编号返回 404；导航恢复同步接受两维独立字段并拒绝旧字段
    assert client.get(ANALYTICS, query_string={"actual_resource_type": "machine"}).status_code == 400
    assert client.get(ANALYTICS, query_string={"actual_resource_ref": m2_ref}).status_code == 400
    assert client.get(ANALYTICS, query_string={"actual_machine_ref": o1_ref}).status_code == 404
    assert client.get(ANALYTICS, query_string={"actual_operator_ref": m2_ref}).status_code == 404
    assert read_navigation(
        "review",
        MultiDict({"nav": '{"version":1,"view":"review","context":{"scope":{"actual_machine_ref":"' + m2_ref + '","actual_operator_ref":"unassigned"}}}'})
    ) is not None
    with pytest.raises(WorkbenchNavigationInvalid):
        read_navigation(
            "review",
            MultiDict({"nav": '{"version":1,"view":"review","context":{"scope":{"actual_resource_type":"machine","actual_resource_ref":"' + m2_ref + '"}}}'})
        )

    # 2. 未钻取：柱状图 M2 工时 = 3.5 + 0.0625 + 0.0625 + 0.000277 = 3.625277h（精确十进制无尾差）
    base_data = client.get(ANALYTICS, query_string={"topic": "delivery"}).get_json()["data"]
    m2_bar = next(row for row in base_data["resources"]["machines"] if row["resource_ref"] == m2_ref)
    assert m2_bar["effective_processing_hours"] == 3.625277
    assert m2_bar["operations"] == 2 and m2_bar["production_reports"] == 4

    # 3. 关联资源 resource_type+resource_ref + focus=unreported 仍查出计划设备 M2 的待报工 OP2
    unrep = client.get(ANALYTICS, query_string={
        "topic": "delivery", "resource_type": "machine", "resource_ref": m2_ref, "focus": "unreported"
    }).get_json()["data"]
    assert [row["operation_ref"] for row in unrep["rows"]] == [op2_ref]

    # 4. 单维实际设备钻取 M2：整道完工状态与累计产量保真，工时/报工数收敛至 M2 子集，与柱图 3.625277h 100% 相等
    drilled_resp = client.get(ANALYTICS, query_string={"topic": "delivery", "actual_machine_ref": m2_ref})
    assert drilled_resp.status_code == 200
    drilled_body = drilled_resp.get_json()
    drilled = drilled_body["data"]
    assert {row["operation_ref"] for row in drilled["rows"]} == {op1_ref, op3_ref}
    assert drilled["summary"]["effective_processing_hours"] == m2_bar["effective_processing_hours"] == 3.625277
    assert drilled["summary"]["production_reports"] == 4

    op1_row = next(row for row in drilled["rows"] if row["operation_ref"] == op1_ref)
    op3_row = next(row for row in drilled["rows"] if row["operation_ref"] == op3_ref)
    assert op1_row["execution_state"] == "complete"
    assert op1_row["known_completed_quantity"] == 10
    assert op1_row["confirmed_finish"] == "2026-09-09T18:00:00"
    assert op1_row["effective_processing_hours"] == 3.5
    assert op1_row["production_report_count"] == 1
    assert op1_row["actual_machine_label"] == "数控二号"
    assert op1_row["operation_hours_context"] == {
        "report_count": 2,
        "effective_processing_hours": 10.0,
        "known_effective_processing_hours": 10.0,
        "unknown_hour_events": 0,
    }
    assert op3_row["effective_processing_hours"] == 0.125277

    # 5. 两维正交同条报工交集：OP1 有 (M2,O1) 与 (M3,O2)，OP3 有 (M2,O2)。
    #    筛 M2 × O2 必须仅命中 OP3（0.125277h），绝不能把 OP1（不同报工分别含 M2 与 O2）误算进来！
    inter_resp = client.get(ANALYTICS, query_string={
        "topic": "delivery", "actual_machine_ref": m2_ref, "actual_operator_ref": o2_ref,
    })
    assert inter_resp.status_code == 200
    inter_body = inter_resp.get_json()
    inter = inter_body["data"]
    assert [row["operation_ref"] for row in inter["rows"]] == [op3_ref]
    assert inter["summary"]["effective_processing_hours"] == 0.125277
    assert inter["summary"]["production_reports"] == 3
    assert [row["resource_ref"] for row in inter["resources"]["machines"]] == [m2_ref]
    assert [row["resource_ref"] for row in inter["resources"]["people"]] == [o2_ref]
    assert inter["resources"]["machines"][0]["effective_processing_hours"] == 0.125277
    assert inter["resources"]["people"][0]["effective_processing_hours"] == 0.125277

    #    筛 M2 × O1 仅命中 OP1 的第一条报工（3.5h），整道完工与累计产量保真，详情同步收敛至该 1 条报工
    inter_op1 = client.get(ANALYTICS, query_string={
        "topic": "delivery", "actual_machine_ref": m2_ref, "actual_operator_ref": o1_ref,
    }).get_json()
    assert [row["operation_ref"] for row in inter_op1["data"]["rows"]] == [op1_ref]
    assert inter_op1["data"]["summary"]["effective_processing_hours"] == 3.5
    detail_resp = client.get(
        ANALYTICS + "/operations/" + op1_ref,
        query_string={
            "topic": "delivery", "actual_machine_ref": m2_ref, "actual_operator_ref": o1_ref,
            "snapshot_ref": inter_op1["meta"]["snapshot_ref"],
        },
    )
    assert detail_resp.status_code == 200
    detail = detail_resp.get_json()["data"]["detail"]
    assert len(detail["records"]) == 1
    assert detail["records"][0]["machine_ref"] == m2_ref and detail["records"][0]["operator_ref"] == o1_ref
    assert detail["records"][0]["effective_processing_hours"] == 3.5
    assert detail["operation"]["known_completed_quantity"] == 10
    assert detail["operation"]["operation_hours_context"]["effective_processing_hours"] == 10.0

    # 6. 单次资源目录构建：两维交集导出 XLSX 仅调用一次 build_resource_directory，且精确对账 0.125277h
    dir_builds = []
    orig_dir = report_facts.build_resource_directory
    with monkeypatch.context() as patch:
        patch.setattr(report_facts, "build_resource_directory",
                      lambda *args, **kwargs: (dir_builds.append(1), orig_dir(*args, **kwargs))[1])
        xlsx_resp = client.get(ANALYTICS + "/export", query_string={
            "topic": "delivery", "format": "xlsx",
            "actual_machine_ref": m2_ref, "actual_operator_ref": o2_ref,
            "snapshot_ref": inter_body["meta"]["snapshot_ref"],
        })
    assert xlsx_resp.status_code == 200
    assert len(dir_builds) == 1, "单次导出只能在 facts 层构建一次资源目录"
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_resp.data), read_only=True)
    try:
        meta_map = {row[0]: row[1] for row in wb["范围与计算方式"].iter_rows(values_only=True)}
        assert "实际设备：数控二号 · 实际人员：李四" in meta_map["筛选范围"]
        assert meta_map["有效加工工时（小时）"] == 0.125277
        sheet_rows = list(wb["范围全部结果"].iter_rows(values_only=True))
        headers = list(sheet_rows[0])
        hour_col = headers.index("有效加工工时（小时）")
        assert [row[hour_col] for row in sheet_rows[1:]] == [0.125277]
    finally:
        wb.close()

    # 7. records 专题 CSV 导出：输出精确十进制工时 0.0625 / 0.0625 / 0.000277（不四舍五入成 0.063 或 0）
    rec_list = client.get(ANALYTICS, query_string={
        "topic": "records", "actual_machine_ref": m2_ref, "actual_operator_ref": o2_ref,
    }).get_json()
    rec_csv = client.get(ANALYTICS + "/export", query_string={
        "topic": "records", "format": "csv",
        "actual_machine_ref": m2_ref, "actual_operator_ref": o2_ref,
        "snapshot_ref": rec_list["meta"]["snapshot_ref"],
    })
    assert rec_csv.status_code == 200
    assert rec_csv.headers["X-Workbench-Row-Count"] == "3"
    csv_rows = list(csv.DictReader(io.StringIO(rec_csv.data.decode("utf-8-sig"))))
    assert [r["有效加工工时（小时）"] for r in csv_rows] == ["0.0625", "0.0625", "0.000277"]
    assert "实际设备：数控二号 · 实际人员：李四" in csv_rows[0]["筛选范围"]

    # 8. 正式执行复盘目录 GET 跳过不消费的整窗 choices/charts/resources，且导出 XLSX 严格对账两维交集
    with monkeypatch.context() as patch:
        patch.setattr(report_facts, "choice_directory", lambda *_: pytest.fail("official-review GET 不应构造整窗 choices"))
        patch.setattr(report_queries, "charts", lambda *_: pytest.fail("official-review GET 不应构造趋势图表"))
        patch.setattr(report_queries, "project_resource_topic", lambda *_, **__: pytest.fail("official-review GET 不应构造资源副表"))
        patch.setattr(report_queries, "project_resource_rows", lambda *_, **__: pytest.fail("official-review GET 不应构造资源副表"))
        official_get = client.get("/api/workbench/v1/reports/official-review", query_string={
            "topic": "delivery", "actual_machine_ref": m2_ref, "actual_operator_ref": o2_ref,
        })
    assert official_get.status_code == 200
    official_data = official_get.get_json()["data"]
    assert "choices" not in official_data and "charts" not in official_data and "resources" not in official_data
    assert [row["operation_ref"] for row in official_data["rows"]] == [op3_ref]
    official_xlsx = client.get("/api/workbench/v1/reports/official-review/export", query_string={
        "topic": "delivery", "format": "xlsx",
        "actual_machine_ref": m2_ref, "actual_operator_ref": o2_ref,
        "snapshot_ref": inter_body["meta"]["snapshot_ref"],
    })
    assert official_xlsx.status_code == 200
    wb2 = openpyxl.load_workbook(io.BytesIO(official_xlsx.data), read_only=True)
    try:
        meta2 = {row[0]: row[1] for row in wb2["查询摘要"].iter_rows(values_only=True)}
        assert "实际设备：数控二号 · 实际人员：李四" in meta2["筛选范围"]
        rows2 = list(wb2["计划和现场实际"].iter_rows(values_only=True))
        assert len(rows2) == 2
        res_col = list(rows2[0]).index("实际资源")
        assert rows2[1][res_col] == "数控二号 / 李四"
    finally:
        wb2.close()

    # 9. 正交共存：同时带关联资源 M1（OP1 计划设备）与实际设备 M2 -> 仅命中 OP1（3.5h）
    ortho = client.get(ANALYTICS, query_string={
        "topic": "delivery",
        "resource_type": "machine", "resource_ref": m1_ref,
        "actual_machine_ref": m2_ref,
    }).get_json()["data"]
    assert [row["operation_ref"] for row in ortho["rows"]] == [op1_ref]
    assert ortho["summary"]["effective_processing_hours"] == 3.5


def test_two_axis_drilldown_pushes_index_filter_before_limit_and_scopes_report_level_gaps(ledger_case, monkeypatch):
    """D8.3：两轴实际资源钻取在候选上限前按索引前推过滤，同时按命中 report_ref 子集过滤报工级缺口（保留整道工序级缺口），
    确保 focus=data_gaps、详情与导出完全一致。"""
    from core.services.workbench.report import facts as report_facts_mod

    case = ledger_case
    case.conn.executescript(
        """
        INSERT INTO Machines(machine_id, name) VALUES ('M2', '二号机');
        INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M2', 'T1');
        INSERT INTO Operators(operator_id, name) VALUES ('O2', '二号工');
        INSERT INTO OperatorMachine(operator_id, machine_id) VALUES ('O2', 'M2');
        INSERT INTO Batches(batch_id, part_no, quantity) VALUES ('B2', 'P1', 5);
        INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_id, op_type_name, source, setup_us, unit_us)
        VALUES ('B2-OP1', 'B2', 1, 'T1', 'Turning', 'internal', 1800000000, 3600000000);
        """
    )
    case.conn.commit()
    op2_id = case.conn.execute("SELECT id FROM BatchOperations WHERE op_code='B2-OP1'").fetchone()[0]
    publish_official_plan(
        case.conn,
        2,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T12:00:00"},
            {"op_id": op2_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T12:00:00"},
        ],
    )
    case.conn.commit()
    m1_ref, m2_ref = case.ref("machine", "M1"), case.ref("machine", "M2")
    o1_ref, o2_ref = case.ref("operator", "O1"), case.ref("operator", "O2")
    op1_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]

    # OP1 三笔报工：M1×O1 填齐（2h、4 件）；M2×O2 一笔缺工时（3 件）+ 一笔填齐（3h、3 件）-> 整道 data_quality=incomplete
    case.command(
        "create",
        case.task(2, case.op_id),
        case.values(
            4,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T10:00:00",
            effective_processing_hours=2.0,
            actual_machine_ref=m1_ref,
            actual_operator_ref=o1_ref,
        ),
    )
    case.command(
        "create",
        case.task(2, case.op_id),
        case.values(
            3,
            actual_start="2026-09-09T10:00:00",
            actual_end="2026-09-09T12:00:00",
            effective_processing_hours=None,
            actual_machine_ref=m2_ref,
            actual_operator_ref=o2_ref,
        ),
    )
    case.command(
        "create",
        case.task(2, case.op_id),
        case.values(
            3,
            actual_start="2026-09-09T12:00:00",
            actual_end="2026-09-09T15:00:00",
            effective_processing_hours=3.0,
            actual_machine_ref=m2_ref,
            actual_operator_ref=o2_ref,
        ),
    )
    client = _client(case, register_report_routes)

    # 1) 钻取 M1×O1（填齐的报工）：无报工级缺口，records_complete=True、focus=data_gaps 不误中，详情与导出一致，整道总合格数仍为 10
    m1o1_body = client.get(ANALYTICS, query_string={"topic": "quality", "actual_machine_ref": m1_ref, "actual_operator_ref": o1_ref}).get_json()
    m1o1 = m1o1_body["data"]
    assert len(m1o1["rows"]) == 1
    row_clean = m1o1["rows"][0]
    assert row_clean["operation_ref"] == op1_ref
    assert row_clean["known_completed_quantity"] == 10 and row_clean["execution_state"] == "partial"
    assert row_clean["production_report_count"] == 1 and row_clean["records_complete"] is True
    assert row_clean["data_quality"] == "complete" and row_clean["data_gaps"] == [] and row_clean["data_gaps_text"] == "无"
    m1o1_gaps = client.get(ANALYTICS, query_string={
        "topic": "quality", "focus": "data_gaps", "actual_machine_ref": m1_ref, "actual_operator_ref": o1_ref
    }).get_json()["data"]
    assert m1o1_gaps["rows"] == []
    m1o1_detail = client.get(f"{ANALYTICS}/operations/{op1_ref}", query_string={
        "topic": "quality", "actual_machine_ref": m1_ref, "actual_operator_ref": o1_ref,
        "snapshot_ref": m1o1_body["meta"]["snapshot_ref"],
    }).get_json()["data"]["detail"]
    assert m1o1_detail["operation"]["records_complete"] is True
    assert m1o1_detail["operation"]["data_gaps"] == [] and m1o1_detail["operation"]["data_quality"] == "complete"

    # 2) A13：focus=data_gaps 未钻取时，实际资源柱图与设备/人员专题按点击后同一条规则判定，
    # 不画出点击后 0 行的干净 M1/O1 假柱；M2/O2 桶内两条报工（1 缺口 + 1 完整 3h）均计入，与点击钻取及三类导出逐项相等！
    gaps_overview = client.get(ANALYTICS, query_string={"topic": "delivery", "focus": "data_gaps"}).get_json()
    gaps_data = gaps_overview["data"]
    assert [row["resource_ref"] for row in gaps_data["resources"]["machines"]] == [m2_ref]
    assert [row["resource_ref"] for row in gaps_data["resources"]["people"]] == [o2_ref]
    m2_bar = gaps_data["resources"]["machines"][0]
    assert (m2_bar["operations"], m2_bar["batches"], m2_bar["production_reports"]) == (1, 1, 2)
    assert (m2_bar["effective_processing_hours"], m2_bar["known_effective_processing_hours"], m2_bar["unknown_hour_events"]) == (None, 3.0, 1)

    # 设备与人员工时专题在 focus=data_gaps 与 focus=all 下，页面摘要、表格行、CSV 明细与 XLSX 摘要/明细逐项相等：
    # data_gaps 剔除干净 M1/O1 桶（仅 M2/O2，2 笔报工，已知小计 3h）；all 排除无资源桶的未报工工序 OP2（2 桶共 1 道工序、3 笔报工，已知小计 5h）。
    # 同时 R5-A7：charts.insights 保持整道 cohort 口径，与点击钻取 delivery 工序专题的 charts.insights 及 summary 严格一致。
    delivery_insights_by_focus = {
        focus: client.get(ANALYTICS, query_string={"topic": "delivery", "focus": focus}).get_json()["data"]
        for focus in ("data_gaps", "all")
    }
    for focus, delivery_data in delivery_insights_by_focus.items():
        assert delivery_data["charts"]["insights"] == {
            key: delivery_data["summary"][key] for key in review_summary.INSIGHT_FIELDS
        }, focus
    assert delivery_insights_by_focus["data_gaps"]["charts"]["insights"]["production_reports"] == 3
    assert delivery_insights_by_focus["data_gaps"]["charts"]["insights"]["known_effective_processing_hours"] == 5.0
    assert delivery_insights_by_focus["data_gaps"]["charts"]["insights"]["unknown_hour_events"] == 1

    for topic, expected_ref_all, expected_ref_gaps, expected_label_gaps in (
        ("machines", {m1_ref, m2_ref}, [m2_ref], "二号机"),
        ("people", {o1_ref, o2_ref}, [o2_ref], "二号工"),
    ):
        for focus, expected_refs, expected_ops, expected_reports, expected_known, expected_unknown in (
            ("data_gaps", expected_ref_gaps, 1, 2, 3.0, 1),
            ("all", expected_ref_all, 1, 3, 5.0, 1),
        ):
            listing = client.get(ANALYTICS, query_string={"topic": topic, "focus": focus}).get_json()
            data = listing["data"]
            rows = data["rows"]
            if isinstance(expected_refs, list):
                assert [row["resource_ref"] for row in rows] == expected_refs, (topic, focus)
            else:
                assert {row["resource_ref"] for row in rows} == expected_refs, (topic, focus)
            assert data["summary"]["operations"] == expected_ops, (topic, focus)
            assert data["summary"]["production_reports"] == expected_reports, (topic, focus)
            assert data["summary"]["effective_processing_hours"] is None, (topic, focus)
            assert data["summary"]["known_effective_processing_hours"] == expected_known, (topic, focus)
            assert data["summary"]["unknown_hour_events"] == expected_unknown, (topic, focus)
            assert data["charts"]["insights"] == delivery_insights_by_focus[focus]["charts"]["insights"], (topic, focus)
            if focus == "data_gaps":
                assert data["charts"]["insights"]["production_reports"] == 3, (topic, focus)
                assert data["charts"]["insights"]["known_effective_processing_hours"] == 5.0, (topic, focus)
            assert sum(row["production_reports"] for row in rows) == data["summary"]["production_reports"], (topic, focus)
            assert sum(row["known_effective_processing_hours"] for row in rows) == data["summary"]["known_effective_processing_hours"], (topic, focus)
            assert sum(row["unknown_hour_events"] for row in rows) == data["summary"]["unknown_hour_events"], (topic, focus)

            topic_csv = client.get(ANALYTICS + "/export", query_string={
                "topic": topic, "focus": focus, "format": "csv", "snapshot_ref": listing["meta"]["snapshot_ref"],
            })
            assert topic_csv.status_code == 200
            csv_rows = list(csv.DictReader(io.StringIO(topic_csv.data.decode("utf-8-sig"))))
            assert len(csv_rows) == len(rows), (topic, focus)
            assert sum(int(r["逐次报工数"]) for r in csv_rows) == expected_reports, (topic, focus)
            if focus == "data_gaps":
                assert csv_rows[0]["实际资源"] == expected_label_gaps and csv_rows[0]["逐次报工数"] == "2"

            topic_xlsx = client.get(ANALYTICS + "/export", query_string={
                "topic": topic, "focus": focus, "format": "xlsx", "snapshot_ref": listing["meta"]["snapshot_ref"],
            })
            assert topic_xlsx.status_code == 200
            wb_topic = openpyxl.load_workbook(io.BytesIO(topic_xlsx.data), read_only=True)
            try:
                topic_meta = {row[0]: row[1] for row in wb_topic["范围与计算方式"].iter_rows(values_only=True)}
                assert [topic_meta[name] for name in SUMMARY_HOUR_ITEMS] == [
                    expected_reports, expected_ops, "未知", expected_known, expected_unknown,
                ], (topic, focus)
                assert topic_meta["范围内工序（道）"] == expected_ops, (topic, focus)
                sheet_rows = list(wb_topic["范围全部结果"].iter_rows(values_only=True))
                headers = list(sheet_rows[0])
                rep_col = headers.index("逐次报工数")
                known_col = headers.index("已知加工工时小计（小时）")
                unk_col = headers.index("工时未知记录")
                assert len(sheet_rows) - 1 == len(rows), (topic, focus)
                assert sum(r[rep_col] for r in sheet_rows[1:]) == expected_reports, (topic, focus)
                assert sum(r[known_col] for r in sheet_rows[1:]) == expected_known, (topic, focus)
                assert sum(r[unk_col] for r in sheet_rows[1:]) == expected_unknown, (topic, focus)
            finally:
                wb_topic.close()

    # 点击 M2 柱钻取（focus=data_gaps, actual_machine_ref=m2_ref）：列表、汇总、逐次报工、详情与 CSV/XLSX 导出 100% 逐项相等
    m2_drill_body = client.get(ANALYTICS, query_string={
        "topic": "delivery", "focus": "data_gaps", "actual_machine_ref": m2_ref,
    }).get_json()
    m2_drill = m2_drill_body["data"]
    assert [row["operation_ref"] for row in m2_drill["rows"]] == [op1_ref]
    op_m2 = m2_drill["rows"][0]
    assert (op_m2["production_report_count"], op_m2["records_complete"], op_m2["data_quality"]) == (2, False, "incomplete")
    assert (op_m2["effective_processing_hours"], op_m2["known_effective_processing_hours"], op_m2["unknown_hour_events"]) == (None, 3.0, 1)
    assert (m2_drill["summary"]["operations"], m2_drill["summary"]["production_reports"]) == (1, 2)
    assert (m2_drill["summary"]["effective_processing_hours"], m2_drill["summary"]["known_effective_processing_hours"], m2_drill["summary"]["unknown_hour_events"]) == (None, 3.0, 1)
    m2_detail = client.get(f"{ANALYTICS}/operations/{op1_ref}", query_string={
        "topic": "delivery", "focus": "data_gaps", "actual_machine_ref": m2_ref,
        "snapshot_ref": m2_drill_body["meta"]["snapshot_ref"],
    }).get_json()["data"]["detail"]
    assert len(m2_detail["records"]) == 2
    assert (m2_detail["operation"]["production_report_count"], m2_detail["operation"]["records_complete"]) == (2, False)
    assert [r["data_quality"] for r in m2_detail["records"]] == ["incomplete", "complete"]
    m2_xlsx = client.get(ANALYTICS + "/export", query_string={
        "topic": "delivery", "focus": "data_gaps", "actual_machine_ref": m2_ref,
        "format": "xlsx", "snapshot_ref": m2_drill_body["meta"]["snapshot_ref"],
    })
    assert m2_xlsx.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(m2_xlsx.data), read_only=True)
    try:
        meta = {row[0]: row[1] for row in wb["范围与计算方式"].iter_rows(values_only=True)}
        assert [meta[name] for name in SUMMARY_HOUR_ITEMS] == [2, 1, "未知", 3, 1]
    finally:
        wb.close()

    # 3) 前推索引过滤：即使总工序数（2）> 收紧的 MAX_WINDOW_OPERATIONS（1），钻取命中 1 道工序仍 200 成功
    monkeypatch.setattr(report_facts_mod, "MAX_WINDOW_OPERATIONS", 1)
    get_read_cache(client.application).clear()
    assert client.get(ANALYTICS, query_string={"topic": "delivery"}).status_code == 413
    narrowed = client.get(ANALYTICS, query_string={"topic": "delivery", "actual_machine_ref": m1_ref, "actual_operator_ref": o1_ref})
    assert narrowed.status_code == 200
    assert [row["operation_ref"] for row in narrowed.get_json()["data"]["rows"]] == [op1_ref]


def test_report_prefilter_preserves_event_limit_unassigned_null_lookup_choices_and_cache_isolation(
    ledger_case, monkeypatch
):
    """分片 2 契约：前置过滤覆盖 unassigned IS NULL 与外协排除，保真护栏 A（413 事件边界）与 B（整版 choices），
    且 WorkbenchReadCache 跨 topic/focus 共享只读事实并保持零原地改写与旧票 409。"""
    case = ledger_case
    case.conn.executescript(
        """
        INSERT INTO Machines(machine_id, name) VALUES ('M2', '二号车床'), ('M-EX', '实际专属车床');
        INSERT INTO Operators(operator_id, name) VALUES ('O-EX', '实际专属技师');
        INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M2', 'T1'), ('M-EX', 'T1');
        INSERT INTO OperatorMachine(operator_id, machine_id) VALUES ('O1', 'M2'), ('O-EX', 'M-EX');
        INSERT INTO OpTypes(op_type_id, name, category) VALUES ('T-EXT', '热处理', 'external');
        INSERT INTO Batches(batch_id, part_no, quantity) VALUES ('B2', 'P1', 5), ('B3', 'P1', 5);
        """
    )
    op2_id = case.conn.execute(
        "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_id, op_type_name, source, setup_us, unit_us) "
        "VALUES ('B2-OP1', 'B2', 1, 'T1', 'Turning', 'internal', 1800000000, 1800000000)"
    ).lastrowid
    op3_id = case.conn.execute(
        "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_id, op_type_name, source, setup_us, unit_us) "
        "VALUES ('B3-OP1', 'B3', 1, 'T-EXT', '热处理', 'external', 0, 0)"
    ).lastrowid
    publish_official_plan(
        case.conn,
        2,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
            {"op_id": op2_id, "machine_id": "M2", "operator_id": "O1",
             "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T12:00:00"},
            {"op_id": op3_id, "machine_id": None, "operator_id": None,
             "start_time": "2026-09-09T12:00:00", "end_time": "2026-09-09T14:00:00"},
        ],
    )
    case.conn.commit()
    m1_ref, m2_ref = case.ref("machine", "M1"), case.ref("machine", "M2")
    m_ex_ref, o_ex_ref = case.ref("machine", "M-EX"), case.ref("operator", "O-EX")
    o1_ref = case.ref("operator", "O1")
    op1_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]
    # OP1 报 1 条 actual_machine_ref=NULL（未填写设备），验证 unassigned 走 IS NULL 命中 OP1 且排除外协 OP3。
    case.command("create", case.task(2, case.op_id), case.values(2, actual_machine_ref=None))
    # OP2 报 1 条（使用未出现在计划中的专属设备 M-EX 与专属人员 O-EX）并更正 1 次（有效修订 2）+ 1 条被撤销报工（撤销修订 1 + 撤销事件 1）。
    r2 = case.command(
        "create", case.task(2, op2_id),
        case.values(
            2,
            actual_machine_ref=m_ex_ref,
            actual_operator_ref=o_ex_ref,
            actual_start="2026-09-09T10:00:00",
            actual_end="2026-09-09T11:00:00",
            effective_processing_hours=0.5,
        ),
    )["data"]["rows"][0]
    case.command(
        "correct", r2["report_ref"],
        {"original_revision_ref": r2["revision_ref"], "reason": "核对数量", "completed_quantity": 3},
    )
    r2_void = case.command(
        "create", case.task(2, op2_id),
        case.values(
            1,
            actual_machine_ref=m2_ref,
            actual_start="2026-09-09T11:00:00",
            actual_end="2026-09-09T11:30:00",
            effective_processing_hours=0.25,
        ),
    )["data"]["rows"][0]
    case.command(
        "report_void", r2_void["report_ref"],
        {"original_revision_ref": r2_void["revision_ref"], "reason": "误录撤销", "declared_operator": "班长"},
    )
    case.command(
        "create", case.task(2, op3_id),
        case.external_values(5, actual_start="2026-09-09T12:00:00", actual_end="2026-09-09T14:00:00"),
    )
    client = _client(case, register_report_routes)

    # 1. unassigned 走 actual_machine_ref IS NULL 命中 OP1，排除外协 OP3，且保真护栏 B 保留未命中工序 OP2 实际使用的专属资源 M-EX/O-EX。
    unassigned = client.get(ANALYTICS, query_string={"resource_type": "machine", "resource_ref": "unassigned"})
    assert unassigned.status_code == 200, unassigned.get_json()
    unassigned_data = unassigned.get_json()["data"]
    assert [row["operation_ref"] for row in unassigned_data["rows"]] == [op1_ref]
    assert {item["ref"] for item in unassigned_data["choices"]["machine"]} == {m1_ref, m2_ref, m_ex_ref}
    assert {item["ref"] for item in unassigned_data["choices"]["operator"]} == {o1_ref, o_ex_ref}

    # 2. 保真护栏 A：query 将 rows 收窄为 1 行，原 all_rows 有效修订 4、撤销修订 1、撤销事件 1（合计历史 6 条）。
    b1_snap = client.get(ANALYTICS, query_string={"topic": "records", "query": "B1"}).get_json()["meta"]["snapshot_ref"]
    with monkeypatch.context() as patch:
        patch.setattr(report_facts, "MAX_WINDOW_REPORTS", 3)
        get_read_cache(client.application).clear()
        too_many_list = client.get(ANALYTICS, query_string={"query": "B1"})
        assert too_many_list.status_code == 413 and too_many_list.get_json()["error"]["code"] == "query_too_large"
    with monkeypatch.context() as patch:
        patch.setattr(report_facts, "MAX_WINDOW_REPORTS", 4)
        get_read_cache(client.application).clear()
        ok_list = client.get(ANALYTICS, query_string={"query": "B1"})
        assert ok_list.status_code == 200, ok_list.get_json()
    with monkeypatch.context() as patch:
        patch.setattr(report_facts, "MAX_WINDOW_REPORTS", 5)
        get_read_cache(client.application).clear()
        too_many_export = client.get(
            ANALYTICS + "/export",
            query_string={"topic": "records", "query": "B1", "format": "csv", "snapshot_ref": b1_snap},
        )
        assert too_many_export.status_code == 413 and too_many_export.get_json()["error"]["code"] == "query_too_large"
    with monkeypatch.context() as patch:
        patch.setattr(report_facts, "MAX_WINDOW_REPORTS", 6)
        get_read_cache(client.application).clear()
        ok_export = client.get(
            ANALYTICS + "/export",
            query_string={"topic": "records", "query": "B1", "format": "csv", "snapshot_ref": b1_snap},
        )
        assert ok_export.status_code == 200
    get_read_cache(client.application).clear()

    # 3. 缓存跨 topic/focus 共享只读 facts，零重复 read，零原地改写，换 focus 旧票必 409。
    read_calls, orig_read = [], report_facts.WorkbenchReportFacts.read

    def counted_read(self, *args, **kwargs):
        read_calls.append(kwargs.get("include_choices"))
        return orig_read(self, *args, **kwargs)

    monkeypatch.setattr(report_facts.WorkbenchReportFacts, "read", counted_read)
    first_delivery = client.get(ANALYTICS, query_string={"topic": "delivery"})
    assert first_delivery.status_code == 200
    token = first_delivery.get_json()["meta"]["snapshot_ref"]
    quality = client.get(ANALYTICS, query_string={"topic": "quality", "snapshot_ref": token})
    focused = client.get(ANALYTICS, query_string={"topic": "delivery", "focus": "data_gaps"})
    second_delivery = client.get(ANALYTICS, query_string={"topic": "delivery", "snapshot_ref": token})
    assert quality.status_code == focused.status_code == second_delivery.status_code == 200
    assert read_calls == [True]
    assert "actual_machine_label" not in quality.get_json()["data"]["rows"][0]
    assert second_delivery.get_json()["data"] == first_delivery.get_json()["data"]
    stale_focus = client.get(ANALYTICS, query_string={"topic": "delivery", "focus": "data_gaps", "snapshot_ref": token})
    assert stale_focus.status_code == 409 and stale_focus.get_json()["error"]["code"] == "snapshot_stale"


def test_records_topic_caches_slim_analytics_facts_hydrates_only_visible_page_and_guards_snapshot(
    ledger_case, monkeypatch
):
    """复盘分析缓存仅驻留紧凑分析事实（无计划双存时间与宽报工展示字段）；报工专题在紧凑条目上完成全量排序后
    仅按页补齐当前页可见行，跨快照写入时带票 409、无票自动重试返回一致新页。"""
    from core.services.report.plan_labels import planned_review_labels
    from core.services.workbench.report import queries as report_queries
    from core.services.workbench.report.compact_facts import ReportAnalyticsRecord, ReportPlanRow
    from core.services.workbench.run.workspace_rows import (
        CandidateTaskRow,
        ReferenceTaskRow,
        WorkspaceRowInterner,
        WorkspaceSegment,
        compact_task_span,
    )
    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository

    # 1. 结构契约：计划行与候选/参考任务行均无冗余字符串时间槽位；compact_task_span 保留冻结分段参与跨度计算。
    assert "start_time" not in ReportPlanRow._fields and "end_time" not in ReportPlanRow._fields
    for cls in (WorkspaceSegment, CandidateTaskRow, ReferenceTaskRow):
        assert "start" not in cls._fields and "end" not in cls._fields
    interner = WorkspaceRowInterner()
    effort_dto = {
        "source": "internal", "quantity_basis": "batch_quantity", "target_quantity": 10,
        "setup_standard_hours": 0.5, "processing_standard_hours": 1.0, "required_standard_hours": 1.5,
        "setup_state": "required", "requirement_role": "planned", "external_cycle_days": None,
        "external_group_id": None, "external_merge_mode": None, "effort_basis": "standard",
        "execution_quantity_basis": None, "execution_target_quantity": None, "remaining_quantity": 10,
        "data_gaps": [], "state": "ready", "allocation_state": "planned", "evidence_source": None,
        "standard": {
            "basis": "standard", "setup_standard_hours": 0.5, "unit_standard_hours": 0.1,
            "target_quantity": 10, "remaining_quantity": 10, "standard_total_hours": 1.5,
            "state": "ready", "reason": None,
        },
    }
    raw_task = {
        "operation_ref": "o" * 48, "batch_ref": "b" * 48, "batch_label": "B1", "part_label": "P1",
        "sequence": 1, "process_label": "OP1 / Turning", "source": "internal", "supplier": None,
        "piece_id": None, "quantity": 10, "batch_quantity": 10, "due_date": None, "due_state": "no_due_date",
        "due_issue": None, "execution_at_generation": None, "data_gaps": [], "process_type_ref": None,
        "process_type_label": None, "row_ref": "r" * 48, "retention_reason": None,
        "machine": {"ref": "m" * 48, "label": "M1"}, "operator": {"ref": "u" * 48, "label": "O1"},
        "occupied_machine_refs": ["m" * 48], "occupied_operator_refs": ["u" * 48],
        "occupied_segments": [
            {
                "role": "actual",
                "start": "2026-09-08T07:30:00",
                "end": "2026-09-08T09:00:00",
                "machine": {"ref": "m" * 48, "label": "M1"},
                "operator": {"ref": "u" * 48, "label": "O1"},
            }
        ],
    }
    packed = interner.pack_candidate_task(
        raw_task,
        effort_dto,
        interval=(datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 12, 0)),
        history_bounds=((datetime(2026, 9, 8, 7, 30), datetime(2026, 9, 8, 9, 0)),),
    )
    assert compact_task_span([packed]) == {"start": "2026-09-08T07:30:00", "end": "2026-09-09T12:00:00"}
    dto = packed.to_dict()
    assert (dto["start"], dto["end"]) == ("2026-09-09T08:00:00", "2026-09-09T12:00:00")
    assert dto["occupied_segments"][0]["start"] == "2026-09-08T07:30:00"

    # 2. 构造 12 道工序、15 条有效报工（含长备注、缺失工时/时间、并列排序值），覆盖分页边界与四列排序。
    case = ledger_case
    case.conn.execute("INSERT INTO Batches(batch_id, part_no, quantity) VALUES ('B2', 'P1', 20)")
    op_ids = [case.op_id]
    schedule_rows = [{
        "op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
        "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00",
    }]
    for idx in range(1, 12):
        batch = "B1" if idx % 2 == 0 else "B2"
        op_id = case.conn.execute(
            "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_id, op_type_name, source, setup_us, unit_us) "
            "VALUES (?, ?, ?, 'T1', 'Turning', 'internal', 0, 360000000)",
            (f"{batch}-OP{idx:02d}", batch, idx + 1),
        ).lastrowid
        op_ids.append(op_id)
        day = 9 + (idx // 4)
        hour = 8 + (idx % 4) * 2
        schedule_rows.append({
            "op_id": op_id, "machine_id": "M1", "operator_id": "O1",
            "start_time": f"2026-09-{day:02d}T{hour:02d}:00:00",
            "end_time": f"2026-09-{day:02d}T{hour + 1:02d}:00:00",
        })
    publish_official_plan(case.conn, 2, schedule_rows)
    case.conn.commit()

    created_refs = []
    for idx in range(15):
        op_id = op_ids[idx % len(op_ids)]
        start_min = idx * 30
        sh, sm = divmod(8 * 60 + start_min, 60)
        eh, em = divmod(8 * 60 + start_min + 20, 60)
        remark = f"长备注-{idx:02d}-" + ("甲" * 120)
        values = case.values(
            None if idx == 13 else (idx % 4) + 1,
            actual_start=None if idx == 14 else f"2026-09-09T{sh:02d}:{sm:02d}:00",
            actual_end=None if idx == 14 else f"2026-09-09T{eh:02d}:{em:02d}:00",
            effective_processing_hours=None if idx == 12 else round(0.05 * ((idx % 5) + 1), 4),
            remark=remark,
            declared_operator=f"经办人{idx:02d}",
        )
        res = case.command("create", case.task(2, op_id), values)
        created_refs.append(res["data"]["rows"][0]["report_ref"])

    client = _client(case, register_report_routes)
    cache = get_read_cache(client.application)
    cache.clear()

    # 3. 首次读取落入缓存：验证缓存里存的是紧凑 ReportAnalyticsRecord（无 remark/declared_operator/revision_ref），
    #    且 planned_review_labels 消费无 start_time/end_time 的 ReportPlanRow 产出精确本地时间文本。
    from web.routes.workbench.reports_catalog import ReportAnalyticsFactsSnapshot

    first_delivery = client.get(ANALYTICS, query_string={"topic": "delivery"})
    assert first_delivery.status_code == 200
    cached_facts = next(
        item.payload
        for item in cache._snapshots.values()
        if isinstance(item.payload, ReportAnalyticsFactsSnapshot)
    )
    assert len(cached_facts.rows) == 12 and len(cached_facts.projections) == 12
    labels = planned_review_labels(cached_facts.rows[0])
    assert labels["planned_start_time_label"] == "2026-09-09 08:00:00"
    assert labels["planned_end_time_label"] == "2026-09-09 10:00:00"
    cached_reports = [rep for proj in cached_facts.projections for rep in proj.reports]
    assert len(cached_reports) == 15
    assert all(type(rep) is ReportAnalyticsRecord for rep in cached_reports)
    assert not hasattr(cached_reports[0], "remark") and not hasattr(cached_reports[0], "declared_operator")

    # 4. 报工专题分页：仅按 report_ref 主键窄查当前页（严格等于可见页集合）且占 PLAN_READ_SLOTS 读槽，
    #    覆盖全部 4 个排序列 × asc/desc 与 CSV 导出全量顺序逐条对账。
    materialized = []
    hydrated_ref_sets = []
    hydrated_row_counts = []
    hydrated_slot_depths = []
    slot_held = []
    orig_row = report_queries.project_record_row
    orig_by_refs = WorkbenchExecutionRepository.active_reports_by_refs
    orig_slot = PLAN_READ_SLOTS.slot

    @contextmanager
    def tracked_slot(*args, **kwargs):
        with orig_slot(*args, **kwargs):
            slot_held.append(True)
            try:
                yield
            finally:
                slot_held.pop()

    def tracked_row(*args, **kwargs):
        row = orig_row(*args, **kwargs)
        materialized.append(row["report_ref"])
        return row

    def tracked_by_refs(repo, report_refs):
        hydrated_ref_sets.append(set(report_refs))
        hydrated_slot_depths.append(len(slot_held))
        rows = orig_by_refs(repo, report_refs)
        hydrated_row_counts.append(len(rows))
        return rows

    for sort_field in ("event_time", "batch_label", "completed_quantity", "effective_processing_hours"):
        for direction in ("asc", "desc"):
            materialized.clear()
            hydrated_ref_sets.clear()
            hydrated_row_counts.clear()
            hydrated_slot_depths.clear()
            with monkeypatch.context() as patch:
                patch.setattr(PLAN_READ_SLOTS, "slot", tracked_slot)
                patch.setattr(report_queries, "project_record_row", tracked_row)
                patch.setattr(WorkbenchExecutionRepository, "active_reports_by_refs", tracked_by_refs)
                patch.setattr(
                    WorkbenchExecutionRepository,
                    "active_reports",
                    lambda *_, **__: pytest.fail("cached records pagination must hydrate via active_reports_by_refs"),
                )
                patch.setattr(
                    report_queries,
                    "cohort_records",
                    lambda *_, **__: pytest.fail("report_workspace must not materialize full cohort_records"),
                )
                p1 = client.get(ANALYTICS, query_string={
                    "topic": "records", "page": "1", "size": "10", "sort": sort_field, "direction": direction,
                })
                assert p1.status_code == 200, p1.get_json()
                p1_body = p1.get_json()
                p1_rows = p1_body["data"]["rows"]
                assert len(p1_rows) == 10 and len(materialized) == 10
                assert hydrated_ref_sets[-1] == {row["report_ref"] for row in p1_rows}
                assert hydrated_row_counts[-1] == 10 and hydrated_slot_depths[-1] == 1

                p2 = client.get(ANALYTICS, query_string={
                    "topic": "records", "page": "2", "size": "10", "sort": sort_field, "direction": direction,
                    "snapshot_ref": p1_body["meta"]["snapshot_ref"],
                })
                assert p2.status_code == 200, p2.get_json()
                p2_rows = p2.get_json()["data"]["rows"]
                assert len(p2_rows) == 5 and len(materialized) == 15
                assert hydrated_ref_sets[-1] == {row["report_ref"] for row in p2_rows}
                assert hydrated_row_counts[-1] == 5 and hydrated_slot_depths[-1] == 1

            combined = p1_rows + p2_rows
            assert {row["report_ref"] for row in combined} == set(created_refs)
            missing_ref_by_sort = {
                "event_time": created_refs[14],
                "completed_quantity": created_refs[13],
                "effective_processing_hours": created_refs[12],
            }
            if sort_field in missing_ref_by_sort:
                assert combined[-1]["report_ref"] == missing_ref_by_sort[sort_field], (sort_field, direction)
            assert all(row["remark"].startswith("长备注-") and row["declared_operator"].startswith("经办人") for row in combined)
            # 与全量导出（走完整 ReportRecord + ReportPage.order）逐条核对排序、缺值置后与备注保真。
            exp = client.get(ANALYTICS + "/export", query_string={
                "topic": "records", "format": "csv", "sort": sort_field, "direction": direction,
                "snapshot_ref": p1_body["meta"]["snapshot_ref"],
            })
            assert exp.status_code == 200
            csv_rows = list(csv.DictReader(io.StringIO(exp.data.decode("utf-8-sig"))))
            assert [row["report_ref"] for row in combined] == [row["报工编号"] for row in csv_rows], (sort_field, direction)
            assert [row["remark"] for row in combined] == [row["备注"] for row in csv_rows], (sort_field, direction)

    # 5. 跨快照并发写入护栏：缓存命中后、页补齐前发生新报工写入 -> 带票 409 snapshot_stale；无票自动重试返回包含新报工的一致页。
    snap_token = client.get(ANALYTICS, query_string={"topic": "records"}).get_json()["meta"]["snapshot_ref"]
    orig_load_page = report_facts.WorkbenchReportFacts.load_page_reports
    injected = {"count": 0}

    def write_before_hydrate(self, report_refs, *, expected_revisions):
        if injected["count"] == 0:
            injected["count"] = 1
            case.command("create", case.task(2, op_ids[0]), case.values(
                1, actual_start="2026-09-09T16:00:00", actual_end="2026-09-09T16:20:00",
                effective_processing_hours=0.25, remark="并发新报工-1", declared_operator="并发员",
            ))
        elif injected["count"] == 2:
            injected["count"] = 3
            case.command("create", case.task(2, op_ids[0]), case.values(
                1, actual_start="2026-09-09T16:30:00", actual_end="2026-09-09T16:50:00",
                effective_processing_hours=0.25, remark="并发新报工-2", declared_operator="并发员",
            ))
        return orig_load_page(self, report_refs, expected_revisions=expected_revisions)

    with monkeypatch.context() as patch:
        patch.setattr(report_facts.WorkbenchReportFacts, "load_page_reports", write_before_hydrate)
        stale_resp = client.get(ANALYTICS, query_string={"topic": "records", "snapshot_ref": snap_token})
    assert stale_resp.status_code == 409 and stale_resp.get_json()["error"]["code"] == "snapshot_stale"

    injected["count"] = 2
    # 先热一次当前最新版本的缓存，再模拟无票请求在缓存命中与页补齐之间发生并发写入。
    assert client.get(ANALYTICS, query_string={"topic": "delivery"}).status_code == 200
    with monkeypatch.context() as patch:
        patch.setattr(report_facts.WorkbenchReportFacts, "load_page_reports", write_before_hydrate)
        fresh_resp = client.get(ANALYTICS, query_string={"topic": "records", "size": "20"})
    assert fresh_resp.status_code == 200, fresh_resp.get_json()
    fresh_data = fresh_resp.get_json()["data"]
    assert fresh_data["page"]["total"] == 17
    assert any(row["remark"] == "并发新报工-2" for row in fresh_data["rows"])


def test_single_operation_dense_records_hydrate_only_visible_page_refs_under_read_slot(ledger_case, monkeypatch):
    """同一工序 14 条有效报工按 size=10 分页：第 1 页仅读 10 条、第 2 页仅读 4 条宽记录，且遵守 PLAN_READ_SLOTS。"""
    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository

    case = ledger_case
    case.conn.execute("UPDATE Batches SET quantity = 20 WHERE batch_id = 'B1'")
    case.conn.commit()
    task = case.task(1, case.op_id)
    for idx in range(14):
        sh, sm = divmod(8 * 60 + idx * 15, 60)
        eh, em = divmod(8 * 60 + idx * 15 + 10, 60)
        case.command("create", task, case.values(
            1,
            actual_start=f"2026-09-09T{sh:02d}:{sm:02d}:00",
            actual_end=f"2026-09-09T{eh:02d}:{em:02d}:00",
            effective_processing_hours=0.15,
            remark=f"单工序报工-{idx:02d}",
            declared_operator="单工序员",
        ))
    client = _client(case, register_report_routes)
    get_read_cache(client.application).clear()
    # 先预热缓存底盘，再隔离验证分页补读严格按 report_ref 主键集合窄读。
    assert client.get(ANALYTICS, query_string={"topic": "delivery"}).status_code == 200

    calls = []
    slot_held = []
    orig_by_refs = WorkbenchExecutionRepository.active_reports_by_refs
    orig_slot = PLAN_READ_SLOTS.slot

    @contextmanager
    def tracked_slot(*args, **kwargs):
        with orig_slot(*args, **kwargs):
            slot_held.append(True)
            try:
                yield
            finally:
                slot_held.pop()

    def tracked_by_refs(repo, report_refs):
        rows = orig_by_refs(repo, report_refs)
        calls.append((set(report_refs), len(rows), len(slot_held)))
        return rows

    with monkeypatch.context() as patch:
        patch.setattr(PLAN_READ_SLOTS, "slot", tracked_slot)
        patch.setattr(WorkbenchExecutionRepository, "active_reports_by_refs", tracked_by_refs)
        patch.setattr(
            WorkbenchExecutionRepository,
            "active_reports",
            lambda *_, **__: pytest.fail("must not read all reports of the operation"),
        )
        p1 = client.get(ANALYTICS, query_string={"topic": "records", "page": "1", "size": "10"})
        assert p1.status_code == 200, p1.get_json()
        p1_body = p1.get_json()
        p1_rows = p1_body["data"]["rows"]
        p2 = client.get(ANALYTICS, query_string={
            "topic": "records", "page": "2", "size": "10", "snapshot_ref": p1_body["meta"]["snapshot_ref"],
        })
        assert p2.status_code == 200, p2.get_json()
        p2_rows = p2.get_json()["data"]["rows"]

    assert len(p1_rows) == 10 and len(p2_rows) == 4
    assert calls == [
        ({row["report_ref"] for row in p1_rows}, 10, 1),
        ({row["report_ref"] for row in p2_rows}, 4, 1),
    ]


def test_overdue_catalog_workspace_isolates_cached_diagnosis_from_caller_mutation(ledger_case, monkeypatch):
    """超期目录公开 DTO 在出口做一次隔离：原地篡改返回行的嵌套 delay_diagnosis/check_targets 不污染缓存快照。"""
    from core.models.workbench_report import ReportPage
    from core.models.workbench_report_catalog import ReportCatalogScope
    from core.services.workbench.report.catalog import CATALOG_COLUMNS, catalog_workspace
    from web.routes.workbench.read_context import DeferredReadSnapshot
    from web.routes.workbench.reports_catalog import OverdueCatalogFactsSnapshot, _cached_catalog_facts

    case = ledger_case
    # 将 B1 交期设为早于计划完工日（2026-09-09），发布正式计划使官方版本交付包含 planned_overdue 诊断与 check_targets。
    case.conn.execute("UPDATE Batches SET due_date = '2026-09-08' WHERE batch_id = 'B1'")
    publish_official_plan(case.conn, 2, [{
        "op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
        "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00",
    }])
    case.conn.commit()

    client = _client(case, register_report_routes)
    cache = get_read_cache(client.application)
    cache.clear()
    project_calls = []
    orig_project = reports_catalog.project_catalog_facts
    monkeypatch.setattr(
        reports_catalog,
        "project_catalog_facts",
        lambda loaded: (project_calls.append(True), orig_project(loaded))[1],
    )

    scope = ReportCatalogScope("overdue")
    page = ReportPage(1, 20, "batch_label", "asc", tuple(key for key, _ in CATALOG_COLUMNS["overdue"]))
    as_of = datetime(2026, 9, 9, 12, 0)
    with client.application.app_context():
        reader = report_facts.WorkbenchReportFacts(case.conn)
        first_facts = _cached_catalog_facts(reader, scope, DeferredReadSnapshot(None))
        first = catalog_workspace(first_facts, page, as_of=as_of)
        assert len(project_calls) == 1
        assert len(first["rows"]) == 1
        diag = first["rows"][0]["delay_diagnosis"]
        assert diag is not None and diag["check_targets"]
        original_target = dict(diag["check_targets"][0])
        original_summary = diag["summary"]

        # 原地篡改公开 DTO 的嵌套对象
        diag["check_targets"][0]["label"] = "MUTATED_TARGET"
        diag["check_targets"].append({"kind": "bogus"})
        diag["summary"] = "MUTATED_SUMMARY"

        # 第二次命中同一缓存快照，返回与快照内层对象均保持原始值不被污染。
        second_facts = _cached_catalog_facts(reader, scope, DeferredReadSnapshot(None))
        second = catalog_workspace(second_facts, page, as_of=as_of)
        assert len(project_calls) == 1
        second_diag = second["rows"][0]["delay_diagnosis"]
        assert second_diag["summary"] == original_summary
        assert len(second_diag["check_targets"]) == 1
        assert second_diag["check_targets"][0] == original_target

        cached_snapshot = next(
            item.payload
            for item in cache._snapshots.values()
            if isinstance(item.payload, OverdueCatalogFactsSnapshot)
        )
        cached_official = next(iter(cached_snapshot.official_by_batch_ref.values()))
        assert cached_official["delay_diagnosis"]["check_targets"][0] == original_target


def test_analytics_caches_50000_valid_reports_and_rejects_50001(ledger_case, monkeypatch):
    """50,000 条合法报工（501 批 × 每批 100 件 × 真实有效设备人员 × 连续不重叠时段，经 append_many 分块写入）
    串行翻第 1/2/5,000 页全部 200 且 100% 复用 K=2 快照槽（project_report_facts 仅 1 次，窄补读 [10, 10, 10]）；
    追加第 50,001 条合法报工后新请求返回 413 query_too_large。"""
    from datetime import timedelta

    from core.infrastructure.transaction import TransactionManager
    from core.models.content import content_text
    from core.models.workbench_command import WorkbenchCommandOutcome
    from data.repositories.workbench_command_repo import WorkbenchCommandRepository
    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository
    from data.repositories.workbench_execution_report_repo import WorkbenchExecutionReportRepository

    case = ledger_case
    batch_count = 501
    with TransactionManager(case.conn).transaction():
        case.conn.executemany(
            "INSERT INTO Batches(batch_id, part_no, quantity) VALUES (?, 'P1', 100)",
            [(f"BULK-{idx:03d}",) for idx in range(batch_count)],
        )
        case.conn.executemany(
            "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_id, op_type_name, source, setup_us, unit_us) "
            "VALUES (?, ?, 1, 'T1', 'Turning', 'internal', 0, 180000000)",
            [(f"BULK_OP_{idx:03d}", f"BULK-{idx:03d}") for idx in range(batch_count)],
        )
    op_ids = [
        row[0]
        for row in case.conn.execute(
            "SELECT id FROM BatchOperations WHERE batch_id LIKE 'BULK-%' ORDER BY id"
        ).fetchall()
    ]
    assert len(op_ids) == batch_count

    plan_base = datetime(2026, 9, 9, 8, 0, 0)
    plan_ref = publish_official_plan(
        case.conn,
        2,
        [
            {
                "op_id": op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": (plan_base + timedelta(minutes=i * 5)).isoformat(timespec="seconds"),
                "end_time": (plan_base + timedelta(minutes=i * 5 + 5)).isoformat(timespec="seconds"),
            }
            for i, op_id in enumerate(op_ids)
        ],
    )
    case.conn.commit()
    op_tasks = [
        (row["operation_ref"], row["task_ref"])
        for row in case.conn.execute(
            "SELECT operation_ref, task_ref FROM Schedule WHERE version = 2 ORDER BY op_id"
        ).fetchall()
    ]
    assert len(op_tasks) == batch_count
    machine_ref = case.ref("machine", "M1")
    operator_ref = case.ref("operator", "O1")
    report_repo = WorkbenchExecutionReportRepository(case.conn)
    report_base = datetime(2026, 5, 1, 0, 0, 0)

    def append_valid_reports(start_idx: int, count: int) -> None:
        chunk_size = 5_000
        for chunk_idx, offset in enumerate(range(0, count, chunk_size)):
            recorded_iso = (plan_base + timedelta(seconds=1 + chunk_idx)).isoformat()
            batch_rows = []
            for idx in range(start_idx + offset, min(start_idx + count, start_idx + offset + chunk_size)):
                op_ref, task_ref = op_tasks[idx // 100]
                actual_start = report_base + timedelta(minutes=idx * 3)
                actual_end = actual_start + timedelta(minutes=3)
                batch_rows.append(
                    {
                        "report_ref": f"{idx + 1:048x}",
                        "report_no": f"BULK-{idx + 1:06d}",
                        "report_no_generated": False,
                        "operation_ref": op_ref,
                        "recorded_against_task_ref": task_ref,
                        "recorded_against_plan_ref": plan_ref,
                        "source": "manual",
                        "recorded_at": recorded_iso,
                        "revision_ref": f"{idx + 1_000_001:048x}",
                        "sequence": 1,
                        "previous_revision_ref": None,
                        "action": "create",
                        "values": {
                            "actual_start": actual_start.isoformat(timespec="seconds"),
                            "actual_end": actual_end.isoformat(timespec="seconds"),
                            "completed_quantity": 1,
                            "effective_processing_hours": 0.05,
                            "actual_machine_ref": machine_ref,
                            "actual_operator_ref": operator_ref,
                            "remark": "",
                        },
                        "reason": "",
                        "local_operator": "批量员",
                        "declared_operator": "批量员",
                        "revision_at": recorded_iso,
                        "temporary_cover": False,
                    }
                )
            req_key = f"bulk-50k-report-chunk-{start_idx:05d}-{offset:05d}"
            with TransactionManager(case.conn).transaction():
                report_repo.append_many(batch_rows, request_key=req_key)
                WorkbenchCommandRepository(case.conn).insert(
                    request_key=req_key,
                    receipt_ref=f"{(start_idx + offset + 1):032x}",
                    action="execution.report.batch",
                    context_ref=plan_ref,
                    input_json=content_text({"count": len(batch_rows)}, json_input=True),
                    outcome=WorkbenchCommandOutcome("committed", {"count": len(batch_rows)}),
                )

    append_valid_reports(0, 50_000)
    client = _client(case, register_report_routes)
    cache = get_read_cache(client.application)
    cache.clear()

    project_calls = []
    hydrated_counts = []
    orig_project = reports_catalog.project_report_facts
    orig_by_refs = WorkbenchExecutionRepository.active_reports_by_refs
    monkeypatch.setattr(
        reports_catalog,
        "project_report_facts",
        lambda loaded: (project_calls.append(True), orig_project(loaded))[1],
    )
    monkeypatch.setattr(
        WorkbenchExecutionRepository,
        "active_reports_by_refs",
        lambda repo, refs: (hydrated_counts.append(len(refs)), orig_by_refs(repo, refs))[1],
    )

    p1 = client.get(ANALYTICS, query_string={"topic": "records", "page": "1", "size": "10"})
    assert p1.status_code == 200, p1.get_json()
    p1_body = p1.get_json()
    assert p1_body["data"]["page"]["total"] == 50_000
    assert p1_body["data"]["page"]["pages"] == 5_000
    assert [row["report_ref"] for row in p1_body["data"]["rows"]] == [f"{i:048x}" for i in range(1, 11)]
    token = p1_body["meta"]["snapshot_ref"]

    for page_num, expected_range in (("2", range(11, 21)), ("5000", range(49991, 50001))):
        resp = client.get(ANALYTICS, query_string={
            "topic": "records", "page": page_num, "size": "10", "snapshot_ref": token,
        })
        assert resp.status_code == 200, resp.get_json()
        body = resp.get_json()
        assert body["data"]["page"]["total"] == 50_000
        assert [row["report_ref"] for row in body["data"]["rows"]] == [f"{i:048x}" for i in expected_range]

    assert len(project_calls) == 1
    assert len(cache._snapshots) == 1 and len(cache._entries) == 0
    assert hydrated_counts == [10, 10, 10]

    # 追加第 50,001 条合法有效报工，超出 MAX_WINDOW_REPORTS = 50,000，新请求返回 413 query_too_large。
    append_valid_reports(50_000, 1)
    too_large = client.get(ANALYTICS, query_string={"topic": "records", "page": "1", "size": "10"})
    assert too_large.status_code == 413
    assert too_large.get_json()["error"]["code"] == "query_too_large"
