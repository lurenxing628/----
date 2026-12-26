"""The host dispatches a real HTTP run and persists explicit worker failures."""

import json
import os
import subprocess
import sys
import threading
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest

from core.infrastructure.database import get_connection
from core.services.scheduler.schedule_lock import RUN_SCHEDULE_LOCK
from core.services.workbench.run import jobs as run_jobs
from core.services.workbench.run import worker as run_worker
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.services.workbench.run.worker_claim import RunClaimBusy
from tests._support.solve_host_support import solve_host as _solve_host  # noqa: F401
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.wb_run_support import SCHEDULING_BASE as BASE
from tests.workbench.wb_run_support import hold_sqlite_lock, paused_compute, wait_runtime_idle
from tests.workbench.wb_run_support import install_runtime as install
from tests.workbench.wb_run_support import job_case as _job_case  # noqa: F401
from tests.workbench.wb_run_support import owned_case as _owned_case  # noqa: F401
from tests.workbench.wb_run_support import runtime_api as _runtime_api  # noqa: F401
from tests.workbench.wb_run_support import runtime_intent as intent
from web.bootstrap import workbench_run_runtime as run_runtime
from web.bootstrap.workbench_run_runtime_lock import RunRuntimeLockProof


def _quick_busy_connection(path):
    """产品连接只等 20ms 锁：另一连接持锁时立刻得到真实的 SQLITE_BUSY，不等满默认的 5 秒。"""
    conn = get_connection(path)
    conn.execute("PRAGMA busy_timeout=20")
    return conn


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
        row["task_count"] for row in final["candidates"]
    )
    receipt = json.loads(
        case.conn.execute("SELECT result_json FROM WorkbenchRunReceipts WHERE run_ref=?", (ref,)).fetchone()[0]
    )
    selection = receipt["selection"]
    assert selection["selected_candidate_ref"] == next(
        row["candidate_ref"] for row in final["candidates"] if row["selected"]
    )
    assert set(selection["objective_winners"]) == set(selection["target_objectives"])
    assert set(selection["objective_winners"].values()) <= {row["candidate_ref"] for row in final["candidates"]}

    redundant_calls = []

    def forbidden(_worker, row, _capture, _facts):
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

    def fail(_self, _row, _capture, _facts):
        raise ValueError("BN explicit compute failure")

    monkeypatch.setattr(WorkbenchRunWorker, "_compute", fail)
    response = client.post(BASE + "/runs", json=value)
    ref = response.get_json()["run_ref"]
    assert response.status_code == 202 and wait_runtime_idle(runtime, 15)
    final = client.get(BASE + "/runs/" + ref).get_json()["data"]
    assert final["state"] == "failed"
    replay = client.post(BASE + "/runs", json=value)
    assert replay.get_json()["replayed"] is True
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs").fetchone()[0] == 1
    # 失败先落库，异常日志由外层线程随后写出。
    assert runtime.shutdown(timeout=15), runtime.status
    assert ref in caplog.text and "BN explicit compute failure" in caplog.text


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
    monkeypatch.setattr(
        WorkbenchRunWorker,
        "execute",
        lambda worker, run_ref, *, admit_claim: execute(worker, run_ref, admit_claim=admit_claim),
    )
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
                assert (
                    case.conn.execute("SELECT state FROM WorkbenchRunJobs WHERE run_ref=?", (ref,)).fetchone()[0]
                    == "complete"
                )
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
    execute, outcomes = WorkbenchRunWorker.execute, []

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

        monkeypatch.setattr(run_runtime, "get_connection", _quick_busy_connection)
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


