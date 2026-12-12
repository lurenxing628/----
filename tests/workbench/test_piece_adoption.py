"""Shared candidate proof remains local to its read snapshot."""

from datetime import datetime

import pytest
from flask import Blueprint, Flask, g

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_piece_adoption import PieceAdoptionBlocked
from core.services.workbench.facts.production_capture import ProductionFactsCapture
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.run import input_execution, piece_adoption
from core.services.workbench.run.compute_validation import prepare_candidate_validation_context
from core.services.workbench.run.input import prepare_solver_input
from core.services.workbench.run.input_runtime import prepare_solver_resources
from core.shared.local_datetime import us_to_datetime
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.piece_adoption_support import lower_input, slot_payload, split
from tests.workbench.piece_chain_support import piece_candidate
from tests.workbench.piece_chain_support import trial_case as trial_case  # noqa: F401
from tests.workbench.run_candidate_adoption_support import BASE, INTENT, KEY, api, snapshot
from tests.workbench.run_candidate_adoption_support import service as candidate_service
from tests.workbench.run_candidate_support import compute
from tests.workbench.run_compute_support import prepare_run_input
from tests.workbench.run_decision_support import operation_ref
from tests.workbench.trial_adoption_support import external_operation
from tests.workbench.trial_support import connect
from web.routes.workbench.batches import register_batch_routes
from web.runtime_host import install_wall_clock


def test_piece_candidates_reuse_proof_but_adoption_rechecks_current_quantities(trial_case, monkeypatch):
    case = trial_case
    split(case)
    quantity_checks = []
    original = input_execution.verify_piece_quantities

    def count_quantities(scope, refs, projections):
        quantity_checks.append(scope)
        return original(scope, refs, projections)

    monkeypatch.setattr(input_execution, "verify_piece_quantities", count_quantities)
    prepared = lower_input(case)
    payload = slot_payload(prepared)
    with candidate_read_snapshot(case.conn):
        calendar = prepare_solver_resources(prepared, prepare_solver_input(prepared)).calendar_engine
        context = piece_adoption.prepare_piece_validation_context(
            prepared, validation_context=prepare_candidate_validation_context(prepared))
        for _ in range(2):
            piece_adoption.validate_piece_candidate(
                prepared=prepared, calendar=calendar, payload=payload, context=context, failure_details=()
            )
    assert quantity_checks == [prepared.piece_scope]

    publish_official_plan(
        case.conn,
        1,
        [
            {
                "op_id": row.op_id,
                "machine_id": row.machine_id,
                "operator_id": row.operator_id,
                "start_time": row.start_time.isoformat(),
                "end_time": row.end_time.isoformat(),
            }
            for row in payload
        ],
    )
    case.conn.commit()
    outcome = case.command("create", case.task(1, case.op_id), case.values(None))
    assert outcome["result"] == "committed", outcome
    with pytest.raises(PieceAdoptionBlocked) as caught:
        prepare_run_input(case.conn, case.settings("B1"), case.projections("B1"), include_efforts=False)
    assert caught.value.code == "piece_execution_quantity_unproven"
    assert quantity_checks == [prepared.piece_scope, prepared.piece_scope]


def _maintain_operation(case, op_id, fields):
    """经公开批次维护（``batch.operation_update``）改 B1 的一道工序：先读批次详情取写令牌再提交。"""
    app = Flask("piece-adoption-batch")
    install_wall_clock(app, datetime.now)
    app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"] = case.app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"]
    blueprint = Blueprint("workbench", __name__)
    register_batch_routes(blueprint)
    app.register_blueprint(blueprint)

    @app.before_request
    def bind():
        g.db = case.conn

    client = app.test_client()
    path = "/api/workbench/v1/entities/batch/" + case.ref("batch", "B1")
    token = client.get(path).get_json()["data"]["write_context"]["write_token"]
    response = client.post(path + "/operation_update", json={
        "request_key": "piece-adoption-operation-update", "write_token": token,
        "input": {"operation_ref": operation_ref(case, op_id), "fields": fields}})
    assert response.status_code == 200 and response.get_json()["result"] == "committed", response.get_json()


def test_reused_piece_scope_refuses_adoption_after_a_public_route_change(trial_case):
    """分件候选按受理归档排出后，经公开批次维护改汇合工序的单件工时：采用在任何分件核对之前按现场工作范围重新取证，
    预检与提交都拒绝为 ``snapshot_stale``，零写入。"""
    case = trial_case
    ids, _, refs = piece_candidate(case)
    checked = candidate_service(case.conn).preview(refs[0])
    assert checked["validation"]["can_adopt"] is True, checked
    _maintain_operation(case, ids[None, 40], {"unit_hours": 0.5})
    before = snapshot(case.conn)
    with pytest.raises(WorkbenchCommandRejected) as stale:
        candidate_service(case.conn).preview(refs[0])
    assert stale.value.code == "snapshot_stale"
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        candidate_service(case.conn).adopt(refs[0], checked["write_context"]["write_token"], KEY, INTENT)
    assert rejected.value.code == "snapshot_stale"
    assert snapshot(case.conn) == before


