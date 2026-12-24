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


def _make_review_client(conn):
    app = Flask("plan-vs-actual-review")
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY="plan-vs-actual-review-test")
    bp = Blueprint("plan_vs_actual_review", __name__)
    register_report_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def _bind_db():
        g.db = conn

    return app.test_client()


@pytest.mark.parametrize("write_only", [False, True])
def test_report_date_limit_and_execution_review_xlsx_canonical_labels(write_only: bool) -> None:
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
    output = export_execution_review_xlsx([row], summary_rows=[["计划编号", "P1"]], write_only=write_only)
    wb = openpyxl.load_workbook(BytesIO(output.read()), data_only=True)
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
    case.plan(2, [case.op_id] + others, end="2026-09-10 00:00:00")
    update_schedule_rows(case.conn, 2, where="op_id = ?", params=(case.op_id,), end_time="2026-09-09T23:59:59.123456")
    case.conn.commit()

    created = case.command("create", case.task(2, others[0]), case.values(5, remark="initial", report_no="000123"))[
        "data"
    ]["rows"][0]
    first_report = case.report_projection(created["report_ref"])
    case.command(
        "correct",
        first_report.report_ref,
        {"original_revision_ref": first_report.revision_ref, "reason": "复核数量", "completed_quantity": 6},
    )

    client, url = _make_review_client(case.conn), "/api/workbench/v1/analytics"
    before_changes = case.conn.total_changes

    # 日期队列筛选 + 只读保证
    dates = {"plan_finish_date_from": "2026-09-09", "plan_finish_date_to": "2026-09-09"}
    dated = client.get(url, query_string=dates)
    assert dated.status_code == 200 and dated.get_json()["data"]["summary"]["operations"] == 1
    assert dated.get_json()["data"]["rows"][0]["planned_end"] == "2026-09-09T23:59:59.123456"

    # 分页、详情一致、快照绑定与越界 404
    page2_resp = client.get(url, query_string={"page": 2, "size": 10})
    assert page2_resp.status_code == 200
    page2 = page2_resp.get_json()
    assert page2["data"]["page"]["total"] == 11 and len(page2["data"]["rows"]) == 1
    token = page2["meta"]["snapshot_ref"]
    op_ref = page2["data"]["rows"][0]["operation_ref"]

    assert client.get(f"{url}/export", query_string={"format": "csv"}).status_code == 400
    assert client.get(f"{url}/operations/{op_ref}").status_code == 400
    detail = client.get(f"{url}/operations/{op_ref}", query_string={"page": 2, "size": 10, "snapshot_ref": token})
    assert detail.status_code == 200 and detail.get_json()["data"]["detail"]["operation"] == page2["data"]["rows"][0]

    excluded = client.get(url, query_string={"query": "no-such-op"}).get_json()
    outside = client.get(
        f"{url}/operations/{op_ref}",
        query_string={"query": "no-such-op", "snapshot_ref": excluded["meta"]["snapshot_ref"]},
    )
    assert outside.status_code == 404 and outside.get_json()["error"]["code"] == "entity_not_found"

    # 更正历史在 records 列表、详情与 CSV 导出保持一致
    records_list = client.get(url, query_string={"topic": "records"})
    assert records_list.status_code == 200
    rec_row = records_list.get_json()["data"]["rows"][0]
    assert (rec_row["revision_count"], rec_row["completed_quantity"]) == (2, 6)

    rec_export = client.get(
        f"{url}/export",
        query_string={
            "topic": "records",
            "format": "csv",
            "snapshot_ref": records_list.get_json()["meta"]["snapshot_ref"],
        },
    )
    assert rec_export.status_code == 200
    csv_rows = list(csv.DictReader(StringIO(rec_export.data.decode("utf-8-sig"))))
    assert len(csv_rows) == 1 and csv_rows[0]["报工单号"] == "'000123"
    assert "复核数量" in csv_rows[0]["完整更正记录"] and "5 → 6" in csv_rows[0]["完整更正记录"]
    assert case.conn.total_changes == before_changes

    # 范围漂移或底层数据变更使旧快照失效（409 snapshot_stale）
    drift = client.get(
        url, query_string={"page": 2, "size": 10, "batch_ref": case.ref("batch", "B1"), "snapshot_ref": token}
    )
    assert drift.status_code == 409 and drift.get_json()["error"]["code"] == "snapshot_stale"
    update_schedule_rows(case.conn, 2, where="op_id = ?", params=(case.op_id,), end_time="2026-09-09T23:59:59.234567")
    case.conn.commit()
    stale = client.get(
        f"{url}/export",
        query_string={**dates, "format": "csv", "snapshot_ref": dated.get_json()["meta"]["snapshot_ref"]},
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
        query_string={"snapshot_ref": official.get_json()["meta"]["snapshot_ref"]},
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
