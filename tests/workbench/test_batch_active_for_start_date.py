"""排产批次范围按排产开始日期剔除已结案批次：整批台账完工且最晚实际完工不晚于开始日期 0 点的批次不进「全部可选」；
完工晚于这一刻、仍在当前正式计划里的批次还没结案，照常列入，免得当天重排漏掉仍受正式范围保护的批次。"""

from datetime import datetime

import pytest
from flask import Blueprint, Flask, g

from core.models.workbench_batch_query import batch_scope
from core.services.workbench.batch.queries import WorkbenchBatchQueryService
from tests.workbench.batch_support import BASE
from tests.workbench.execution_ledger_support import NOW, LedgerCase, current_database, publish_official_plan
from web.routes.workbench.batches import register_batch_routes
from web.runtime_host import install_wall_clock

# 与「执行排产」批次选择器默认一样：只看未开工、加工中，已完成批次交给开始日期规则判断。
DEFAULT_STATUS = {"status": ["pending", "processing"]}


@pytest.fixture(name="ledger_case")
def timed_batch_case(tmp_path):
    """发布 v1 前即按 10 * 0.2 = 2h 建好 B1 工序定额，不事后裸 SQL 改 BatchOperations。"""
    conn = current_database(tmp_path / "batch-active-start-date.sqlite")
    conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','Turning')")
    conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M1','Lathe')")
    conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T1')")
    conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O1','Operator')")
    conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M1')")
    conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P1','Part')")
    conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B1','P1',10)")
    case = LedgerCase(conn)
    case.op_id = conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
        "VALUES ('OP1','B1',1,'T1','Turning','internal',0,720000000)"
    ).lastrowid
    case.plan(1, [case.op_id], start="2026-09-09T08:00:00", end="2026-09-09T10:00:00")
    yield case
    conn.close()


