"""Real HTTP admission must agree with the worker's global execution scope."""

import json
import threading
import uuid
from contextlib import nullcontext
from datetime import datetime, timedelta
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from flask import Blueprint, g

from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.execution_ledger_support import all_rows
from tests.workbench.run_candidate_adoption_support import INTENT, preview, service
from tests.workbench.run_candidate_support import candidate_case as candidate_fixture  # noqa: F401
from tests.workbench.run_candidate_support import compute, connect
from web.bootstrap.runtime_server import create_runtime_server
from web.routes.workbench.execution import register_execution_routes
from web.routes.workbench.preflight import register_preflight_routes
from web.routes.workbench.scheduling_jobs import register_scheduling_job_routes

BASE = "/api/workbench/v1"


def request(base_url, path, payload=None):
    content = None if payload is None else json.dumps(payload).encode("utf-8")
    try:
        response = urlopen(Request(base_url + BASE + path, data=content,
                           headers={"Content-Type": "application/json"}), timeout=30)
    except HTTPError as exc:
        response = exc
    with response:
        return response.getcode(), json.loads(response.read().decode("utf-8"))


def success(base_url, path, payload=None):
    status, body = request(base_url, path, payload)
    assert status == 200 and body["ok"] is True, body
    return body["data"]


@pytest.fixture
def scope_server(candidate_case):
    case = candidate_case
    case.batch("B2")
    case.operation("B2")
    case.conn.commit()
    _, candidates = compute(case, case.settings("B1", "B2"))
    adopted = service(case.conn).adopt(candidates[0], preview(case, candidates[0]), "scope-baseline-adopt-001", INTENT)
    case.version = adopted["data"]["official_plan"]["version"]
    bp = Blueprint("scope_execution_admission", __name__)
    register_preflight_routes(bp)
    register_scheduling_job_routes(bp)
    register_execution_routes(bp)
    case.app.register_blueprint(bp)
    from types import SimpleNamespace

    dispatched = []
    case.app.config["WORKBENCH_RUN_JOBS_ENABLED"] = True
    case.app.extensions["workbench_run_dispatcher"] = SimpleNamespace(wake=lambda: dispatched.append(True))

    @case.app.before_request
    def bind_database():
        g.db = connect(case.path)

    @case.app.teardown_request
    def close_database(error):
        g.db.close()

    server = create_runtime_server(case.app, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield case, "http://127.0.0.1:" + str(server.server_port), dispatched
    finally:
        server.shutdown()
        thread.join(timeout=10)
        server.server_close()


def intent(base_url, settings):
    checked = success(base_url, "/scheduling/preflight", settings)
    authorization = success(base_url, "/scheduling/runs/preview", {"input_ref": checked["input_ref"]})
    return checked, authorization


def task_detail(base_url, task_ref):
    """Recording reads the task's detail for its write context; the task list carries no write token."""
    return success(base_url, "/execution/tasks/" + task_ref, {})["task"]


def report_partial(case, base_url):
    listed = next(row for row in success(base_url, "/execution/tasks", {})["tasks"] if row["batch_id"] == "B1")
    task = task_detail(base_url, listed["task_ref"])
    start, end = case.conn.execute("SELECT start_time,end_time FROM Schedule WHERE version=? AND op_id=?",
                                  (case.version, case.op_id)).fetchone()
    start, end = datetime.fromisoformat(start), datetime.fromisoformat(end)
    middle = start + timedelta(seconds=(end - start).total_seconds() // 3)
    body = {"request_key": "scope-partial-report-" + uuid.uuid4().hex,
            "write_token": task["execution"]["write_context"]["write_token"],
            "input": case.values(1, actual_start=start.isoformat(timespec="seconds"),
                                  actual_end=middle.isoformat(timespec="seconds"),
                                  effective_processing_hours=(middle - start).total_seconds() / 3600)}
    status, result = request(base_url, "/execution/tasks/" + task["task_ref"] + "/reports", body)
    assert status == 200 and result["result"] == "committed", result
    refreshed = next(row for row in success(base_url, "/execution/tasks", {})["tasks"] if row["task_ref"] == task["task_ref"])
    assert refreshed["execution"]["execution_state"] == "partial"
    return task, middle, end


def assert_rejected_without_writes(case, base_url, dispatched, settings, expected, token="current-non-authorizing-token"):
    before = all_rows(case.conn)
    checked, authorization = intent(base_url, settings)
    assert expected in {row["code"] for row in checked["blockers"]}, checked["blockers"]
    context = authorization["write_context"]
    assert context["capabilities"]["scheduling.run"] is False
    assert context["write_token"] is None
    assert expected in {row["code"] for row in context["blocked_reasons"]}
    status, outcome = request(base_url, "/scheduling/runs", {"input_ref": checked["input_ref"],
        "write_token": token, "request_key": "scope-blocked-accept-" + uuid.uuid4().hex})
    assert status == 409 and outcome["committed"] is False, outcome
    assert outcome["error"]["code"] == "stale_write"
    assert all_rows(case.conn) == before


def test_outside_partial_blocks_preview_and_fresh_and_stale_admission(scope_server):
    case, base_url, dispatched = scope_server
    stale_check, stale_authorization = intent(base_url, case.settings("B2"))
    assert stale_authorization["write_context"]["capabilities"]["scheduling.run"] is True
    task, middle, end = report_partial(case, base_url)
    assert_rejected_without_writes(case, base_url, dispatched, case.settings("B2"),
                                   "wip_eta_expired")
    assert_rejected_without_writes(case, base_url, dispatched, case.settings("B1", "B2"),
                                   "wip_eta_expired")
    before = all_rows(case.conn)
    status, outcome = request(base_url, "/scheduling/runs", {"input_ref": stale_check["input_ref"],
        "write_token": stale_authorization["write_context"]["write_token"],
        "request_key": "scope-stale-accept-" + uuid.uuid4().hex})
    assert status == 409 and outcome["committed"] is False, outcome
    assert outcome["error"]["code"] == "snapshot_stale"
    assert all_rows(case.conn) == before
    current = task_detail(base_url, task["task_ref"])
    status, completed = request(base_url, "/execution/tasks/" + task["task_ref"] + "/reports", {
        "request_key": "scope-complete-report-" + uuid.uuid4().hex,
        "write_token": current["execution"]["write_context"]["write_token"],
        "input": case.values(2, actual_start=middle.isoformat(timespec="seconds"),
            actual_end=end.isoformat(timespec="seconds"), effective_processing_hours=(end - middle).total_seconds() / 3600)})
    assert status == 200 and completed["result"] == "committed", completed
    checked, authorization = intent(base_url, case.settings("B2"))
    assert authorization["write_context"]["capabilities"]["scheduling.run"] is True
    dispatched.clear()
    status, accepted = request(base_url, "/scheduling/runs", {"input_ref": checked["input_ref"],
        "write_token": authorization["write_context"]["write_token"], "request_key": "scope-valid-accept-" + uuid.uuid4().hex})
    assert status == 202 and dispatched == [True], accepted
    assert WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))["state"] == "complete"


