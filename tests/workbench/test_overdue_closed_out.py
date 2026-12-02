"""超期清单：整批台账完工的批次（含已退出当前正式计划的）按实际完工与交期比，列为实际超期；其余排齐的批次按计划完工
与交期比，列为预计超期；拖期都固定在完工时刻。"""

import csv
import io
from datetime import timedelta

import openpyxl
from flask import Blueprint, Flask, g

from tests.workbench.execution_ledger_support import NOW, publish_official_plan
from tests.workbench.execution_ledger_support import ledger_case as _ledger_case  # noqa: F401
from web.routes.workbench.reports import register_report_routes
from web.runtime_host import install_wall_clock

OVERDUE = "/api/workbench/v1/reports/overdue"


def _client(case, now):
    app = Flask("overdue-closed-out")
    install_wall_clock(app, lambda: now)
    app.config.update(TESTING=True, SECRET_KEY="overdue-closed-out")
    bp = Blueprint("overdue_closed_out", __name__)
    register_report_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def database():
        g.db = case.conn

    return app.test_client()


def _overdue(case, now):
    response = _client(case, now).get(OVERDUE)
    assert response.status_code == 200, response.get_json()
    return {row["batch_label"]: row for row in response.get_json()["data"]["rows"]}


def test_closed_out_batches_use_actual_finish(ledger_case):
    case, conn = ledger_case, ledger_case.conn
    conn.execute("UPDATE Batches SET due_date='2026-09-08' WHERE batch_id='B1'")
    conn.executemany(
        "INSERT INTO Batches(batch_id,part_no,quantity,due_date) VALUES (?,'P1',1,?)",
        (("B3", "2026-09-09"), ("B4", "2026-12-31"), ("B5", "2026-09-01")),
    )
    on_time = case.op("OP3", batch="B3")
    current = case.op("OP4", batch="B4")
    case.op("OP5", batch="B5")
    publish_official_plan(conn, 2, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T09:00:00"},
        {"op_id": on_time, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T09:00:00", "end_time": "2026-09-09T10:00:00"},
    ])
    conn.commit()
    # B1 晚于交期（实际完工 2026-09-09 10:00）、B3 按期（实际完工 2026-09-09 11:00），都按台账整批完工，次日新正式计划不再包含它们。
    case.command("create", case.task(2, case.op_id), case.values(10))
    case.command("create", case.task(2, on_time), case.values(1, actual_start="2026-09-09T10:00:00",
                                                              actual_end="2026-09-09T11:00:00",
                                                              effective_processing_hours=1.0))
    case.plan(3, [current], start="2026-09-10T08:00:00", end="2026-09-10T10:00:00")

    first = _overdue(case, NOW)
    assert sorted(first) == ["B1", "B5"]
    late = first["B1"]
    assert (late["bucket_label"], late["finish_time"], late["delay_hours"]) == ("实际超期", "2026-09-09 10:00:00", 10.0)
    assert first["B5"]["bucket_label"] == "未排程超期"

    later = _overdue(case, NOW + timedelta(days=2))
    assert later["B1"] == late
    assert later["B5"]["delay_hours"] == first["B5"]["delay_hours"] + 48


