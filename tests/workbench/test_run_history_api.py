"""Real engine artifacts, complete Flask factory and a separate-process restart."""

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

from flask import Blueprint

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_run_history import RunHistoryScope
from core.models.workbench_run_receipt import FailedReceipt
from core.services.workbench.facts.candidate_facts import admit_generation_facts
from core.services.workbench.facts.candidate_store import decode_capture_row
from core.services.workbench.run.history import WorkbenchRunHistoryQueryService
from core.services.workbench.run.terminal import prepare_terminal_without_results, record_terminal_without_results
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.refs import new_ref
from data.repositories.workbench_run_repo import WorkbenchRunRepository
from tests._support.excel_templates import point_env_at_shared
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.run_history_support import BASE, dump, read
from tests.workbench.run_history_support import history_case as _history_case  # noqa: F401
from tests.workbench.run_jobs_support import service
from web.routes.workbench.run_candidates import register_run_candidate_routes
from web.routes.workbench.run_history import register_run_history_routes


def test_full_flask_app_actual_engine_run_and_only_temporary_sqlite(history_case, tmp_path, monkeypatch):
    case = history_case
    ref, token = case.intent()
    runner = service(case.conn, clock=lambda: datetime(2026, 9, 10, 12, 0, 0, 50000))
    accepted = runner.accept(ref, token, "run-request-00000001")
    admitted_status = runner.get(accepted["run_ref"])
    assert admitted_status["accepted_at"] == "2026-09-10T12:00:00.050000"
    captured_scope = admitted_status["scope_summary"]
    assert (captured_scope["batch_count"], captured_scope["operation_count"]) == (1, 1)
    assert captured_scope["batches"] == [{"batch_ref": case.ref("batch", "B1"), "batch_id": "B1",
                                         "part_no": "P1", "part_label": "Part", "quantity": 3}]
    assert (captured_scope["run_options"]["primary_objective"], captured_scope["objective_label"]) == ("min_overdue", "最少超期")
    times = iter((datetime(2026, 9, 10, 12, 1, 0, 125000),))
    WorkbenchRunWorker(case.conn,
        clock=lambda: next(times, datetime(2026, 9, 10, 12, 1, 0, 875000)), solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    worker_result = service(case.conn).get(accepted["run_ref"])
    assert worker_result["started_at"] == "2026-09-10T12:01:00.125000"
    assert worker_result["finished_at"] == "2026-09-10T12:01:00.875000"
    assert datetime.fromisoformat(worker_result["finished_at"]) - datetime.fromisoformat(worker_result["started_at"]) == timedelta(seconds=0.75)
    assert case.conn.execute("SELECT recorded_at FROM WorkbenchRunReceipts WHERE run_ref=?", (accepted["run_ref"],)).fetchone()[0] == worker_result["finished_at"]
    case.conn.execute("UPDATE Parts SET part_name='Current part' WHERE part_no='P1'")
    case.operation(seq=2)
    case.config(objective="min_changeover")
    assert service(case.conn).get(accepted["run_ref"])["scope_summary"] == captured_scope
    expected_candidate_count = len(worker_result["candidates"])
    expected_task_count = sum(row["task_count"] for row in worker_result["candidates"])
    assert 1 <= expected_candidate_count <= 3
    receipt = json.loads(case.conn.execute(
        "SELECT result_json FROM WorkbenchRunReceipts WHERE run_ref=?", (accepted["run_ref"],)).fetchone()[0])
    selection = receipt["selection"]
    assert selection["selected_candidate_ref"] == next(row["candidate_ref"] for row in worker_result["candidates"] if row["selected"])
    assert set(selection["objective_winners"]) == set(selection["target_objectives"])
    assert set(selection["objective_winners"].values()) <= {row["candidate_ref"] for row in worker_result["candidates"]}
    for key, path in (("APS_DB_PATH", case.path), ("APS_LOG_DIR", tmp_path / "logs"), ("APS_BACKUP_DIR", tmp_path / "backups")):
        monkeypatch.setenv(key, str(path))
    monkeypatch.setenv("APS_ENV", "development")
    point_env_at_shared(monkeypatch)
    original, paths = sqlite3.connect, []

    def guard(path, *args, **kwargs):
        value = url2pathname(urlsplit(str(path)).path) if str(path).startswith("file:") else str(path)
        assert value == ":memory:" or Path(value).resolve() == case.path.resolve(), "Nonfixture SQLite access"
        paths.append(value)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", guard)
    from web.bootstrap.entrypoint import create_app
    app = create_app()
    if not any(rule.rule == BASE and "GET" in (rule.methods or ()) for rule in app.url_map.iter_rules()):
        bp = Blueprint("bq_full_app_history", __name__)
        register_run_history_routes(bp)
        app.register_blueprint(bp)
    if not any(rule.rule == BASE + "/<run_ref>/candidates" for rule in app.url_map.iter_rules()):
        candidates_bp = Blueprint("bq_full_app_candidates", __name__)
        register_run_candidate_routes(candidates_bp)
        app.register_blueprint(candidates_bp)
    client = app.test_client()
    from web.bootstrap import workbench_run_runtime

    def forbidden(*args, **kwargs):
        raise AssertionError("History GET must not install, recover or dispatch")

    monkeypatch.setattr(workbench_run_runtime, "recover_unfinished_runs", forbidden)
    monkeypatch.setattr(WorkbenchRunWorker, "execute", forbidden)
    before = dump(case.conn)
    data = read(client)["data"]
    row = data["runs"][0]
    assert row["run_ref"] == accepted["run_ref"] and row["candidate_count"] == expected_candidate_count
    assert row["task_count"] == expected_task_count
    assert row["scope_summary"]["start_date"] == "2026-09-09"
    reopened_client = app.test_client()
    restored = read(reopened_client)["data"]["runs"][0]
    catalog = reopened_client.get(BASE + "/" + restored["run_ref"] + "/candidates")
    assert catalog.status_code == 200
    candidate_ref = catalog.get_json()["data"]["candidates"][0]["candidate_ref"]
    workspace = reopened_client.get("/api/workbench/v1/scheduling/candidates/" + candidate_ref + "/workspace")
    assert workspace.status_code == 200
    assert workspace.get_json()["data"]["candidate"]["run_ref"] == accepted["run_ref"]
    assert workspace.get_json()["data"]["task_count"] == 1
    rules = [rule for rule in app.url_map.iter_rules() if rule.rule == BASE]
    assert any("GET" in (rule.methods or ()) for rule in rules)
    # The full app may still be awaiting the parent's explicit AV registration.
    assert not app.config.get("WORKBENCH_RUN_JOBS_ENABLED")
    assert dump(case.conn) == before and paths and str(case.path) in paths


def test_new_process_reopens_history_without_browser_token_cache(history_case):
    case = history_case
    complete = case.accept(new_ref())
    complete_result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(complete["run_ref"], admit_claim=nullcontext(True))
    assert complete_result["state"] == "complete"
    refs = [complete["run_ref"]]
    # An operation excluded for its missing machine leaves the real selected candidate short of the admitted scope.
    case.operation(seq=2, machine_id=None)
    case.conn.commit()
    partial = case.accept(new_ref(), case.settings(missing_resource_policy="exclude"))
    WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(partial["run_ref"], admit_claim=nullcontext(True))
    partial_result = service(case.conn).get(partial["run_ref"])
    assert partial_result["state"] == "partial"
    assert partial_result["candidates"]
    assert partial_result["candidates"][0]["task_count"] == 1
    for candidate in partial_result["candidates"]:
        actual_count = case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunCandidateTasks WHERE candidate_ref=?",
                                        (candidate["candidate_ref"],)).fetchone()[0]
        assert actual_count == candidate["task_count"]
    refs.append(partial["run_ref"])
    repo = WorkbenchRunRepository(case.conn)
    for state in ("failed", "interrupted"):
        accepted = case.accept(new_ref())
        run_ref = accepted["run_ref"]
        when = datetime.fromisoformat(service(case.conn).get(run_ref)["accepted_at"])
        result = FailedReceipt(state, {"code": "history_fixture_" + state,
                                       "message": "跨进程历史读取测试明确保存的 " + state + " 终态。"}, None)
        started_at = (when + timedelta(seconds=1)).isoformat(timespec="microseconds")
        row = repo.get(run_ref)
        capture = decode_capture_row(run_ref, row)
        failed = prepare_terminal_without_results(
            {**row, "started_at": started_at}, capture, admit_generation_facts(capture), result,
            (when + timedelta(seconds=2)).isoformat(timespec="microseconds"),
        )
        with TransactionManager(case.conn).transaction(begin_immediate=True):
            repo.claim(run_ref, new_ref(), started_at)
            record_terminal_without_results(case.conn, failed)
        assert not case.conn.in_transaction
        refs.append(run_ref)
    expected, fingerprint = WorkbenchRunHistoryQueryService(case.conn).catalog_for_snapshot(
        RunHistoryScope(), bind_snapshot=lambda _scope, state: state
    )
    before = dump(case.conn)
    code = '''import json, sqlite3, sys
from core.infrastructure.migration_state import CURRENT_SCHEMA_VERSION
from core.infrastructure.schema_registry import schema_contract_issues
from core.infrastructure.schema_structure import SchemaStructure
from core.models.workbench_run_history import RunHistoryScope
from core.services.workbench.run.history import WorkbenchRunHistoryQueryService
conn = sqlite3.connect(sys.argv[1])
conn.row_factory = sqlite3.Row
conn.execute("PRAGMA foreign_keys=ON")
assert conn.execute("SELECT version FROM SchemaVersion WHERE id=1").fetchone()[0] == CURRENT_SCHEMA_VERSION
assert schema_contract_issues(SchemaStructure(conn)) == []
conn.execute("PRAGMA query_only=ON")
data, fingerprint = WorkbenchRunHistoryQueryService(conn).catalog_for_snapshot(
    RunHistoryScope(), bind_snapshot=lambda _scope, state: state
)
print(json.dumps({"data": data, "fingerprint": fingerprint}))
conn.close()
'''
    completed = subprocess.run([sys.executable, "-c", code, str(case.path)], cwd=str(Path(__file__).resolve().parents[2]),
                               env=dict(os.environ), check=True, capture_output=True, text=True, timeout=30)
    actual = json.loads(completed.stdout)
    assert actual["data"] == expected and actual["fingerprint"] == fingerprint
    assert {row["run_ref"] for row in actual["data"]["runs"]} == set(refs)
    assert {row["state"] for row in actual["data"]["runs"]} == {"complete", "partial", "failed", "interrupted"}
    assert dump(case.conn) == before


def test_stale_snapshot_ref_short_circuits_before_listing_jobs(history_case, monkeypatch):
    from flask import g

    from data.repositories.workbench_run_query_repo import WorkbenchRunHistoryQueryRepository

    case = history_case
    case.app.config["SECRET_KEY"] = "temporary-run-history-stale-test"
    bp = Blueprint("bq_stale_history", __name__)
    register_run_history_routes(bp)
    case.app.register_blueprint(bp)

    @case.app.before_request
    def bind_db():
        g.db = case.conn

    case.accept(new_ref())
    client = case.app.test_client()
    initial = read(client)
    stale_token = initial["meta"]["snapshot_ref"]
    assert stale_token
    case.accept(new_ref())

    list_calls = 0

    def forbid_list_jobs(repo, scope):
        nonlocal list_calls
        list_calls += 1
        raise AssertionError("Stale snapshot_ref must short-circuit before list_jobs")

    monkeypatch.setattr(WorkbenchRunHistoryQueryRepository, "list_jobs", forbid_list_jobs)
    response = client.get(BASE, query_string={"snapshot_ref": stale_token})
    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "snapshot_stale"
    assert list_calls == 0

