"""The host dispatches a real HTTP run and persists explicit worker failures."""

import json
import threading
from contextlib import closing
from unittest.mock import Mock

import pytest

from core.services.scheduler.schedule_lock import RUN_SCHEDULE_LOCK
from core.services.workbench.run import jobs as run_jobs
from core.services.workbench.run import worker as run_worker
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.services.workbench.run.worker_claim import RunClaimBusy
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.run_jobs_support import job_case as _job_case  # noqa: F401
from tests.workbench.run_runtime_support import (
    BASE,
    hold_sqlite_lock,
    install,
    intent,
    paused_compute,
    wait_runtime_idle,
)
from tests.workbench.run_runtime_support import owned_case as _owned_case  # noqa: F401
from tests.workbench.run_runtime_support import runtime_api as _runtime_api  # noqa: F401
from web.bootstrap import workbench_run_runtime as run_runtime
from web.bootstrap.workbench_run_runtime_lock import RunRuntimeLockProof


def test_http_202_single_background_worker_real_engine_and_replay(runtime_api, monkeypatch):
    client, case, runtime = runtime_api
    value = intent(client, case)
    with paused_compute(monkeypatch) as (entered, release, calls):
        response = client.post(BASE + "/runs", json=value)
        assert response.status_code == 202, response.get_json()
        ref = response.get_json()["run_ref"]
        assert "data_context_ref" not in response.get_json()
        assert "dispatch_pending" not in response.get_json()
        assert entered.wait(timeout=15)
        assert calls[0] != threading.get_ident()
        assert client.get(BASE + "/runs/" + ref).get_json()["data"]["state"] == "running"
        assert client.post(BASE + "/runs", json=value).get_json()["replayed"] is True
        for _ in range(10):
            runtime.wake()
        release.set()
        assert wait_runtime_idle(runtime, 20)
    final = client.get(BASE + "/runs/" + ref).get_json()["data"]
    assert final["state"] == "complete" and final["result_persisted"]
    assert 1 <= len(final["candidates"]) <= 3 and len(calls) == 1
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunCandidateTasks").fetchone()[0] == sum(
        row["task_count"] for row in final["candidates"])
    receipt = json.loads(case.conn.execute(
        "SELECT result_json FROM WorkbenchRunReceipts WHERE run_ref=?", (ref,)).fetchone()[0])
    selection = receipt["selection"]
    assert selection["selected_candidate_ref"] == next(row["candidate_ref"] for row in final["candidates"] if row["selected"])
    assert set(selection["objective_winners"]) == set(selection["target_objectives"])
    assert set(selection["objective_winners"].values()) <= {row["candidate_ref"] for row in final["candidates"]}

    redundant_calls = []

    def forbidden(_worker, row):
        redundant_calls.append(row["run_ref"])
        raise AssertionError("terminal run must not compute again")

    monkeypatch.setattr(WorkbenchRunWorker, "_compute", forbidden)
    scanned = threading.Event()
    original_next_queued = runtime._next_queued_run

    def tracked_next_queued():
        result = original_next_queued()
        scanned.set()
        return result

    monkeypatch.setattr(runtime, "_next_queued_run", tracked_next_queued)
    runtime.wake()
    assert scanned.wait(timeout=5)
    assert wait_runtime_idle(runtime, 5)
    assert redundant_calls == []
    assert runtime.ready is True


def test_compute_exception_is_logged_with_original_ref_and_durable_failure(runtime_api, monkeypatch, caplog):
    client, case, runtime = runtime_api
    value = intent(client, case)

    def fail(_self, _row):
        raise ValueError("BN explicit compute failure")

    monkeypatch.setattr(WorkbenchRunWorker, "_compute", fail)
    response = client.post(BASE + "/runs", json=value)
    ref = response.get_json()["run_ref"]
    assert response.status_code == 202 and wait_runtime_idle(runtime, 15)
    final = client.get(BASE + "/runs/" + ref).get_json()["data"]
    assert final["state"] == "failed"
    assert ref in caplog.text and "BN explicit compute failure" in caplog.text
    replay = client.post(BASE + "/runs", json=value)
    assert replay.get_json()["replayed"] is True
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs").fetchone()[0] == 1