def test_shutdown_without_wait_returns_and_a_claimed_run_settles_interrupted_before_its_solve(owned_case, monkeypatch):
    """已认领、还没开始求解的排产：shutdown(wait=False) 不等它就返回；它随后求解时宿主已关，在 worker 仍持有的排产锁内一步
    落成中断，shutdown(wait=True) 等它落盘。"""
    case = owned_case
    runtime = install(case)
    ref = case.accept("shutdown-while-computing")["run_ref"]
    with paused_compute(monkeypatch) as (entered, release, _calls):
        runtime.wake()
        assert entered.wait(timeout=15)
        assert runtime.shutdown(wait=False) is False
        release.set()
        assert runtime.shutdown(timeout=30), runtime.status
    state, result_json = case.conn.execute(
        "SELECT j.state, r.result_json FROM WorkbenchRunJobs j JOIN WorkbenchRunReceipts r USING (run_ref) "
        "WHERE j.run_ref=?",
        (ref,),
    ).fetchone()
    assert state == "interrupted" and json.loads(result_json)["error"]["code"] == "run_interrupted"
    assert runtime.status["reason"] == "runtime_shutdown"


def test_queue_lookup_transient_sqlite_lock_retries_without_stopping_worker(owned_case, monkeypatch):
    """另一连接持排他锁时队列扫描真实锁忙：退避重试，不触发 runtime_worker_stopped；放锁后照常排完排队的排产。"""
    import sqlite3

    case = owned_case
    original_next = run_runtime.WorkbenchRunRuntime._next_queued_run
    scans, scanned, busy = [], threading.Event(), threading.Event()

    def observed_next(runtime):
        try:
            found = original_next(runtime)
        except sqlite3.OperationalError as exc:
            scans.append(str(exc))
            busy.set()
            raise
        scans.append(found)
        scanned.set()
        return found

    monkeypatch.setattr(run_runtime.WorkbenchRunRuntime, "_next_queued_run", observed_next)
    runtime = install(case)
    waits, orig_wait = [], runtime._stop.wait

    def recorded_wait(backoff):
        waits.append(backoff)
        return orig_wait(backoff)

    monkeypatch.setattr(runtime._stop, "wait", recorded_wait)
    assert scanned.wait(timeout=5)
    ref = case.accept("queue-lock-retry-run-01")["run_ref"]
    # 回滚日志模式下 BEGIN IMMEDIATE 的保留锁不挡读，只有排他锁会让队列扫描的 SELECT 锁忙。
    with closing(open_test_connection(case.path)) as other, monkeypatch.context() as patch:
        patch.setattr(run_runtime, "get_connection", _quick_busy_connection)
        other.execute("BEGIN EXCLUSIVE")
        runtime.wake()
        assert busy.wait(timeout=5)
        other.rollback()
    assert wait_runtime_idle(runtime, 15)
    assert runtime.ready is True and runtime.status["reason"] == "ready"
    assert scans[0] is None and ref in scans
    retried = scans[1 : scans.index(ref)]
    assert retried and set(retried) == {"database is locked"}
    # 每次锁忙重试前都真的退避等待，而不是原地空转重扫。
    assert waits and all(w > 0 for w in waits), waits
    assert case.conn.execute("SELECT state FROM WorkbenchRunJobs WHERE run_ref=?", (ref,)).fetchone()[0] == "complete"
    assert runtime.shutdown(timeout=15)
    assert runtime.ready is False and runtime.status["closed"] is True


