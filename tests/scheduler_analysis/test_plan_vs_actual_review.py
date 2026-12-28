"""计划-实际对账核心业务不变量：日期限额、规范导出、快照绑定、更正历史、外协冻结与资源边界。"""

from __future__ import annotations

import csv
from datetime import date, datetime
from io import BytesIO, StringIO

import openpyxl
import pytest
from flask import Blueprint, Flask, g

from core.errors import ValidationError
from core.infrastructure.transaction import TransactionManager
from core.services.report.date_range_limits import ensure_report_date_range_within_limit
from core.services.report.exporters.xlsx import export_execution_review_xlsx
from core.services.workbench.dashboard.execution import evaluate_actual_operation
from core.services.workbench.execution.actual_gantt import (
    ActualGanttService,
    bind_axis_time,
    bind_item_deviations,
)
from core.services.workbench.execution.actual_gantt_export import actual_gantt_csv
from core.services.workbench.execution.actual_gantt_scope import (
    ActualGanttScope,
    AdmittedActualGanttView,
    view_items,
)
from core.services.workbench.execution.ledger import ExecutionLedgerService
from core.shared.local_datetime import datetime_to_us
from tests.workbench.wb_catalog_support import LEDGER_END as END
from tests.workbench.wb_catalog_support import LEDGER_START as START
from tests.workbench.wb_catalog_support import LedgerCase, current_database, publish_official_plan, update_schedule_rows
from web.routes.workbench.reports import register_report_routes
from web.runtime_host import install_wall_clock

EXPECTED_HEADERS = [
    "批次",
    "工序",
    "计划开始",
    "实际开始",
    "开工偏差",
    "计划结束",
    "实际结束",
    "完工偏差",
    "计划资源",
    "实际资源",
    "现场反馈状态",
]


class _ReviewLedgerCase(LedgerCase):
    op_id: int


@pytest.fixture(name="ledger_case")
def _ledger_fixture(tmp_path):
    conn = current_database(tmp_path / "plan-vs-actual-review.sqlite")
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','Turning')")
        conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M1','Lathe')")
        conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T1')")
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O1','Operator')")
        conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M1')")
        conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P1','Part')")
        conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B1','P1',10)")
        case = _ReviewLedgerCase(conn)
        case.op_id = case.op()
    case.plan(1, [case.op_id])
    try:
        yield case
    finally:
        conn.close()


def _make_review_client(conn, *, clock=datetime.now):
    app = Flask("plan-vs-actual-review")
    install_wall_clock(app, clock)
    app.config.update(TESTING=True, SECRET_KEY="plan-vs-actual-review-test")
    bp = Blueprint("plan_vs_actual_review", __name__)
    register_report_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def _bind_db():
        g.db = conn

    return app.test_client()


def test_report_date_limit_and_execution_review_xlsx_canonical_labels() -> None:
    with pytest.raises(ValidationError, match="日期范围不能超过 62 天"):
        ensure_report_date_range_within_limit(date(2026, 1, 1), date(2026, 4, 15))

    row = {
        "batch_id_label": "B1",
        "operation_label": "OP10 / 车削",
        "planned_start_time_label": "2026-05-01 08:00:00",
        "actual_start_time_label": "2026-05-01 08:10:00",
        "start_deviation_label": "晚了 10 分钟",
        "planned_end_time_label": "2026-05-01 09:00:00",
        "actual_end_time_label": "2026-05-01 09:05:00",
        "end_deviation_label": "晚了 5 分钟",
        "planned_resource_label": "一号设备 / 张三",
        "actual_resource_label": "二号设备 / 李四",
        "feedback_status_label": "已完工",
        "planned_resource_export_label": "旧计划资源",
        "actual_resource_export_label": "旧实际资源",
    }
    output = export_execution_review_xlsx([row], summary_rows=[["计划编号", "P1"]])
    try:
        wb = openpyxl.load_workbook(BytesIO(output.read()), data_only=True)
    finally:
        output.close()
    try:
        ws = wb["计划和现场实际"]
        assert [cell.value for cell in ws[1]] == EXPECTED_HEADERS
        assert (ws["I2"].value, ws["J2"].value) == ("一号设备 / 张三", "二号设备 / 李四")
        all_text = "\n".join(
            str(cell.value)
            for sheet in wb.worksheets
            for r in sheet.iter_rows()
            for cell in r
            if cell.value is not None
        )
        assert "旧计划资源" not in all_text and "旧实际资源" not in all_text
    finally:
        wb.close()