def test_admitted_execution_snapshot_holds_net_facts_reused_by_adoption_under_matching_revisions(scope_server):
    """受理保存净执行事实（无写令牌、更正历史与撤销记录）；来源修订向量未变时采用复核直接复用该受理归档完成采用。"""
    from core.models.workbench_execution import SNAPSHOT_KEYS, ExecutionProjection, ProductionReport

    case, base_url, dispatched = scope_server
    task, middle, end = report_partial(case, base_url)
    first = task_detail(base_url, task["task_ref"])["execution"]["reports"][0]
    status, corrected = request(base_url, "/execution/reports/" + first["report_ref"] + "/correct", {
        "request_key": "scope-correct-report-" + uuid.uuid4().hex, "write_token": first["write_context"]["write_token"],
        "input": {"original_revision_ref": first["revision_ref"], "reason": "核对计数", "remark": "已核对"}})
    assert status == 200 and corrected["result"] == "committed", corrected
    current = task_detail(base_url, task["task_ref"])
    status, completed = request(base_url, "/execution/tasks/" + task["task_ref"] + "/reports", {
        "request_key": "scope-complete-report-" + uuid.uuid4().hex,
        "write_token": current["execution"]["write_context"]["write_token"],
        "input": case.values(2, actual_start=middle.isoformat(timespec="seconds"),
            actual_end=end.isoformat(timespec="seconds"), effective_processing_hours=(end - middle).total_seconds() / 3600)})
    assert status == 200 and completed["result"] == "committed", completed
    checked, authorization = intent(base_url, case.settings("B1", "B2"))
    status, accepted = request(base_url, "/scheduling/runs", {"input_ref": checked["input_ref"],
        "write_token": authorization["write_context"]["write_token"], "request_key": "scope-net-accept-" + uuid.uuid4().hex})
    assert status == 202 and dispatched == [True], accepted
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert result["state"] == "complete"
    # 受理存下的报工快照只有净执行事实：没有写令牌、更正历史和撤销记录，更正过的报工只记修订次数。
    (stored,) = case.conn.execute("SELECT execution_json FROM WorkbenchRunJobs WHERE run_ref=?",
                                  (accepted["run_ref"],)).fetchone()
    reported = next(row for row in json.loads(stored) if row["operation_ref"] == task["operation_ref"])
    assert set(reported) == SNAPSHOT_KEYS[ExecutionProjection]
    assert not {"write_context", "remaining_plan", "voided_reports"} & set(reported)
    assert [set(report) for report in reported["reports"]] == [SNAPSHOT_KEYS[ProductionReport]] * 2
    assert not {"write_context", "correction_history"} & set(reported["reports"][0])
    assert sorted(report["revision_count"] for report in reported["reports"]) == [1, 2]
    # 采用时核对来源修订未变后直接复用受理归档的执行投影，所以这次采用能完成。
    status_code, run_status = request(base_url, "/scheduling/runs/" + accepted["run_ref"])
    assert status_code == 200
    candidate_ref = run_status["data"]["candidates"][0]["candidate_ref"]
    adopted = service(case.conn).adopt(candidate_ref, preview(case, candidate_ref), "scope-net-adopt-001", INTENT)
    assert adopted["result"] == "committed", adopted