def test_idle_maintenance_rearms_when_deferred_by_queue_or_transient_lock(owned_case, monkeypatch, caplog):
    """自动维护因排产队列非空、维护窗被占用或短暂锁忙延后时保留/重设节流计时，不丢失通知也不炸停 worker。"""
    import time
    from contextlib import contextmanager

    from core.infrastructure.maintenance_lock import MaintenanceWindowError
    from core.services.system.system_maintenance_service import SystemMaintenanceService

    case = owned_case
    runtime = run_runtime.WorkbenchRunRuntime(case.app)
    runtime.proof = RunRuntimeLockProof(runtime.db_path, case.lock_payload)
    runtime._ready = True

    monkeypatch.setattr(
        run_runtime,
        "lookup_workbench_request_lifecycle",
        lambda _path: Mock(status={"active": False, "state": "accepting"}),
    )
    # 另一连接持排他锁：维护前的真实队列扫描锁忙，维护延后并重设节流计时。
    expired_at = time.monotonic() - SystemMaintenanceService.CHECK_THROTTLE_SECONDS - 1
    runtime._maintenance_requested_at = expired_at
    with closing(open_test_connection(case.path)) as other, monkeypatch.context() as patch:
        patch.setattr(run_runtime, "get_connection", _quick_busy_connection)
        other.execute("BEGIN EXCLUSIVE")
        runtime._run_idle_maintenance()
    assert runtime._maintenance_requested_at is not None and runtime._maintenance_requested_at > expired_at

    expired_at = time.monotonic() - SystemMaintenanceService.CHECK_THROTTLE_SECONDS - 1
    runtime._maintenance_requested_at = expired_at
    monkeypatch.setattr(runtime, "_next_queued_run", lambda: "queued-run-ref")
    runtime._run_idle_maintenance()
    assert runtime._maintenance_requested_at is not None and runtime._maintenance_requested_at > expired_at

    # 宿主进入 draining 非 ready 态时直接跳过维护，零写库。
    case.app.config["BACKUP_DIR"] = str(case.path.parent)
    case.app.config["BACKUP_KEEP_DAYS"] = 7
    monkeypatch.setattr(runtime, "_next_queued_run", lambda: None)
    runtime._maintenance_requested_at = time.monotonic() - SystemMaintenanceService.CHECK_THROTTLE_SECONDS - 1
    monkeypatch.setattr(run_runtime, "restore_host", lambda _app: Mock(static_status=lambda: {"state": "draining"}))
    runtime._run_idle_maintenance()
    assert case.conn.execute("SELECT COUNT(*) FROM SystemJobState").fetchone()[0] == 0

    @contextmanager
    def busy_window():
        raise MaintenanceWindowError("busy", "数据库正在维护/恢复中，请稍后重试。")
        yield

    fake_owner = Mock(automatic_maintenance=busy_window, static_status=lambda: {"state": "ready"})
    monkeypatch.setattr(run_runtime, "restore_host", lambda _app: fake_owner)

    # _next_queued_run 为空后，另一连接持排他锁阻塞 _plan 读库：验证 AppError 锁忙根因解包并重排节流计时。
    expired_at = time.monotonic() - SystemMaintenanceService.CHECK_THROTTLE_SECONDS - 1
    runtime._maintenance_requested_at = expired_at
    with caplog.at_level("ERROR"), closing(open_test_connection(case.path)) as other, monkeypatch.context() as patch:
        patch.setattr(run_runtime, "get_connection", _quick_busy_connection)
        other.execute("BEGIN EXCLUSIVE")
        runtime._run_idle_maintenance()
    assert runtime._maintenance_requested_at is not None and runtime._maintenance_requested_at > expired_at
    assert "Automatic maintenance failed" not in caplog.text

    # 另一连接持 BEGIN IMMEDIATE 写锁时，auto_receipt_cleanup 短写事务锁忙：不写失败日志与作业状态，重排节流计时。
    expired_at = time.monotonic() - SystemMaintenanceService.CHECK_THROTTLE_SECONDS - 1
    runtime._maintenance_requested_at = expired_at
    caplog.clear()
    with caplog.at_level("ERROR"), closing(open_test_connection(case.path)) as other, monkeypatch.context() as patch:
        patch.setattr(run_runtime, "get_connection", _quick_busy_connection)
        other.execute("BEGIN IMMEDIATE")
        runtime._run_idle_maintenance()
    assert runtime._maintenance_requested_at is not None and runtime._maintenance_requested_at > expired_at
    assert "自动清理命令回执失败" not in caplog.text
    assert (
        case.conn.execute(
            "SELECT COUNT(*) FROM SystemJobState WHERE job_key=?",
            (SystemMaintenanceService.JOB_AUTO_RECEIPT_CLEANUP,),
        ).fetchone()[0]
        == 0
    )
    assert (
        case.conn.execute(
            "SELECT COUNT(*) FROM OperationLogs WHERE error_code='auto_receipt_cleanup_failed'"
        ).fetchone()[0]
        == 0
    )

    # 手动维护抢占维护窗抛 MaintenanceWindowError 时同样通过 request_maintenance_check 重排节流计时。
    expired_at = time.monotonic() - SystemMaintenanceService.CHECK_THROTTLE_SECONDS - 1
    runtime._maintenance_requested_at = expired_at

    def run_using_window(_conn, **kwargs):
        with kwargs["admission_window"]():
            raise AssertionError("busy maintenance window must not enter body")

    monkeypatch.setattr(SystemMaintenanceService, "run_if_due", staticmethod(run_using_window))
    runtime._run_idle_maintenance()
    assert runtime._maintenance_requested_at is not None and runtime._maintenance_requested_at > expired_at