def test_analytics_cohort_pagination_snapshot_binding_and_correction_history(ledger_case) -> None:
    case = ledger_case
    others = [case.op(f"R-{idx}", seq=idx) for idx in range(2, 12)]
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Cover Operator')")
    case.conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,skills_declared) VALUES ('O2',1)")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O2','T1')")
    case.plan(2, [case.op_id] + others, end="2026-09-10 00:00:00")
    update_schedule_rows(case.conn, 2, where="op_id = ?", params=(case.op_id,), end_time="2026-09-09T23:59:59.123456")
    case.conn.commit()

    created = case.command(
        "create",
        case.task(2, others[0]),
        case.values(
            5,
            actual_operator_ref=case.ref("operator", "O2"),
            temporary_cover=True,
            remark="000123",
            declared_operator="",
        ),
    )["data"]["rows"][0]
    first_report = case.report_projection(created["report_ref"])
    case.command(
        "correct",
        first_report.report_ref,
        {
            "original_revision_ref": first_report.revision_ref,
            "reason": "复核数量并改回授权人员",
            "completed_quantity": 6,
            "actual_operator_ref": case.ref("operator", "O1"),
            "declared_operator": "复核经办人",
        },
    )

    client, url = _make_review_client(case.conn), "/api/workbench/v1/analytics"
    before_changes = case.conn.total_changes

    # 日期队列筛选 + 只读保证
    dates = {"plan_finish_date_from": "2026-09-09", "plan_finish_date_to": "2026-09-09"}
    dated = client.get(url, query_string=dates)
    assert dated.status_code == 200 and dated.get_json()["data"]["summary"]["operations"] == 1
    assert dated.get_json()["data"]["rows"][0]["planned_end"] == "2026-09-09T23:59:59.123456"

    # 分页、详情一致、版本戳校验与越界 404
    page2_resp = client.get(url, query_string={"page": 2, "size": 10})
    assert page2_resp.status_code == 200
    page2 = page2_resp.get_json()
    assert page2["data"]["page"]["total"] == 11 and len(page2["data"]["rows"]) == 1
    page2_basis = {"as_of": page2["meta"]["as_of"], "source_stamp": page2["meta"]["source_stamp"]}
    op_ref = page2["data"]["rows"][0]["operation_ref"]

    assert client.get(f"{url}/export", query_string={"format": "csv"}).status_code == 400
    assert client.get(f"{url}/operations/{op_ref}").status_code == 400
    detail = client.get(f"{url}/operations/{op_ref}", query_string={"page": 2, "size": 10, **page2_basis})
    assert detail.status_code == 200 and detail.get_json()["data"]["detail"]["operation"] == page2["data"]["rows"][0]

    excluded = client.get(url, query_string={"query": "no-such-op"}).get_json()
    outside = client.get(
        f"{url}/operations/{op_ref}",
        query_string={
            "query": "no-such-op",
            "as_of": excluded["meta"]["as_of"],
            "source_stamp": excluded["meta"]["source_stamp"],
        },
    )
    assert outside.status_code == 404 and outside.get_json()["error"]["code"] == "entity_not_found"

    # 更正历史在 records 列表、详情与 CSV/XLSX 导出保持一致，顶层记录人/经办人保留首次登记归属（空串导出为“未填写”）
    records_list = client.get(url, query_string={"topic": "records"})
    assert records_list.status_code == 200
    rec_row = records_list.get_json()["data"]["rows"][0]
    assert (rec_row["revision_count"], rec_row["completed_quantity"]) == (2, 6)
    assert (rec_row["local_operator"], rec_row["declared_operator"]) == ("local-os-user", "")

    rec_snap = {
        "as_of": records_list.get_json()["meta"]["as_of"],
        "source_stamp": records_list.get_json()["meta"]["source_stamp"],
    }
    rec_export = client.get(
        f"{url}/export",
        query_string={"topic": "records", "format": "csv", **rec_snap},
    )
    assert rec_export.status_code == 200
    csv_rows = list(csv.DictReader(StringIO(rec_export.data.decode("utf-8-sig"))))
    assert len(csv_rows) == 1
    assert csv_rows[0]["备注"] == "'000123"
    assert (csv_rows[0]["记录人"], csv_rows[0]["经办人"]) == ("local-os-user", "未填写")
    for expected_piece in (
        "复核数量并改回授权人员",
        "5 → 6",
        "经办人：未填写",
        "复核经办人",
        "临时顶班：是",
        "临时顶班：是 → 否",
    ):
        assert expected_piece in csv_rows[0]["完整更正记录"]

    rec_xlsx = client.get(
        f"{url}/export",
        query_string={"topic": "records", "format": "xlsx", **rec_snap},
    )
    assert rec_xlsx.status_code == 200
    rwb = openpyxl.load_workbook(BytesIO(rec_xlsx.data), read_only=True, data_only=True)
    try:
        rrows = [list(r) for r in rwb["范围全部结果"].iter_rows(values_only=True)]
    finally:
        rwb.close()
    rh = rrows[0]
    xrow = dict(zip(rh, rrows[1]))
    assert (xrow["记录人"], xrow["经办人"]) == ("local-os-user", "未填写")
    for expected_piece in ("经办人：未填写", "复核经办人", "临时顶班：是", "临时顶班：是 → 否"):
        assert expected_piece in xrow["完整更正记录"]
    assert case.conn.total_changes == before_changes

    # 底层数据变更使旧版本戳失效（409 snapshot_stale）
    case.plan(3, [case.op_id] + others, end="2026-09-10 00:00:00")
    stale = client.get(
        f"{url}/export",
        query_string={
            **dates,
            "format": "csv",
            "as_of": dated.get_json()["meta"]["as_of"],
            "source_stamp": dated.get_json()["meta"]["source_stamp"],
        },
    )
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"