def _closeout_case(case):
    """B1 于 09-09 10:00 整批完工、B2 于 09-10 10:00 整批完工，二者都在当前正式计划 v3；B3 未开工也在 v3；
    B4 于 09-08 10:00 整批完工后在 09-09 起的 v3 合法结案退出。"""
    conn = case.conn
    conn.executemany("INSERT INTO Batches(batch_id,part_no,quantity) VALUES (?,'P1',10)", (("B2",), ("B3",), ("B4",)))
    ops = {"B1": case.op_id}
    for batch in ("B2", "B3", "B4"):
        ops[batch] = conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
            "VALUES (?,?,1,'T1','Turning','internal',0,720000000)",
            ("OP" + batch[1:], batch),
        ).lastrowid
    publish_official_plan(conn, 2, [
        {"op_id": ops["B4"], "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-08T08:00:00", "end_time": "2026-09-08T10:00:00"},
        {"op_id": ops["B1"], "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
        {"op_id": ops["B2"], "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T12:00:00"},
        {"op_id": ops["B3"], "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T13:00:00", "end_time": "2026-09-09T15:00:00"},
    ], adopted_at="2026-09-08T07:00:00")
    conn.commit()
    case.command("create", case.task(2, ops["B4"]), case.values(10, actual_start="2026-09-08T08:00:00",
                                                                actual_end="2026-09-08T10:00:00"))
    publish_official_plan(conn, 3, [
        {"op_id": ops["B1"], "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
        {"op_id": ops["B2"], "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T12:00:00"},
        {"op_id": ops["B3"], "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T13:00:00", "end_time": "2026-09-09T15:00:00"},
    ], adopted_at="2026-09-09T07:00:00")
    conn.commit()
    case.command("create", case.task(3, ops["B1"]), case.values(10))
    case.command("create", case.task(3, ops["B2"]), case.values(10, actual_start="2026-09-10T08:00:00",
                                                                actual_end="2026-09-10T10:00:00"))
    return {batch: case.ref("batch", batch) for batch in ops}


def _selected(case, refs, **scope):
    reader = WorkbenchBatchQueryService(case.conn, as_of=NOW)
    query = batch_scope({"size": 100, **scope})
    selection, _ = reader.read_selection(query)
    page, _ = reader.read_page(query)
    by_ref = {ref: batch for batch, ref in refs.items()}
    chosen = sorted(by_ref[ref] for ref in selection["refs"])
    # 列表分页与全选走同一个阶段一筛选：两条读取口径一致。
    assert sorted(by_ref[row["ref"]] for row in page["entities"]) == chosen
    return chosen


@pytest.mark.parametrize(
    ("start_date", "expected"),
    [
        # 起点 09-10 0 点：B1、B4 完工都不晚于起点，已结案；B2 当天 9 点才完工、仍在 v3，照常列入。
        ("2026-09-10", ["B2", "B3"]),
        # 起点 09-09 0 点：B1 完工晚于起点、仍在 v3，照常列入；B4 已退出当前正式计划，不再列入。
        ("2026-09-09", ["B1", "B2", "B3"]),
    ],
)
def test_default_scope_drops_closed_out_batches_and_keeps_unclosed_completed_ones(ledger_case, start_date, expected):
    refs = _closeout_case(ledger_case)
    assert _selected(ledger_case, refs, column_filters=DEFAULT_STATUS, active_for_start_date=start_date) == expected
    # 「仅齐套」与「全部可选」共用这份默认范围，齐套条件之外的结案判断不变。
    ledger_case.conn.execute("UPDATE Batches SET ready_status='yes'")
    ledger_case.conn.commit()
    assert _selected(ledger_case, refs, column_filters=DEFAULT_STATUS, active_for_start_date=start_date,
                     ready_status="yes") == expected


def test_start_date_rule_only_adds_to_a_status_filter_without_completed(ledger_case):
    refs = _closeout_case(ledger_case)
    assert _selected(ledger_case, refs, column_filters=DEFAULT_STATUS) == ["B3"]
    every = {"status": ["pending", "processing", "completed"]}
    assert _selected(ledger_case, refs, column_filters=every, active_for_start_date="2026-09-10") == ["B1", "B2", "B3", "B4"]


def test_unclosed_completed_rule_reads_the_latest_chassis_from_version_batch_heads(ledger_case):
    """“仍在当前正式计划里”按在用底盘判定（与结案退出同一条规则）：底盘批次按最新版的版本批次头一次取出，
    不读也不扫计划行。"""
    refs = _closeout_case(ledger_case)
    statements = []
    ledger_case.conn.set_trace_callback(statements.append)
    try:
        _selected(ledger_case, refs, column_filters=DEFAULT_STATUS, active_for_start_date="2026-09-10")
    finally:
        ledger_case.conn.set_trace_callback(None)
    sql = next(statement for statement in statements if "bd.derived_status='completed'" in statement)
    plan = [row[3] for row in ledger_case.conn.execute("EXPLAIN QUERY PLAN " + sql)]
    assert any(detail.startswith("SEARCH TABLE ScheduleVersionBatches AS v") and "(version=?)" in detail
               for detail in plan), plan
    assert not any("TABLE Schedule " in detail + " " for detail in plan), plan


@pytest.mark.parametrize("value", ["2026-02-30", "2026/09/10", "2026-9-10", "", 20260910])
def test_invalid_start_date_is_rejected_at_the_batch_scope_boundary(ledger_case, value):
    app = Flask("batch-active-start-date")
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY="batch-active-start-date")
    bp = Blueprint("workbench", __name__)
    register_batch_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def database():
        g.db = ledger_case.conn

    client = app.test_client()
    for response in (client.post(BASE + "/query", json={"column_filters": DEFAULT_STATUS, "active_for_start_date": value}),
                     client.post(BASE + "/selection", json={"active_for_start_date": value, "snapshot_ref": "s" * 32})):
        body = response.get_json()
        assert response.status_code == 400 and body["error"]["code"] == "invalid_input", body
    accepted = client.post(BASE + "/query", json={"column_filters": DEFAULT_STATUS, "active_for_start_date": "2026-09-10"})
    assert accepted.status_code == 200, accepted.get_json()