def test_maintenance_window_defers_claim_and_exit_wakes_worker(owned_case, monkeypatch):
    """外预留+内维护窗活跃期间不认领排队任务、不自旋查队；仅最外层预留释放后唤醒并完成排产。"""
    from core.infrastructure.maintenance_lock import maintenance_window, reserve_maintenance_mutex

    case = owned_case
    runtime = install(case)
    scans = []
    initial_scanned = threading.Event()
    orig_next_queued = runtime._next_queued_run

    def tracked_next_queued():
        result = orig_next_queued()
        scans.append(result)
        initial_scanned.set()
        return result

    untimed_waits = []
    entered_untimed_wait = threading.Event()
    orig_wait = runtime._condition.wait

    def tracked_wait(timeout=None):
        if timeout is None:
            untimed_waits.append(None)
            entered_untimed_wait.set()
        return orig_wait(timeout=timeout)

    monkeypatch.setattr(runtime, "_next_queued_run", tracked_next_queued)
    monkeypatch.setattr(runtime._condition, "wait", tracked_wait)
    try:
        # 触发一次空队列扫描，确保 worker 已稳定进入无超时条件休眠。
        runtime.wake()
        assert initial_scanned.wait(timeout=5)
        assert entered_untimed_wait.wait(timeout=5)

        ref = case.accept("maint-defer-claim-0001")["run_ref"]
        scans.clear()
        entered_untimed_wait.clear()

        with reserve_maintenance_mutex(runtime.db_path) as reserved:
            assert reserved is True
            with maintenance_window(runtime.db_path):
                runtime.wake()
                assert entered_untimed_wait.wait(timeout=5)
            # 内层维护窗已退但外层预留仍持有：绝不提前唤醒，也绝不自旋查队。
            waits_after_inner = len(untimed_waits)
            entered_untimed_wait.clear()
            assert not entered_untimed_wait.wait(0.15)
            assert len(untimed_waits) == waits_after_inner
            assert scans == []
            # 外层预留期间再次 wake 也只回无超时条件休眠，零查队。
            runtime.wake()
            assert entered_untimed_wait.wait(timeout=5)
            assert scans == []
            assert (
                case.conn.execute("SELECT state FROM WorkbenchRunJobs WHERE run_ref=?", (ref,)).fetchone()[0]
                == "queued"
            )
            assert runtime.ready is True

        assert wait_runtime_idle(runtime, 20)
        assert (
            case.conn.execute("SELECT state FROM WorkbenchRunJobs WHERE run_ref=?", (ref,)).fetchone()[0] == "complete"
        )
        assert runtime.ready is True
    finally:
        assert runtime.shutdown(timeout=15)