def test_partially_scheduled_batch_with_deferred_operation_enters_unscheduled_overdue_after_due_date(ledger_case):
    """部分工序已排入当前正式计划、其余工序待料未排的批次，不能用已排前序冒充整批计划完工；
    已过交期时归入未排程超期，未过交期时不进超期清单。"""
    case, conn = ledger_case, ledger_case.conn
    conn.execute("UPDATE Batches SET due_date='2026-12-31' WHERE batch_id='B1'")
    conn.executemany(
        "INSERT INTO Batches(batch_id,part_no,quantity,due_date) VALUES (?,'P1',5,?)",
        (("B_PARTIAL_LATE", "2026-09-08"), ("B_PARTIAL_FUTURE", "2026-12-31")),
    )
    late_op1 = conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_hours,unit_hours) "
        "VALUES ('OP-PL1','B_PARTIAL_LATE',1,'T1','Turning','internal',0,0.2)"
    ).lastrowid
    conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_hours,unit_hours) "
        "VALUES ('OP-PL2','B_PARTIAL_LATE',2,'T1','Turning','internal',0,0.2)"
    )
    future_op1 = conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_hours,unit_hours) "
        "VALUES ('OP-PF1','B_PARTIAL_FUTURE',1,'T1','Turning','internal',0,0.2)"
    ).lastrowid
    conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_hours,unit_hours) "
        "VALUES ('OP-PF2','B_PARTIAL_FUTURE',2,'T1','Turning','internal',0,0.2)"
    )
    publish_official_plan(conn, 2, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
        {"op_id": late_op1, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-08T08:00:00", "end_time": "2026-09-08T09:00:00"},
        {"op_id": future_op1, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-08T09:00:00", "end_time": "2026-09-08T10:00:00"},
    ])
    conn.commit()

    first = _overdue(case, NOW)
    assert sorted(first) == ["B_PARTIAL_LATE"]
    partial = first["B_PARTIAL_LATE"]
    assert (partial["bucket_label"], partial["finish_time"], partial["delay_hours"]) == ("未排程超期", None, 36.0)

    later = _overdue(case, NOW + timedelta(days=2))
    assert later["B_PARTIAL_LATE"]["delay_hours"] == first["B_PARTIAL_LATE"]["delay_hours"] + 48


def test_scheduled_batch_completed_in_ledger_uses_actual_finish_over_stale_plan(ledger_case):
    """仍在当前正式计划内但已按台账整批有效完工的批次，优先按实际完工时刻计算超期，列为实际超期；没有整批完工的按计划
    完工计算，列为预计超期；超期表头使用中性「完工时间」「超期（小时）」。"""
    case, conn = ledger_case, ledger_case.conn
    conn.execute("UPDATE Batches SET due_date='2026-09-08' WHERE batch_id='B1'")
    conn.executemany("INSERT INTO Batches(batch_id,part_no,quantity,due_date) VALUES (?,'P1',1,'2026-09-08')",
                     (("B_EARLY",), ("B_PLANNED",)))
    early_op = case.op("OP_EARLY", batch="B_EARLY")
    planned_op = case.op("OP_PLANNED", batch="B_PLANNED")
    # B1 计划在 9 月 8 日按期完成，但实际 9 月 9 日 10:00 才完工（应按实际报超期 10h）；
    # B_EARLY 计划在 9 月 9 日 12:00 才完（按计划会超期），但实际 9 月 8 日 18:00 已提前完工（应按实际不超期）；
    # B_PLANNED 没有报工，计划 9 月 9 日 14:00 完工（按计划预计超期 14h）。
    publish_official_plan(conn, 2, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-08T08:00:00", "end_time": "2026-09-08T10:00:00"},
        {"op_id": early_op, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T12:00:00"},
        {"op_id": planned_op, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T12:00:00", "end_time": "2026-09-09T14:00:00"},
    ])
    conn.commit()
    case.command("create", case.task(2, case.op_id), case.values(
        10, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=2.0
    ))
    case.command("create", case.task(2, early_op), case.values(
        1, actual_start="2026-09-08T16:00:00", actual_end="2026-09-08T18:00:00", effective_processing_hours=2.0
    ))

    client = _client(case, NOW)
    resp = client.get(OVERDUE)
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]
    col_labels = {col["key"]: col["label"] for col in data["columns"]}
    assert col_labels["finish_time"] == "完工时间"
    assert col_labels["delay_hours"] == "超期（小时）"
    by_batch = {row["batch_label"]: row for row in data["rows"]}
    assert sorted(by_batch) == ["B1", "B_PLANNED"]
    assert [(by_batch[batch]["bucket_label"], by_batch[batch]["finish_time"], by_batch[batch]["delay_hours"])
            for batch in ("B1", "B_PLANNED")] == [("实际超期", "2026-09-09 10:00:00", 10.0),
                                                  ("预计超期", "2026-09-09 14:00:00", 14.0)]

    # CSV 与 XLSX 导出的类别格子与列表同为这两类。
    token = resp.get_json()["meta"]["snapshot_ref"]
    exported = {}
    for format_name in ("csv", "xlsx"):
        response = client.get(OVERDUE + "/export", query_string={"snapshot_ref": token, "format": format_name})
        assert response.status_code == 200, response.get_data(as_text=True)
        exported[format_name] = response.get_data()
    csv_rows = list(csv.reader(io.StringIO(exported["csv"].decode("utf-8-sig"), newline="")))
    assert csv_rows[0][:3] == ["批次", "零件", "风险类别"]
    assert [row[:3:2] for row in csv_rows[1:]] == [["B1", "实际超期"], ["B_PLANNED", "预计超期"]]
    sheet = openpyxl.load_workbook(io.BytesIO(exported["xlsx"]))["超期清单"]
    xlsx_rows = [row[:2] for row in sheet.iter_rows(values_only=True)]
    assert xlsx_rows == [("类别", "批次号"), ("实际超期", "B1"), ("预计超期", "B_PLANNED")]
