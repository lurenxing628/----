"""BN fixtures use real disk SQLite, launcher locks, Flask and engine inputs."""

import sys
import threading
import time
from contextlib import contextmanager

import pytest
from flask import Blueprint, g

from core.infrastructure.database import get_connection
from core.services.workbench.run import worker as run_worker
from tests.workbench.run_jobs_support import job_case as _job_case  # noqa: F401
from web.bootstrap.launcher_paths import current_runtime_owner
from web.bootstrap.launcher_runtime_lock import acquire_runtime_lock, release_runtime_lock
from web.bootstrap.workbench_run_runtime import install_workbench_run_runtime
from web.routes.workbench.preflight import register_preflight_routes
from web.routes.workbench.scheduling_jobs import register_scheduling_job_routes

BASE = "/api/workbench/v1/scheduling"


def hold_sqlite_lock(conn, kind):
    """``write``: another writer's reservation makes a claim's BEGIN IMMEDIATE busy. ``read``: in the default
    rollback journal another reader's shared lock lets the claim write but makes its COMMIT busy."""
    if kind == "write":
        conn.execute("BEGIN IMMEDIATE")
    else:
        conn.execute("BEGIN")
        conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs").fetchone()


def wait_runtime_idle(runtime, timeout):
    """等已受理的排产全部落到终态且队列扫描已消费完本次唤醒；生产停机走 shutdown，不维护仅供测试的 busy 标志。"""
    from contextlib import closing

    from core.models.enums import RUN_UNFINISHED_STATE_VALUES, enum_predicate

    deadline = time.monotonic() + timeout
    unfinished_sql = (
        "SELECT 1 FROM WorkbenchRunJobs WHERE " + enum_predicate("state", RUN_UNFINISHED_STATE_VALUES) + " LIMIT 1"
    )
    while True:
        with runtime._condition:
            wake_pending = runtime._wake_pending
        if not wake_pending:
            with closing(get_connection(runtime.db_path)) as conn:
                has_unfinished = conn.execute(unfinished_sql).fetchone() is not None
            if not has_unfinished:
                return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)


@pytest.fixture(name="owned_case")
def owned_case(job_case, tmp_path):
    case = job_case
    case.conn.execute("PRAGMA journal_mode=DELETE")
    case.app.config["DATABASE_PATH"] = str(case.path)
    case.runtime_dir = str(tmp_path / "launcher")
    case.lock_payload = acquire_runtime_lock(
        case.runtime_dir, owner=current_runtime_owner(), exe_path=sys.executable, db_path=str(case.path)
    )
    try:
        yield case
    finally:
        runtime = case.app.extensions.get("workbench_run_runtime")
        if runtime is not None:
            assert runtime.shutdown(timeout=30), runtime.status
        release_runtime_lock(case.runtime_dir, expected_payload=case.lock_payload)


def install(case):
    runtime = install_workbench_run_runtime(case.app, runtime_lock=case.lock_payload)
    assert runtime.ready, runtime.status
    return runtime


@pytest.fixture(name="runtime_api")
def runtime_api(owned_case):
    case = owned_case
    bp = Blueprint("bn_run_runtime", __name__)
    register_preflight_routes(bp)
    register_scheduling_job_routes(bp)
    case.app.register_blueprint(bp)

    @case.app.before_request
    def bind():
        g.db = get_connection(str(case.path))

    @case.app.teardown_request
    def close(_error):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    runtime = install(case)
    return case.app.test_client(), case, runtime


def intent(client, case, key="runtime-request-00000001"):
    response = client.post(BASE + "/preflight", json=case.settings())
    assert response.status_code == 200, response.get_json()
    ref = response.get_json()["data"]["input_ref"]
    preview = client.post(BASE + "/runs/preview", json={"input_ref": ref})
    assert preview.status_code == 200, preview.get_json()
    token = preview.get_json()["data"]["write_context"]["write_token"]
    return {"input_ref": ref, "write_token": token, "request_key": key}


@contextmanager
def paused_compute(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    calls = []
    original = run_worker.compute_candidate_run

    def compute(settings, projections, *, capture, dispositions, evaluated_at):
        calls.append(threading.get_ident())
        entered.set()
        assert release.wait(timeout=20), "test did not release compute"
        return original(
            settings, projections, capture=capture, dispositions=dispositions, evaluated_at=evaluated_at
        )

    monkeypatch.setattr(run_worker, "compute_candidate_run", compute)
    try:
        yield entered, release, calls
    finally:
        release.set()