def test_schedule_lock_wait_skips_connections_and_reads_until_release_or_stop(owned_case, monkeypatch):
    case = owned_case
    release_ref = case.accept("lock-release-request-0001")["run_ref"]
    stop_ref = case.accept("lock-stop-request-0000001")["run_ref"]
    runtime = run_runtime.WorkbenchRunRuntime(case.app)
    runtime.proof = RunRuntimeLockProof(runtime.db_path, case.lock_payload)

    class ControlledLock:
        def __init__(self):
            self.lock = threading.Lock()
            self.waits = 0
            self.waited = threading.Event()

        def acquire(self, *args, **kwargs):
            acquired = self.lock.acquire(*args, **kwargs)
            if kwargs.get("timeout") == 0.1 and not acquired:
                self.waits += 1
                if self.waits >= 3:
                    self.waited.set()
            return acquired

        def release(self):
            self.lock.release()

    lock = ControlledLock()
    connect = Mock(wraps=run_runtime.get_connection)
    read = Mock(wraps=run_jobs.read_run_head)
    execute = Mock(wraps=WorkbenchRunWorker.execute)
    verify = Mock(wraps=runtime._verify)
    monkeypatch.setattr(run_runtime, "RUN_SCHEDULE_LOCK", lock)
    monkeypatch.setattr(run_worker, "RUN_SCHEDULE_LOCK", lock)
    monkeypatch.setattr(run_runtime, "get_connection", connect)
    monkeypatch.setattr(run_jobs, "read_run_head", read)
    monkeypatch.setattr(WorkbenchRunWorker, "execute",
                        lambda worker, run_ref, *, admit_claim: execute(worker, run_ref, admit_claim=admit_claim))
    monkeypatch.setattr(runtime, "_verify", verify)
    errors = []

    def dispatch():
        try:
            runtime._execute(ref)
        except Exception as exc:
            errors.append(exc)

    # Repeated real timeout cycles must stay ahead of ownership checks and DB reads.
    for stop, ref in ((False, release_ref), (True, stop_ref)):
        lock.waits = 0
        lock.waited.clear()
        before = (connect.call_count, read.call_count, execute.call_count, verify.call_count)
        assert lock.acquire(blocking=False)
        held = True
        thread = threading.Thread(target=dispatch, daemon=True)
        thread.start()
        try:
            assert lock.waited.wait(timeout=5)
            waiting = (connect.call_count, read.call_count, execute.call_count, verify.call_count)
            print(f"R08 waiting stop={stop} cycles={lock.waits} counts={waiting}")
            assert waiting == before
            if stop:
                runtime._stop.set()
                thread.join(timeout=1)
                assert not thread.is_alive()
                assert (connect.call_count, read.call_count, execute.call_count, verify.call_count) == before
                row = case.conn.execute("SELECT state FROM WorkbenchRunJobs WHERE run_ref=?", (ref,)).fetchone()
                assert tuple(row) == ("queued",)
            else:
                held = False
                lock.release()
                thread.join(timeout=15)
                assert not thread.is_alive()
                assert (connect.call_count, read.call_count, execute.call_count, verify.call_count) == (1, 0, 1, 1)
                assert case.conn.execute("SELECT state FROM WorkbenchRunJobs WHERE run_ref=?", (ref,)).fetchone()[0] == "complete"
            assert errors == []
        finally:
            if held:
                lock.release()
            thread.join(timeout=15)
        returned = (connect.call_count, read.call_count, execute.call_count, verify.call_count)
        print(f"R08 returned stop={stop} counts={returned}")