_A01_SETTLEMENT_FAILURE_SUBPROCESS = """
import json, os, sys
from pathlib import Path

db_path, backup_dir, runtime_dir = sys.argv[1], sys.argv[2], sys.argv[3]
os.makedirs(os.path.dirname(db_path), exist_ok=True)
os.makedirs(backup_dir, exist_ok=True)
os.makedirs(runtime_dir, exist_ok=True)

from core.services.workbench.run.worker import WorkbenchRunWorker
from data.repositories.system_config_repo import SystemConfigRepository
from tests.workbench.wb_run_support import _make_disk_job_case
from web.bootstrap import factory as factory_mod
from web.bootstrap.launcher_paths import current_runtime_owner
from web.bootstrap.launcher_processes import current_process_executable
from web.bootstrap.launcher_runtime_lock import acquire_runtime_lock
from web.bootstrap.workbench_run_runtime import (
    install_workbench_run_runtime,
    stop_workbench_runs_for_database,
)

case, conn = _make_disk_job_case(Path(db_path), app_name="a01_settlement_sub")
with conn:
    SystemConfigRepository(conn).set("auto_backup_enabled", "yes")

case.app.config.update(
    DATABASE_PATH=db_path,
    BACKUP_DIR=backup_dir,
    BACKUP_KEEP_DAYS=7,
    DEBUG=False,
)
factory_mod._register_exit_backup(case.app)
lock_payload = acquire_runtime_lock(
    runtime_dir,
    owner=current_runtime_owner(),
    exe_path=current_process_executable(),
    db_path=db_path,
)
orig_persist = WorkbenchRunWorker._persist


def readonly_before_persist(self, prepared, terminal):
    os.chmod(db_path, 0o400)
    os.chmod(os.path.dirname(db_path), 0o500)
    return orig_persist(self, prepared, terminal)


WorkbenchRunWorker._persist = readonly_before_persist
runtime = install_workbench_run_runtime(case.app, runtime_lock=lock_payload)
assert runtime.ready, runtime.status
with case.app.app_context():
    ref = case.accept("a01-settlement-failure-001")["run_ref"]
conn.close()
runtime.wake()
assert runtime._thread is not None
runtime._thread.join(timeout=30)
assert not runtime._thread.is_alive()

first_shutdown = runtime.shutdown(wait=True, timeout=5)
second_shutdown = runtime.shutdown(wait=True, timeout=5)
stop_for_db = stop_workbench_runs_for_database(db_path)
print(
    json.dumps(
        {
            "run_ref": ref,
            "first_shutdown": first_shutdown,
            "second_shutdown": second_shutdown,
            "stop_for_db": stop_for_db,
        }
    ),
    flush=True,
)
"""


def test_settlement_failure_blocks_repeated_shutdown_and_real_atexit_backup(tmp_path):
    """已交付求解但落库与对账均失败时保留注册表凭据：重复停机、按库停机与真实 atexit 退出备份一致拒绝。"""
    sub_root = tmp_path / "a01_sub"
    db_dir = sub_root / "db"
    db_path = db_dir / "aps.db"
    backup_dir = sub_root / "backups"
    runtime_dir = sub_root / "launcher"
    log_dir = sub_root / "logs"

    env = dict(os.environ)
    env["APS_LOG_DIR"] = str(log_dir)
    repo_root = str(Path(__file__).resolve().parents[2])
    try:
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                _A01_SETTLEMENT_FAILURE_SUBPROCESS,
                str(db_path),
                str(backup_dir),
                str(runtime_dir),
            ],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert completed.returncode == 0, completed.stderr
        payload = json.loads(completed.stdout.strip().splitlines()[-1])
        assert payload["first_shutdown"] is False
        assert payload["second_shutdown"] is False
        assert payload["stop_for_db"] is False
        # 真实 atexit 退出备份不得把未结算的脏 running 库落盘。
        assert sorted(p.name for p in backup_dir.glob("aps_backup_*_exit.db")) == []
    finally:
        if db_dir.exists():
            os.chmod(str(db_dir), 0o700)
        if db_path.exists():
            os.chmod(str(db_path), 0o600)

    with closing(get_connection(str(db_path))) as conn:
        state = conn.execute("SELECT state FROM WorkbenchRunJobs WHERE run_ref=?", (payload["run_ref"],)).fetchone()[0]
        receipts = conn.execute(
            "SELECT COUNT(*) FROM WorkbenchRunReceipts WHERE run_ref=?", (payload["run_ref"],)
        ).fetchone()[0]
    assert state == "running" and receipts == 0