def test_external_frozen_supplier_unassigned_literal_none_and_padded_name_boundaries(ledger_case) -> None:
    case = ledger_case
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('None','Literal None Machine')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('None','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('None','Literal None Operator')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('None','None')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name,default_ext_us) VALUES ('S1','电镀一厂',172800000000)")
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',10), ('B3','P1',10)")

    unassigned_op = case.op("OP-UNASSIGNED", batch="B2", seq=1)
    pad_op = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
        "VALUES ('OP-PAD','B2',2,'T1',' A ','internal',1800000000,900000000)"
    ).lastrowid
    ext_supplied = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_name,source,supplier_id,ext_us) "
        "VALUES ('OP-EXT-S','B3',1,'电镀','external','S1',172800000000)"
    ).lastrowid
    ext_unsupplied = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_name,source,supplier_id,ext_us) "
        "VALUES ('OP-EXT-N','B3',2,'电镀','external',NULL,172800000000)"
    ).lastrowid

    publish_official_plan(
        case.conn,
        2,
        [
            {"op_id": case.op_id, "machine_id": "None", "operator_id": "None", "start_time": START, "end_time": END},
            {"op_id": unassigned_op, "machine_id": None, "operator_id": None, "start_time": START, "end_time": END},
            {
                "op_id": pad_op,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": END,
                "end_time": "2026-09-09T11:00:00",
            },
            {"op_id": ext_supplied, "machine_id": None, "operator_id": None, "start_time": START, "end_time": END},
            {"op_id": ext_unsupplied, "machine_id": None, "operator_id": None, "start_time": START, "end_time": END},
        ],
    )
    # 正式计划发布后改名供应商：复盘各出口必须保持发布时冻结旧名。
    case.conn.execute("UPDATE Suppliers SET name='电镀一厂新名' WHERE supplier_id='S1'")
    case.conn.commit()

    case.command(
        "create",
        case.task(2, case.op_id),
        case.values(
            10, actual_machine_ref=case.ref("machine", "None"), actual_operator_ref=case.ref("operator", "None")
        ),
    )
    case.command("create", case.task(2, ext_supplied), case.external_values(10))
    case.command(
        "create",
        case.task(2, ext_unsupplied),
        case.external_values(10, actual_start=END, actual_end="2026-09-09T11:00:00"),
    )

    client, url = _make_review_client(case.conn), "/api/workbench/v1/analytics"
    delivery = client.get(url).get_json()["data"]
    assert (delivery["summary"]["operations"], delivery["summary"]["production_reports"]) == (5, 3)
    assert (delivery["summary"]["effective_processing_hours"], delivery["summary"]["unknown_hour_events"]) == (1.5, 0)
    by_label = {row["operation_label"]: row for row in delivery["rows"]}
    assert by_label["OP1 / Turning"]["machine_label"] == "None · Literal None Machine"
    assert by_label["OP-UNASSIGNED / Turning"]["machine_label"] == "未填写"
    assert "OP-PAD /  A " in by_label
    assert (by_label["OP-EXT-S / 电镀"]["supplier_label"], by_label["OP-EXT-S / 电镀"]["actual_machine_label"]) == (
        "电镀一厂",
        "不适用",
    )
    assert (by_label["OP-EXT-N / 电镀"]["supplier_label"], by_label["OP-EXT-N / 电镀"]["actual_operator_label"]) == (
        None,
        "不适用",
    )

    unassigned_only = client.get(
        url, query_string={"resource_type": "machine", "resource_ref": "unassigned"}
    ).get_json()["data"]
    assert [row["operation_label"] for row in unassigned_only["rows"]] == ["OP-UNASSIGNED / Turning"]

    machines_rows = client.get(url, query_string={"topic": "machines"}).get_json()["data"]["rows"]
    assert [(r["resource_label"], r["production_reports"]) for r in machines_rows] == [
        ("None · Literal None Machine", 1)
    ]

    official = client.get("/api/workbench/v1/reports/official-review")
    assert official.status_code == 200
    reviewed = client.get(
        "/api/workbench/v1/reports/official-review/export",
        query_string={
            "as_of": official.get_json()["meta"]["as_of"],
            "source_stamp": official.get_json()["meta"]["source_stamp"],
        },
    )
    assert reviewed.status_code == 200
    wb = openpyxl.load_workbook(BytesIO(reviewed.data), data_only=True)
    try:
        ws = wb["计划和现场实际"]
        headers = [cell.value for cell in ws[1]]
        idx_op, idx_plan, idx_act = headers.index("工序"), headers.index("计划资源"), headers.index("实际资源")
        exported = {r[idx_op]: (r[idx_plan], r[idx_act]) for r in ws.iter_rows(min_row=2, values_only=True)}
    finally:
        wb.close()
    assert exported["OP1 / Turning"] == (
        "None · Literal None Machine / None · Literal None Operator",
        "None · Literal None Machine / None · Literal None Operator",
    )
    assert exported["OP-UNASSIGNED / Turning"] == ("未安排计划资源", "未填写 / 未填写")
    assert exported["OP-EXT-S / 电镀"] == ("外协供应商：电镀一厂", "不适用")
    assert exported["OP-EXT-N / 电镀"] == ("未指定外协供应商", "不适用")
    assert "OP-PAD /  A " in exported