@pytest.mark.parametrize("lock", ["write", "read"])
def test_busy_claim_retries_after_a_fresh_connection_reads_it_queued(owned_case, monkeypatch, caplog, lock):
    """BEGIN 或 COMMIT 锁忙的认领不进对账、不判中断：下一轮新连接读到任务仍在排队，重新认领并算完。"""
    case = owned_case
    ref = case.accept("busy-claim-retry-run-01")["run_ref"]
    runtime = run_runtime.WorkbenchRunRuntime(case.app)
    runtime.proof = RunRuntimeLockProof(runtime.db_path, case.lock_payload)
    connect, execute, outcomes = run_runtime.get_connection, WorkbenchRunWorker.execute, []

    def quick_busy_connection(path):
        conn = connect(path)
        conn.execute("PRAGMA busy_timeout=20")
        return conn

    with closing(open_test_connection(case.path)) as other:
        hold_sqlite_lock(other, lock)

        def observed_execute(worker, run_ref, *, admit_claim):
            try:
                result = execute(worker, run_ref, admit_claim=admit_claim)
            except RunClaimBusy:
                outcomes.append("busy")
                other.rollback()
                raise
            outcomes.append("executed")
            return result

        monkeypatch.setattr(run_runtime, "get_connection", quick_busy_connection)
        monkeypatch.setattr(WorkbenchRunWorker, "execute", observed_execute)
        runtime._execute(ref)
    assert outcomes == ["busy", "executed"]
    assert case.conn.execute("SELECT state FROM WorkbenchRunJobs WHERE run_ref=?", (ref,)).fetchone()[0] == "complete"
    assert "claim busy; a fresh read decides the retry: run_ref=" + ref + " attempt=2" in caplog.text
    assert not runtime._stop.is_set()


def test_shutdown_return_leaves_a_dispatch_already_past_the_lock_probe_unclaimed(owned_case, monkeypatch):
    """恢复先 shutdown(wait=False) 再排空：它返回后，已读到任务排队、正要认领的派发线程不再认领，任务留给下次启动对账。"""
    case = owned_case
    runtime = install(case)
    ref = case.accept("shutdown-before-claim-01")["run_ref"]
    reached, release = threading.Event(), threading.Event()

    class ClaimPausedLock:
        """The worker's own scheduler-lock acquisition, its last step before the claim, waits for the test."""

        def acquire(self, blocking):
            reached.set()
            assert release.wait(timeout=15)
            return RUN_SCHEDULE_LOCK.acquire(blocking)

        def release(self):
            RUN_SCHEDULE_LOCK.release()

    monkeypatch.setattr(run_worker, "RUN_SCHEDULE_LOCK", ClaimPausedLock())
    runtime.wake()
    assert reached.wait(timeout=15)
    assert runtime.shutdown(wait=False) is False
    release.set()
    assert runtime.join(timeout=15), runtime.status
    row = case.conn.execute("SELECT state,started_at FROM WorkbenchRunJobs WHERE run_ref=?", (ref,)).fetchone()
    assert tuple(row) == ("queued", None)


def test_shutdown_without_wait_returns_while_a_claimed_run_computes(owned_case, monkeypatch):
    """已认领的排产照常算完：shutdown(wait=False) 不等计算就返回，shutdown(wait=True) 等它把结果落盘。"""
    case = owned_case
    runtime = install(case)
    ref = case.accept("shutdown-while-computing")["run_ref"]
    with paused_compute(monkeypatch) as (entered, release, _calls):
        runtime.wake()
        assert entered.wait(timeout=15)
        assert runtime.shutdown(wait=False) is False
        release.set()
        assert runtime.shutdown(timeout=30), runtime.status
    assert case.conn.execute("SELECT state FROM WorkbenchRunJobs WHERE run_ref=?", (ref,)).fetchone()[0] == "complete"


def test_worker_failure_reuses_already_loaded_job_row_without_rereading_capture(owned_case, monkeypatch):
    from contextlib import nullcontext
    from datetime import datetime

    from core.services.workbench.facts.candidate_store import CandidateStore

    case = owned_case
    ref = case.accept("worker-failure-reuse-row-01")["run_ref"]

    def explode(*_args, **_kwargs):
        raise RuntimeError("boom during compute")

    def forbid_capture(_self, _run_ref):
        raise AssertionError("CandidateStore.capture must not re-read WorkbenchRunJobs on parent failure")

    monkeypatch.setattr(CandidateStore, "capture", forbid_capture)
    worker = WorkbenchRunWorker(case.conn, clock=datetime.now, compute_runner=explode)
    with pytest.raises(RuntimeError, match="boom during compute"):
        worker.execute(ref, admit_claim=nullcontext(True))
    row = case.conn.execute("SELECT state FROM WorkbenchRunJobs WHERE run_ref=?", (ref,)).fetchone()
    assert tuple(row) == ("failed",)