def test_delivered_solve_retries_persist_on_transient_sqlite_lock_without_recomputing(owned_case, monkeypatch):
    """求解交付后 _persist 遇真实 SQLite 锁忙：不重算 Go，仅复用已准备结果重试短写事务落成完成态。"""
    case = owned_case
    ref = case.accept("persist-lock-retry-0001")["run_ref"]
    runtime = run_runtime.WorkbenchRunRuntime(case.app)
    runtime.proof = RunRuntimeLockProof(runtime.db_path, case.lock_payload)
    compute_calls = []
    real_compute = WorkbenchRunWorker._compute
    real_persist = WorkbenchRunWorker._persist

    with closing(open_test_connection(case.path)) as blocker:

        def counted_compute(self, row, capture, facts):
            compute_calls.append(row["run_ref"])
            return real_compute(self, row, capture, facts)

        def locked_once_persist(self, prepared, terminal):
            blocker.execute("BEGIN EXCLUSIVE")
            threading.Timer(0.12, blocker.rollback).start()
            return real_persist(self, prepared, terminal)

        monkeypatch.setattr(run_runtime, "get_connection", _quick_busy_connection)
        monkeypatch.setattr(WorkbenchRunWorker, "_compute", counted_compute)
        monkeypatch.setattr(WorkbenchRunWorker, "_persist", locked_once_persist)
        runtime._execute(ref)

    assert compute_calls == [ref]
    assert case.conn.execute("SELECT state FROM WorkbenchRunJobs WHERE run_ref=?", (ref,)).fetchone()[0] == "complete"
    assert not runtime._stop.is_set()


def test_due_maintenance_waits_for_last_request_ticket_release_without_spinning(owned_case, monkeypatch):
    """到期自动维护遇活跃请求票不自旋，最后一张请求票释放时精确唤醒并执行一次维护。"""
    import time

    from core.services.system.system_maintenance_service import SystemMaintenanceService
    from web.bootstrap.workbench_request_lifecycle import install_workbench_request_lifecycle

    case = owned_case
    case.app.config["BACKUP_DIR"] = str(case.path.parent)
    case.app.config["BACKUP_KEEP_DAYS"] = 7
    gate = install_workbench_request_lifecycle(case.app)
    runtime = install(case)
    ran = threading.Event()
    wait_timeouts = []
    entered_untimed_wait = threading.Event()
    orig_wait = runtime._condition.wait

    def tracked_wait(timeout=None):
        wait_timeouts.append(timeout)
        if timeout is None:
            entered_untimed_wait.set()
        return orig_wait(timeout=timeout)

    real_run_if_due = SystemMaintenanceService.run_if_due

    def tracked_run_if_due(*args, **kwargs):
        try:
            real_run_if_due(*args, **kwargs)
        finally:
            ran.set()

    def forbidden_automatic_maintenance():
        raise AssertionError("default receipt cleanup must not enter automatic_maintenance")

    fake_owner = Mock(
        static_status=lambda: {"state": "ready"},
        automatic_maintenance=forbidden_automatic_maintenance,
    )

    monkeypatch.setattr(runtime._condition, "wait", tracked_wait)
    monkeypatch.setattr(SystemMaintenanceService, "run_if_due", staticmethod(tracked_run_if_due))
    monkeypatch.setattr(run_runtime, "restore_host", lambda _app: fake_owner)
    ticket = gate.admit(case.app)
    assert ticket is not None
    try:
        # 先确认 worker 处于无超时空闲等待，再注入到期维护时间。
        runtime.wake()
        assert entered_untimed_wait.wait(timeout=5)
        entered_untimed_wait.clear()
        with runtime._condition:
            runtime._maintenance_requested_at = time.monotonic() - SystemMaintenanceService.CHECK_THROTTLE_SECONDS - 1
            runtime._condition.notify()
        # 到期维护遇到活跃请求票后立即进入无超时条件等待，绝不自旋。
        assert entered_untimed_wait.wait(timeout=5)
        waits_while_held = len(wait_timeouts)
        assert wait_timeouts[-1] is None
        assert not ran.wait(0.15)
        assert len(wait_timeouts) == waits_while_held
        gate.release(ticket)
        assert ran.wait(5.0)
        receipt_row = case.conn.execute(
            "SELECT last_run_detail FROM SystemJobState WHERE job_key=?",
            (SystemMaintenanceService.JOB_AUTO_RECEIPT_CLEANUP,),
        ).fetchone()
        assert receipt_row is not None and receipt_row[0] is not None
        receipt_detail = json.loads(receipt_row[0])
        assert receipt_detail["status"] == "skipped" and receipt_detail["deleted_count"] == 0
        assert "error" not in receipt_detail
    finally:
        if not ticket.finished:
            gate.release(ticket)
        assert runtime.shutdown(timeout=15)
        assert gate.shutdown(timeout=15)