def test_raw_microsecond_deviation_thresholds_and_export_labels(ledger_case) -> None:
    """M01：4 完工样本（600.00s/600.24s/600.72s/601.20s）+ 1 未结锁原始微秒判定、中位数 10.01/P90 10.02、排序与导出行序。"""
    case = ledger_case
    case.conn.execute(
        "INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',10),('B3','P1',10),('B4','P1',10),('B5','P1',10)"
    )
    specs = [
        (case.op_id, "2026-09-09T09:59:59.760000", 10, "2026-09-09T08:00:30", "2026-09-09T10:10:00"),
        (case.op("OP-600", batch="B2", seq=1), "2026-09-09T10:00:00", 10, START, "2026-09-09T10:10:00"),
        (case.op("OP-672", batch="B4", seq=1), "2026-09-09T09:59:59.280000", 10, START, "2026-09-09T10:10:00"),
        (case.op("OP-612", batch="B5", seq=1), "2026-09-09T09:59:58.800000", 10, START, "2026-09-09T10:10:00"),
        (case.op("OP-OPEN", batch="B3", seq=1), "2026-09-09T09:59:59.760000", 5, START, None),
    ]
    plan_ref = publish_official_plan(
        case.conn,
        2,
        [
            {"op_id": oid, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": end_iso}
            for oid, end_iso, _, _, _ in specs
        ],
    )
    case.conn.commit()
    for oid, _, qty, a_start, a_end in specs:
        case.command("create", case.task(2, oid), case.values(qty, actual_start=a_start, actual_end=a_end))

    as_of = datetime(2026, 9, 9, 10, 10, 0)
    client = _make_review_client(case.conn, clock=lambda: as_of)
    expected_order = ["OP-600 / Turning", "OP1 / Turning", "OP-672 / Turning", "OP-612 / Turning", "OP-OPEN / Turning"]
    sort_params = {"sort": "finish_deviation_minutes", "direction": "asc"}

    analytics = client.get("/api/workbench/v1/analytics", query_string=sort_params).get_json()["data"]
    rows = analytics["rows"]
    assert [r["operation_label"] for r in rows] == expected_order
    assert (rows[0]["finish_deviation_minutes"], rows[0]["finish_late"]) == (10.0, False)
    assert (rows[1]["finish_deviation_minutes"], rows[1]["finish_late"]) == (10.0, True)
    summary = analytics["summary"]
    assert (
        summary["finish_sample"],
        summary["finish_late"],
        summary["due_on_time"],
        summary["late_open"],
        summary["median_finish_minutes"],
        summary["p90_finish_minutes"],
    ) == (4, 3, 1, 1, 10.01, 10.02)
    finish_buckets = {item["label"]: item["count"] for item in analytics["charts"]["finish"]}
    assert (finish_buckets["按时（偏差不超过 10 分钟）"], finish_buckets["晚完工超过 10 分钟"]) == (1, 3)
    aging_buckets = {item["label"]: item["count"] for item in analytics["charts"]["aging"]}
    assert aging_buckets["超过 10 分钟到 1 小时"] == 1

    # 正式执行复盘导出：完整升序行序（未结末位）+ 30s 开工偏差“晚开工 0.5 分钟”
    official = client.get("/api/workbench/v1/reports/official-review", query_string=sort_params)
    reviewed = client.get(
        "/api/workbench/v1/reports/official-review/export",
        query_string={
            **sort_params,
            "as_of": official.get_json()["meta"]["as_of"],
            "source_stamp": official.get_json()["meta"]["source_stamp"],
        },
    )
    assert reviewed.status_code == 200
    wb = openpyxl.load_workbook(BytesIO(reviewed.data), data_only=True)
    try:
        ws = wb["计划和现场实际"]
        headers = [cell.value for cell in ws[1]]
        idx_op, idx_sd, idx_ed = headers.index("工序"), headers.index("开工偏差"), headers.index("完工偏差")
        data_rows = list(ws.iter_rows(min_row=2, values_only=True))
    finally:
        wb.close()
    assert [r[idx_op] for r in data_rows] == expected_order
    labels = {r[idx_op]: (r[idx_sd], r[idx_ed]) for r in data_rows}
    assert labels["OP1 / Turning"] == ("晚开工 0.5 分钟", "晚完成 10 分钟")
    assert labels["OP-600 / Turning"] == ("按计划开工", "晚完成 10 分钟")

    # 实际甘特与值班台同用原始微秒判定（4 样本均值 10.01 != 10.00，未结 600.24s -> late_open=True）
    svc = ActualGanttService(case.conn)
    with svc.read_snapshot() as gantt_scope:
        ws_data, plan_end_us = svc.workspace(
            gantt_scope, ActualGanttScope(plan_ref=plan_ref), include_gantt_graph=False
        )
    assert all("end_us" not in item["task"] for item in ws_data["items"])
    bind_axis_time(ws_data, as_of.isoformat(), plan_end_us_by_ref=plan_end_us)
    by_code = {item["task"]["operation_ref"]: item["deviation"] for item in ws_data["items"]}
    refs = dict(case.conn.execute("SELECT op_id, operation_ref FROM Schedule WHERE version=2").fetchall())
    op1_ref, op600_ref, op_open_ref = refs[specs[0][0]], refs[specs[1][0]], refs[specs[4][0]]
    assert by_code[op1_ref]["finish_late"] is True and by_code[op600_ref]["finish_late"] is False
    assert by_code[op_open_ref]["late_open"] is True
    assert ws_data["execution_summary"]["known_finish_count"] == 4
    assert ws_data["execution_summary"]["average_finish_deviation_minutes"] == 10.01

    ledger = ExecutionLedgerService(case.conn)
    with ledger.read_snapshot() as lscope:
        exec_facts = ledger.load(lscope, [op1_ref, op600_ref], include_history=False)
    start_us = datetime_to_us(datetime.fromisoformat(START))
    a1 = evaluate_actual_operation(
        exec_facts,
        as_of,
        operation_ref=op1_ref,
        source="internal",
        start_us=start_us,
        end_us=datetime_to_us(datetime.fromisoformat(specs[0][1])),
        basis_unit_us=0,
        basis_quantity=10,
    )
    a2 = evaluate_actual_operation(
        exec_facts,
        as_of,
        operation_ref=op600_ref,
        source="internal",
        start_us=start_us,
        end_us=datetime_to_us(datetime.fromisoformat(specs[1][1])),
        basis_unit_us=0,
        basis_quantity=10,
    )
    assert "finish_late" in a1.risk_codes and "finish_late" not in a2.risk_codes


def _run_web_and_csv(
    svc: ActualGanttService,
    as_of: datetime,
    scope: ActualGanttScope,
    query: str,
    *,
    late: str = "all",
):
    with svc.read_snapshot() as gantt_scope:
        ws_data, ws_ends = svc.workspace(gantt_scope, scope, include_gantt_graph=False)
        exp_data, exp_ends = svc.export_workspace(gantt_scope, scope, include_plan_ends=(late != "all"))
    bind_axis_time(ws_data, as_of.isoformat(), plan_end_us_by_ref=ws_ends)
    if exp_ends is not None:
        bind_item_deviations(exp_data, as_of.isoformat(), plan_end_us_by_ref=exp_ends)
    view = AdmittedActualGanttView(query=query, late=late, selected_task_ref=None)
    ws_dir = {row["ref"]: row for row in ws_data["resources"]}
    ws_batches = [item["task"]["batch_id"] for item in view_items(ws_data, view, ws_dir)]
    stream, row_count, op_count = actual_gantt_csv(exp_data, as_of.isoformat(), view)
    try:
        csv_rows = list(csv.DictReader(StringIO(stream.read().decode("utf-8-sig"))))
    finally:
        stream.close()
    assert op_count == len(ws_batches)
    assert [row["批次"] for row in csv_rows] == ws_batches
    assert row_count == len(csv_rows)
    return ws_batches, csv_rows


def test_actual_gantt_cross_version_rename_homonyms_and_o2_web_csv_parity(ledger_case) -> None:
    """R1-A03：真实跨版互不包含新旧名、同名异码、换机换人按 O2 筛选时网页与 CSV 搜索/展示 100% 一致。"""
    case = ledger_case
    case.conn.execute("UPDATE Machines SET name='旧车床甲' WHERE machine_id='M1'")
    case.conn.execute("UPDATE Operators SET name='旧王工' WHERE operator_id='O1'")
    case.conn.execute(
        "INSERT INTO Machines(machine_id,name) VALUES ('CS-MACHINE-01','重名同款车床K55'),('CS-MACHINE-02','重名同款车床K55')"
    )
    case.conn.execute(
        "INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('CS-MACHINE-01','T1'),('CS-MACHINE-02','T1')"
    )
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','顶班赵工')")
    case.conn.execute(
        "INSERT INTO OperatorMachine(operator_id,machine_id) VALUES "
        "('O1','CS-MACHINE-01'),('O1','CS-MACHINE-02'),('O2','M1'),('O2','CS-MACHINE-01'),('O2','CS-MACHINE-02')"
    )
    case.conn.execute(
        "INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',10),('B3','P1',10),('B4','P1',10)"
    )
    op_v2 = case.op_id
    op_v3 = case.op("OP-V3", batch="B2", seq=1)
    op_h1 = case.op("OP-H1", batch="B3", seq=1)
    op_h2 = case.op("OP-H2", batch="B4", seq=1)
    publish_official_plan(
        case.conn,
        2,
        [
            {"op_id": op_v2, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": END},
            {"op_id": op_h1, "machine_id": "CS-MACHINE-01", "operator_id": "O1", "start_time": START, "end_time": END},
            {"op_id": op_h2, "machine_id": "CS-MACHINE-02", "operator_id": "O1", "start_time": START, "end_time": END},
        ],
    )
    case.conn.commit()

    # op_v2 在 v2 上换机换人报工完工（实际用 CS-MACHINE-02 / O2）
    case.command(
        "create",
        case.task(2, op_v2),
        case.values(
            10,
            actual_start=START,
            actual_end="2026-09-09T10:20:00",
            actual_machine_ref=case.ref("machine", "CS-MACHINE-02"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )

    # 发布 v3 前将 M1、O1 改为互不包含的新名；v3 中 op_v2 为执行种子（计划基准保持 v2 旧名），op_v3 为新版计划（用新名）
    case.conn.execute("UPDATE Machines SET name='新车床乙' WHERE machine_id='M1'")
    case.conn.execute("UPDATE Operators SET name='新李工' WHERE operator_id='O1'")
    plan_v3_ref = publish_official_plan(
        case.conn,
        3,
        [
            {
                "op_id": op_v2,
                "machine_id": "CS-MACHINE-02",
                "operator_id": "O2",
                "start_time": START,
                "end_time": "2026-09-09T10:20:00",
                "basis_kind": "execution_seed",
            },
            {
                "op_id": op_v3,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T10:00:00",
                "end_time": "2026-09-09T11:00:00",
            },
            {
                "op_id": op_h1,
                "machine_id": "CS-MACHINE-01",
                "operator_id": "O1",
                "start_time": "2026-09-09T10:00:00",
                "end_time": "2026-09-09T11:00:00",
            },
            {
                "op_id": op_h2,
                "machine_id": "CS-MACHINE-02",
                "operator_id": "O1",
                "start_time": "2026-09-09T10:00:00",
                "end_time": "2026-09-09T11:00:00",
            },
        ],
    )
    case.conn.commit()
    # op_v3 报工在 M1（新车床乙）/ O2（顶班赵工）上，令 M1 以 v3 冻结新名进入实际目录
    case.command(
        "create",
        case.task(3, op_v3),
        case.values(
            5,
            actual_start="2026-09-09T10:00:00",
            actual_end="2026-09-09T10:30:00",
            effective_processing_hours=0.5,
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )

    as_of = datetime(2026, 9, 9, 12, 0, 0)
    svc = ActualGanttService(case.conn)
    o2_ref = case.ref("operator", "O2")

    full_scope = ActualGanttScope(plan_ref=plan_v3_ref)
    # 1) 互不包含新旧名精确各中 1 行，严禁跨版计划双拼导致串行
    batches_old_m, rows_old_m = _run_web_and_csv(svc, as_of, full_scope, "旧车床甲")
    assert batches_old_m == ["B1"]
    assert (
        rows_old_m[0]["计划设备"],
        rows_old_m[0]["计划人员"],
        rows_old_m[0]["实际设备"],
        rows_old_m[0]["实际人员"],
    ) == ("M1 · 旧车床甲", "O1 · 旧王工", "CS-MACHINE-02 · 重名同款车床K55", "O2 · 顶班赵工")

    batches_new_m, rows_new_m = _run_web_and_csv(svc, as_of, full_scope, "新车床乙")
    assert batches_new_m == ["B2"]
    assert (
        rows_new_m[0]["计划设备"],
        rows_new_m[0]["计划人员"],
        rows_new_m[0]["实际设备"],
        rows_new_m[0]["实际人员"],
    ) == ("M1 · 新车床乙", "O1 · 新李工", "M1 · 新车床乙", "O2 · 顶班赵工")

    assert _run_web_and_csv(svc, as_of, full_scope, "旧王工")[0] == ["B1"]
    assert sorted(_run_web_and_csv(svc, as_of, full_scope, "新李工")[0]) == ["B2", "B3", "B4"]

    # 2) 同名异码按业务编码精确区分并带编码输出
    batches_h1, rows_h1 = _run_web_and_csv(svc, as_of, full_scope, "CS-MACHINE-01")
    assert batches_h1 == ["B3"] and rows_h1[0]["计划设备"] == "CS-MACHINE-01 · 重名同款车床K55"
    batches_h2, rows_h2 = _run_web_and_csv(svc, as_of, full_scope, "CS-MACHINE-02")
    assert sorted(batches_h2) == ["B1", "B4"]
    by_b = {r["批次"]: r for r in rows_h2}
    assert by_b["B4"]["计划设备"] == "CS-MACHINE-02 · 重名同款车床K55"
    assert (by_b["B1"]["计划设备"], by_b["B1"]["实际设备"]) == ("M1 · 旧车床甲", "CS-MACHINE-02 · 重名同款车床K55")

    # 3) 按实际人员 O2 筛选：全量及各搜索词下网页与 CSV 100% 一致（含 finishLate 必传 plan_end_us_by_ref 偏差路径）
    o2_scope = ActualGanttScope(plan_ref=plan_v3_ref, resource_type="operator", resource_ref=o2_ref)
    for query, expected_batches in (
        ("", ["B1", "B2"]),
        ("旧车床甲", ["B1"]),
        ("新车床乙", ["B2"]),
        ("旧王工", ["B1"]),
        ("新李工", ["B2"]),
        ("CS-MACHINE-02", ["B1"]),
    ):
        got_batches, _ = _run_web_and_csv(svc, as_of, o2_scope, query)
        assert sorted(got_batches) == expected_batches
    late_batches, late_rows = _run_web_and_csv(svc, as_of, o2_scope, "旧车床甲", late="finishLate")
    assert late_batches == ["B1"] and late_rows[0]["计划设备"] == "M1 · 旧车床甲"


def test_actual_gantt_o2_scope_kills_legacy_resource_merge_without_v3_m1_plan(ledger_case) -> None:
    """R2-N05：v3 整版无 M1 计划工序时，B2 报工使用改名后的 M1 在 O2 范围内必须按新版实际目录名检索，击杀旧版跨表合并串名。"""
    case = ledger_case
    case.conn.execute("UPDATE Machines SET name='旧车床甲' WHERE machine_id='M1'")
    case.conn.execute("UPDATE Operators SET name='旧王工' WHERE operator_id='O1'")
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','二号车床')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','顶班赵工')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2'),('O2','M1'),('O2','M2')")
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',10)")
    op_v2 = case.op_id
    op_v3 = case.op("OP-V3", batch="B2", seq=1)
    publish_official_plan(
        case.conn,
        2,
        [{"op_id": op_v2, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": END}],
    )
    case.conn.commit()

    # B1 在 v2 上报工完工实际用 M2 / O1（10:20 完工）
    case.command(
        "create",
        case.task(2, op_v2),
        case.values(
            10,
            actual_start=START,
            actual_end="2026-09-09T10:20:00",
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )

    # M1 改名后发布 v3：B1 为 M2 / O1 执行种子，B2 计划在 M2 / O2，整版计划无任何 M1 计划工序
    case.conn.execute("UPDATE Machines SET name='新车床乙' WHERE machine_id='M1'")
    plan_v3_ref = publish_official_plan(
        case.conn,
        3,
        [
            {
                "op_id": op_v2,
                "machine_id": "M2",
                "operator_id": "O1",
                "start_time": START,
                "end_time": "2026-09-09T10:20:00",
                "basis_kind": "execution_seed",
            },
            {
                "op_id": op_v3,
                "machine_id": "M2",
                "operator_id": "O2",
                "start_time": "2026-09-09T10:30:00",
                "end_time": "2026-09-09T11:30:00",
            },
        ],
    )
    case.conn.commit()

    # B2 在 v3 上报工实际用 M1（新车床乙）/ O2
    case.command(
        "create",
        case.task(3, op_v3),
        case.values(
            5,
            actual_start="2026-09-09T10:30:00",
            actual_end="2026-09-09T11:00:00",
            effective_processing_hours=0.5,
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )

    as_of = datetime(2026, 9, 9, 12, 0, 0)
    svc = ActualGanttService(case.conn)
    o2_scope = ActualGanttScope(plan_ref=plan_v3_ref, resource_type="operator", resource_ref=case.ref("operator", "O2"))

    assert _run_web_and_csv(svc, as_of, o2_scope, "")[0] == ["B2"]
    assert _run_web_and_csv(svc, as_of, o2_scope, "旧车床甲") == ([], [])
    new_batches, new_rows = _run_web_and_csv(svc, as_of, o2_scope, "新车床乙")
    assert new_batches == ["B2"]
    assert new_rows[0]["实际设备"] == "M1 · 新车床乙"