def test_queue_lookup_transient_sqlite_lock_retries_without_stopping_worker(owned_case, monkeypatch):
    """队列扫描遇短暂 SQLite 锁忙时退避重试，不触发 runtime_worker_stopped，且能完成排队排产。"""
    import sqlite3

    case = owned_case
    runtime = install(case)
    ref = case.accept("queue-lock-retry-run-01")["run_ref"]
    original_next = runtime._next_queued_run
    attempts = []

    def flaky_next():
        attempts.append(len(attempts) + 1)
        if len(attempts) <= 2:
            raise sqlite3.OperationalError("database is locked")
        return original_next()

    monkeypatch.setattr(runtime, "_next_queued_run", flaky_next)
    runtime.wake()
    assert wait_runtime_idle(runtime, 15)
    assert runtime.ready is True and runtime.status["reason"] == "ready"
    assert len(attempts) >= 3
    assert case.conn.execute("SELECT state FROM WorkbenchRunJobs WHERE run_ref=?", (ref,)).fetchone()[0] == "complete"
    assert runtime.shutdown(timeout=15)
    assert runtime.ready is False and runtime.status["closed"] is True


def test_idle_maintenance_rearms_when_deferred_by_queue_or_transient_lock(owned_case, monkeypatch):
    """自动维护因排产队列非空、维护窗被占用或短暂锁忙延后时保留/重设节流计时，不丢失通知也不炸停 worker。"""
    import sqlite3
    import time
    from contextlib import contextmanager

    from core.infrastructure.maintenance_lock import MaintenanceWindowError
    from core.services.system.system_maintenance_service import SystemMaintenanceService

    case = owned_case
    runtime = run_runtime.WorkbenchRunRuntime(case.app)
    assert not hasattr(runtime, "_rearm_maintenance_check")
    runtime.proof = RunRuntimeLockProof(runtime.db_path, case.lock_payload)
    runtime._ready = True
    runtime._maintenance_requested_at = time.monotonic() - SystemMaintenanceService.CHECK_THROTTLE_SECONDS - 1

    monkeypatch.setattr(run_runtime, "lookup_workbench_request_lifecycle",
                        lambda _path: Mock(status={"active": False, "state": "accepting"}))
    monkeypatch.setattr(runtime, "_next_queued_run", lambda: "queued-run-ref")
    runtime._run_idle_maintenance()
    assert runtime._maintenance_requested_at is not None

    runtime._maintenance_requested_at = time.monotonic() - SystemMaintenanceService.CHECK_THROTTLE_SECONDS - 1

    def locked_next():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(runtime, "_next_queued_run", locked_next)
    runtime._run_idle_maintenance()
    assert runtime._maintenance_requested_at is not None

    # 手动维护抢占维护窗抛 MaintenanceWindowError 时同样通过 request_maintenance_check 重排节流计时。
    case.app.config["BACKUP_DIR"] = str(case.path.parent)
    case.app.config["BACKUP_KEEP_DAYS"] = 7
    runtime._maintenance_requested_at = time.monotonic() - SystemMaintenanceService.CHECK_THROTTLE_SECONDS - 1
    monkeypatch.setattr(runtime, "_next_queued_run", lambda: None)

    @contextmanager
    def busy_window():
        raise MaintenanceWindowError("busy", "数据库正在维护/恢复中，请稍后重试。")
        yield

    fake_owner = Mock(automatic_maintenance=busy_window)
    monkeypatch.setattr(run_runtime, "restore_host", lambda _app: fake_owner)

    def run_using_window(_conn, **kwargs):
        with kwargs["admission_window"]():
            raise AssertionError("busy maintenance window must not enter body")

    monkeypatch.setattr(SystemMaintenanceService, "run_if_due", staticmethod(run_using_window))
    runtime._run_idle_maintenance()
    assert runtime._maintenance_requested_at is not None