def _downtime_reads_client(case, monkeypatch):
    """候选采用的公开路由，每个请求新开真连接：``reads`` 依次记下现场捕获物化停机表（读库或取自已准入归档）与真实
    执行的停机查询。"""
    reads = []
    read_table = ProductionFactsCapture._read_table

    def materialized(capture, name):
        if name == "MachineDowntimes":
            reads.append("capture")
        return read_table(capture, name)

    def traced(path):
        conn = connect(path)
        conn.set_trace_callback(lambda sql: reads.append("sql") if sql.startswith("SELECT") and "MachineDowntimes" in sql else None)
        return conn

    monkeypatch.setattr(ProductionFactsCapture, "_read_table", materialized)
    return api(case, connection_factory=traced), reads


def _adopts_without_downtime(case, monkeypatch, ref):
    """这个候选的采用预检与持票采用照常成功，期间没有执行停机查询，现场捕获也没有物化停机表。"""
    client, reads = _downtime_reads_client(case, monkeypatch)
    checked = client.post(BASE + ref + "/adopt-preview", json={})
    assert checked.status_code == 200 and checked.get_json()["data"]["validation"]["can_adopt"] is True, checked.get_json()
    adopted = client.post(BASE + ref + "/adopt", json={
        "write_token": checked.get_json()["data"]["write_context"]["write_token"], "request_key": KEY, "input": INTENT})
    assert adopted.status_code == 200 and adopted.get_json()["result"] == "committed", adopted.get_json()
    assert reads == []


def test_external_piece_candidate_adopts_without_reading_downtime(trial_case, monkeypatch):
    """B2 两件、只有第 2 道外协（每件一道，供应商 S1）：纯外协分件候选不占设备，采用预检与提交都不读停机。"""
    case = trial_case
    external_operation(case)
    case.batch("B2", quantity=2)
    for piece in ("item-A", "item-B"):
        case.operation("B2", seq=2, piece_id=piece, op_code="B2-2-" + piece, op_type_id="EXT",
                       op_type_name="Heat treatment", source="external", supplier_id="S1", machine_id=None,
                       operator_id=None, setup_hours=None, unit_hours=None, ext_days=2)
    case.conn.commit()
    _, refs = compute(case, case.settings("B2"))
    _adopts_without_downtime(case, monkeypatch, refs[0])


def test_point_candidate_adopts_without_reading_downtime(trial_case, monkeypatch):
    """B2 只有一道真零工时自制工序：合法零工时点候选只核班次，采用预检与提交都不读停机。"""
    case = trial_case
    case.batch("B2")
    case.operation("B2", setup_hours=0, unit_hours=0)
    case.conn.commit()
    _, refs = compute(case, case.settings("B2"))
    _adopts_without_downtime(case, monkeypatch, refs[0])


def test_piece_adoption_reads_downtime_once_and_a_downtime_conflict_still_blocks(trial_case, monkeypatch):
    """正时长自制分件候选的一次采用预检只读一次停机；在它首道自制安排的时段登记真实停机后，预检 200 不签票、
    持原票提交 409。"""
    case = trial_case
    _, _, refs = piece_candidate(case)
    ref = refs[0]
    client, reads = _downtime_reads_client(case, monkeypatch)
    checked = client.post(BASE + ref + "/adopt-preview", json={}).get_json()["data"]
    assert checked["validation"]["can_adopt"] is True, checked
    assert reads == ["capture", "sql"]
    adopt = {"write_token": checked["write_context"]["write_token"], "request_key": KEY, "input": INTENT}
    machine, start_us, end_us = case.conn.execute(
        "SELECT machine_id,start_us,end_us FROM WorkbenchRunCandidateTasks WHERE candidate_ref=? AND source='internal'"
        " ORDER BY ordinal LIMIT 1", (ref,)).fetchone()
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id,scope_type,scope_value,start_time,end_time,start_us,end_us,"
        "reason_code,status) VALUES (?,'machine',?,?,?,?,?,'maintenance','active')",
        (machine, machine, str(us_to_datetime(start_us)), str(us_to_datetime(end_us)), start_us, end_us))
    case.conn.commit()
    blocked = client.post(BASE + ref + "/adopt-preview", json={})
    data = blocked.get_json()["data"]
    assert blocked.status_code == 200 and data["write_context"]["write_token"] is None, data
    assert [item["code"] for item in data["validation"]["issues"]] == ["piece_calendar_duration_conflict"]
    rejected = client.post(BASE + ref + "/adopt", json=adopt)
    assert (rejected.status_code, rejected.get_json()["error"]["code"]) == (409, "piece_calendar_duration_conflict")
