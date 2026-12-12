"""Batch 5 Wave 2 授权 DTO 投影与前端现场/批次/正式计划契约回归测试。"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

from flask import Blueprint, Flask, g

from core.models.workbench_plan_scope import PlanReadScope
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.node_runtime_support import run_node
from tests.workbench.batch_support import BASE as BATCH_BASE
from tests.workbench.execution_ledger_support import NOW, LedgerCase, publish_official_plan
from tests.workbench.execution_ledger_support import ledger_case as _ledger_case  # noqa: F401
from tests.workbench.run_candidate_adoption_support import INTENT, preview
from tests.workbench.run_candidate_adoption_support import service as adoption_service
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_jobs_support import service as run_service
from web.routes.workbench.batches import register_batch_routes
from web.routes.workbench.execution import register_execution_routes
from web.routes.workbench.field_progress import register_field_progress_routes
from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token
from web.runtime_host import install_wall_clock

ROOT = Path(__file__).resolve().parents[2]


def _client(case: LedgerCase):
    app = Flask("b5-ui-dto-test")
    install_wall_clock(app, lambda: NOW)
    app.config.update(TESTING=True, SECRET_KEY="b5-ui-dto-secret")
    bp = Blueprint("workbench_b5_ui_dto", __name__)
    register_batch_routes(bp)
    register_execution_routes(bp)
    register_field_progress_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def _bind_db():
        g.db = case.conn

    return app.test_client()


def test_batch_list_detail_and_field_tasks_expose_pinned_status(ledger_case: LedgerCase):
    """批次列表/详情暴露 pinned，现场任务列表/详情暴露 batch_pinned；历史归档版本恒为 False。"""
    case, conn = ledger_case, ledger_case.conn
    client = _client(case)
    batch_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='batch' AND active=1 AND entity_key='B1'"
    ).fetchone()[0]

    # 未钉死前：批次列表、批次详情与现场列表均返回 False。
    listed = client.post(f"{BATCH_BASE}/query", json={"page": 1, "size": 20}).get_json()["data"]["entities"]
    assert next(row for row in listed if row["ref"] == batch_ref)["pinned"] is False
    assert client.get(f"{BATCH_BASE}/{batch_ref}").get_json()["data"]["pinned"] is False
    field_before = client.post("/api/workbench/v1/execution/tasks", json={"page": 1, "size": 20}).get_json()
    task_before = field_before["data"]["tasks"][0]
    assert task_before["batch_pinned"] is False

    # 钉死后：批次列表、批次详情、现场列表与现场详情均返回 True。
    pin_resp = client.post(
        f"{BATCH_BASE}/{batch_ref}/pin",
        json={"request_key": "b5-dto-pin-000001", "input": {"pinned": True}},
    )
    assert pin_resp.status_code == 200
    listed_after = client.post(f"{BATCH_BASE}/query", json={"page": 1, "size": 20}).get_json()["data"]["entities"]
    assert next(row for row in listed_after if row["ref"] == batch_ref)["pinned"] is True
    assert client.get(f"{BATCH_BASE}/{batch_ref}").get_json()["data"]["pinned"] is True
    field_after = client.post("/api/workbench/v1/execution/tasks", json={"page": 1, "size": 20}).get_json()
    task_after = field_after["data"]["tasks"][0]
    assert task_after["batch_pinned"] is True
    detail_after = client.post(
        f"/api/workbench/v1/execution/tasks/{task_after['task_ref']}",
        json={"plan_ref": field_after["data"]["scope"]["plan_ref"], "snapshot_ref": field_after["meta"]["snapshot_ref"]},
    ).get_json()["data"]["task"]
    assert detail_after["batch_pinned"] is True

    # 发布第 2 版后回看历史第 1 版归档，batch_pinned 恒为 False（不反查活表）。
    publish_official_plan(
        conn,
        version=2,
        rows=[{
            "op_id": case.op_id,
            "machine_id": "M1",
            "operator_id": "O1",
            "start_time": "2026-10-14T08:00:00",
            "end_time": "2026-10-14T10:00:00",
        }],
        adopted_at="2026-10-14T12:00:00",
    )
    v1_ref = case.plan_ref(1)
    hist_tasks = client.post(
        "/api/workbench/v1/execution/tasks",
        json={"plan_ref": v1_ref, "page": 1, "size": 20},
    ).get_json()["data"]["tasks"]
    assert hist_tasks[0]["batch_pinned"] is False


def _adopt_real_plan(case, settings, *, now: datetime, run_key: str, adopt_key: str):
    prepared = PreflightService(case.conn).evaluate_input(
        settings, material_day=now.date().isoformat(), evaluated_at=now
    )
    assert prepared.data["blockers"] == [], prepared.data["blockers"]
    input_ref = issue_preflight_input_token(prepared)[0]
    svc = run_service(case.conn, clock=lambda: now)
    prev = svc.preview(admit_preflight_input_token(input_ref), now=now)
    assert prev["write_context"]["capabilities"]["scheduling.run"] is True, prev["write_context"]
    accepted = svc.accept(input_ref, prev["write_context"]["write_token"], run_key)
    result = WorkbenchRunWorker(case.conn, clock=lambda: now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert result is not None and result["state"] == "complete" and result["candidates"], result
    cand_ref = result["candidates"][0]["candidate_ref"]
    adopted = adoption_service(case.conn).adopt(cand_ref, preview(case, cand_ref), adopt_key, INTENT)
    assert adopted["result"] == "committed", adopted
    case.conn.commit()
    return adopted["data"]["official_plan"]


def test_official_plan_task_dto_projects_retention_remaining_and_lazy_paused_effort(candidate_case):
    """正式计划任务 DTO 暴露 retention_reason、remaining_quantity，并仅在存在暂停余段时按需解码 operation_effort_json：
    真实 10 件（准备 0.5h、单件 1h）流程：普通 V1 → 报 4 件并设 ETA 采用续占 V2 → 再报 2 件并暂停采用余段 V3。"""
    case, conn = candidate_case, candidate_case.conn
    conn.execute(
        "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
        ('[{"start":"08:00","end":"18:00","day_offset":0}]',),
    )
    conn.execute("UPDATE Batches SET quantity=10 WHERE batch_id='B1'")
    conn.execute("UPDATE BatchOperations SET setup_hours=0.5, unit_hours=1.0 WHERE id=?", (case.op_id,))
    conn.commit()
    settings = case.settings("B1", start_date="2026-09-09", end_date="2026-09-20")
    service = WorkbenchPlanQueryService(conn)

    # 1. 普通 V1（无暂停余段）：不读 operation_effort_json。
    v1 = _adopt_real_plan(
        case, settings, now=datetime(2026, 9, 9, 8, 0), run_key="b5-dto-run-v1-0001", adopt_key="b5-dto-adopt-v1-0001"
    )
    op_ref = conn.execute(
        "SELECT operation_ref FROM Schedule WHERE version=? AND op_id=?",
        (v1["version"], case.op_id),
    ).fetchone()[0]
    m1_ref, o1_ref = case.ref("machine", "M1"), case.ref("operator", "O1")

    sql_log = []
    conn.set_trace_callback(sql_log.append)
    try:
        with service.read_snapshot() as context:
            ws, _ = service.workspace(context, PlanReadScope(v1["plan_ref"]))
    finally:
        conn.set_trace_callback(None)
    assert not any("operation_effort_json" in sql for sql in sql_log), "普通计划不应查询 operation_effort_json"
    task = ws["tasks"][0]
    assert task["retention_reason"] == "none"
    assert task["slot_quantity"] is None
    assert task["required_standard_hours"] is None

    # 2. 报 4 件并设 ETA → 采用真实在制续占 V2：投影 retention_reason='wip_continuation'、remaining_quantity=6，不读工时账。
    rep1 = case.command(
        "create",
        case.task(v1["version"], case.op_id),
        {
            "actual_start": "2026-09-09T08:00:00",
            "actual_end": "2026-09-09T10:00:00",
            "actual_machine_ref": m1_ref,
            "actual_operator_ref": o1_ref,
            "completed_quantity": 4,
            "effective_processing_hours": 2.0,
        },
    )
    assert rep1["result"] == "committed", rep1
    eta = WorkbenchExecutionProgressService(
        conn, clock=lambda: datetime(2026, 9, 9, 10, 30), actor_provider=lambda: "local"
    ).set_finish_estimate(
        op_ref,
        {"estimated_finish_at": "2026-09-09T15:00:00", "declared_operator": "tester"},
        request_key="b5-dto-eta-v2-0001",
    )
    assert eta["result"] == "committed", eta
    conn.commit()
    v2 = _adopt_real_plan(
        case, settings, now=datetime(2026, 9, 9, 10, 30), run_key="b5-dto-run-v2-0001", adopt_key="b5-dto-adopt-v2-0001"
    )
    sql_log.clear()
    conn.set_trace_callback(sql_log.append)
    try:
        with service.read_snapshot() as context:
            ws_cont, _ = service.workspace(context, PlanReadScope(v2["plan_ref"]))
    finally:
        conn.set_trace_callback(None)
    assert not any("operation_effort_json" in sql for sql in sql_log), "在制续占行不应查询 operation_effort_json"
    assert ws_cont["tasks"][0]["retention_reason"] == "wip_continuation"
    assert ws_cont["tasks"][0]["remaining_quantity"] == 6

    # 3. 再报 2 件并登记暂停 → 采用真实暂停余段 V3：按需解码 operation_effort_json，真实账验证剩 4 件、4.5h。
    rep2 = case.command(
        "create",
        case.task(v2["version"], case.op_id),
        {
            "actual_start": "2026-09-09T10:00:00",
            "actual_end": "2026-09-09T11:00:00",
            "actual_machine_ref": m1_ref,
            "actual_operator_ref": o1_ref,
            "completed_quantity": 2,
            "effective_processing_hours": 1.0,
        },
    )
    assert rep2["result"] == "committed", rep2
    paused = WorkbenchExecutionProgressService(
        conn, clock=lambda: datetime(2026, 9, 9, 11, 30), actor_provider=lambda: "local"
    ).register_pause(
        op_ref,
        {"reason": "待检让机", "declared_operator": "tester"},
        request_key="b5-dto-pause-v3-0001",
    )
    assert paused["result"] == "committed", paused
    conn.commit()
    v3 = _adopt_real_plan(
        case, settings, now=datetime(2026, 9, 9, 11, 30), run_key="b5-dto-run-v3-0001", adopt_key="b5-dto-adopt-v3-0001"
    )
    sql_log.clear()
    conn.set_trace_callback(sql_log.append)
    try:
        with service.read_snapshot() as context:
            ws_paused, _ = service.workspace(context, PlanReadScope(v3["plan_ref"]))
    finally:
        conn.set_trace_callback(None)
    assert any("operation_effort_json" in sql for sql in sql_log), "暂停余段行应按需读取 operation_effort_json"
    paused_task = ws_paused["tasks"][0]
    assert paused_task["remaining_quantity"] == 4
    assert paused_task["slot_quantity"] == 4
    assert paused_task["required_standard_hours"] == 4.5


def test_batch5_ui_node_contracts():
    run_node([ROOT / "tests/workbench/batch5_ui_contract.cjs"], cwd=ROOT)
