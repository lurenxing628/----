"""Single-slot 5-state resident runtime dispatches real HTTP runs, retries persist locks, and settles failures in memory."""

import json
import os
import threading
import time
from contextlib import closing, contextmanager, nullcontext
from unittest.mock import Mock

from core.infrastructure.database import get_connection
from core.infrastructure.maintenance_lock import MaintenanceWindowError, maintenance_window, reserve_maintenance_mutex
from core.services.system.system_maintenance_service import SystemMaintenanceService
from core.services.workbench.run import worker as run_worker
from core.services.workbench.run.worker import WorkbenchRunWorker
from data.repositories.system_config_repo import SystemConfigRepository
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.wb_run_support import SCHEDULING_BASE as BASE
from tests.workbench.wb_run_support import install_runtime as install
from tests.workbench.wb_run_support import job_case as _job_case  # noqa: F401
from tests.workbench.wb_run_support import owned_case as _owned_case  # noqa: F401
from tests.workbench.wb_run_support import paused_compute, wait_runtime_idle
from tests.workbench.wb_run_support import runtime_api as _runtime_api  # noqa: F401
from tests.workbench.wb_run_support import runtime_intent as intent
from web.bootstrap import workbench_run_runtime as run_runtime
from web.bootstrap.workbench_request_lifecycle import install_workbench_request_lifecycle
from web.bootstrap.workbench_run_runtime_lock import RunRuntimeLockProof


def _quick_busy_connection(path):
    """产品连接只等 20ms 锁：另一连接持锁时立刻得到真实的 SQLITE_BUSY，不等满默认的 5 秒。"""
    conn = get_connection(path)
    conn.execute("PRAGMA busy_timeout=20")
    return conn


def test_http_202_single_background_worker_real_engine_and_replay(runtime_api, monkeypatch):
    client, case, runtime = runtime_api
    value = intent(client, case)
    other = intent(client, case, key="runtime-request-00000002")
    with paused_compute(monkeypatch) as (entered, release, calls):
        response = client.post(BASE + "/runs", json=value)
        assert response.status_code == 202, response.get_json()
        body = response.get_json()
        ref = body["run_ref"]
        assert set(body) == {"ok", "result", "run_ref", "receipt_ref"}
        assert "data_context_ref" not in body and "dispatch_pending" not in body
        assert entered.wait(timeout=15)
        assert calls[0] != threading.get_ident()
        assert runtime.status["phase"] == "solving"

        # 求解期间 GET /runs/<ref> 纯内存命中且数据库零写入。
        running = client.get(BASE + "/runs/" + ref).get_json()["data"]
        assert running["state"] == "running" and running["result_persisted"] is False
        assert running["scope_summary"]["operation_count"] == 1
        assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs").fetchone()[0] == 0

        # 同键重放直接返回同一 (run_ref, receipt_ref)；不同键报 409 scheduling_busy。
        replay = client.post(BASE + "/runs", json=value)
        assert replay.status_code == 202 and replay.get_json() == body
        busy = client.post(BASE + "/runs", json=other)
        assert busy.status_code == 409 and busy.get_json()["error"]["code"] == "scheduling_busy"
        assert busy.get_json()["error"]["conflicts"] == [{"code": "scheduling_busy", "active_run_ref": ref}]

        release.set()
        assert wait_runtime_idle(runtime, 20)

    final = client.get(BASE + "/runs/" + ref).get_json()["data"]
    assert final["state"] == "complete" and final["result_persisted"] is True
    assert 1 <= len(final["candidates"]) <= 3 and len(calls) == 1
    assert case.conn.execute("SELECT run_seq FROM WorkbenchRunJobs WHERE run_ref=?", (ref,)).fetchone()[0] == 1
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
    assert runtime.status["phase"] == "idle" and runtime.ready is True

    # 首单落库释放槽位回到 idle 后，复用同一真实工作线程再次接第 2 单并顺排 run_seq=2。
    second = client.post(BASE + "/runs", json=other)
    assert second.status_code == 202, second.get_json()
    second_ref = second.get_json()["run_ref"]
    assert second_ref != ref
    assert wait_runtime_idle(runtime, 20)
    second_row = case.conn.execute(
        "SELECT state, run_seq FROM WorkbenchRunJobs WHERE run_ref=?", (second_ref,)
    ).fetchone()
    assert tuple(second_row) == ("complete", 2)
    assert runtime.status["phase"] == "idle" and runtime.ready is True


def test_compute_exception_settles_in_memory_with_zero_db_writes_and_warning_log(runtime_api, monkeypatch, caplog):
    client, case, runtime = runtime_api
    value = intent(client, case)

    def fail(*_args, **_kwargs):
        raise ValueError("BN explicit compute failure")

    monkeypatch.setattr(run_worker, "compute_prepared_run", fail)
    response = client.post(BASE + "/runs", json=value)
    assert response.status_code == 202
    accepted = response.get_json()
    ref = accepted["run_ref"]
    assert wait_runtime_idle(runtime, 15)

    final = client.get(BASE + "/runs/" + ref).get_json()["data"]
    assert final["state"] == "failed" and final["result_persisted"] is False
    assert final["error"]["code"] == "candidate_computation_failed"
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs").fetchone()[0] == 0
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunReceipts").fetchone()[0] == 0

    active, failures = runtime.session_runs()
    assert active is None and [item["run_ref"] for item in failures] == [ref]
    replay = client.post(BASE + "/runs", json=value)
    assert replay.status_code == 202 and replay.get_json() == accepted
    assert runtime.shutdown(timeout=15), runtime.status
    assert "排产未产出结果：" in caplog.text and ref in caplog.text and "BN explicit compute failure" in caplog.text


def test_shutdown_without_wait_returns_and_a_solving_run_settles_interrupted_in_memory(
    runtime_api, monkeypatch, caplog
):
    """正在求解的排产：shutdown(wait=False) 关掉求解宿主立即返回；worker 随后在内存环落成中断且零写库，shutdown(wait=True) 等其结束。"""
    client, case, runtime = runtime_api
    value = intent(client, case)
    with paused_compute(monkeypatch) as (entered, release, _calls):
        response = client.post(BASE + "/runs", json=value)
        assert response.status_code == 202
        ref = response.get_json()["run_ref"]
        assert entered.wait(timeout=15)
        assert runtime.shutdown(wait=False) is False
        release.set()
        assert runtime.shutdown(timeout=30), runtime.status

    mem = runtime.get_memory_run_status(ref)
    assert mem is not None
    assert mem["state"] == "interrupted" and mem["error"]["code"] == "run_interrupted"
    assert mem["result_persisted"] is False and mem["candidates"] == []
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs").fetchone()[0] == 0
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunReceipts").fetchone()[0] == 0
    assert runtime.status["reason"] == "runtime_shutdown"
    assert "排产未产出结果：" in caplog.text and ref in caplog.text


def test_delivered_solve_retries_persist_on_transient_sqlite_lock_without_recomputing(runtime_api, monkeypatch):
    """求解交付后 _persist 遇真实 SQLite 锁忙：不重算 Go，仅复用已准备结果重试短写事务落成完成态。"""
    client, case, runtime = runtime_api
    value = intent(client, case, key="persist-lock-retry-0001")
    compute_calls = []
    real_compute = run_worker.compute_prepared_run
    real_persist = WorkbenchRunWorker._persist

    with closing(open_test_connection(case.path)) as blocker:

        def counted_compute(business, *, run_ref, solve_host):
            compute_calls.append(run_ref)
            return real_compute(business, run_ref=run_ref, solve_host=solve_host)

        locked_once = [False]

        def locked_once_persist(self, bundle, conditions_archive_json, prepared, terminal):
            if not locked_once[0]:
                locked_once[0] = True
                blocker.execute("BEGIN EXCLUSIVE")
                threading.Timer(0.12, blocker.rollback).start()
            return real_persist(self, bundle, conditions_archive_json, prepared, terminal)

        monkeypatch.setattr(run_worker, "get_connection", _quick_busy_connection)
        monkeypatch.setattr(run_worker, "compute_prepared_run", counted_compute)
        monkeypatch.setattr(WorkbenchRunWorker, "_persist", locked_once_persist)
        response = client.post(BASE + "/runs", json=value)
        assert response.status_code == 202
        ref = response.get_json()["run_ref"]
        assert wait_runtime_idle(runtime, 20)

    assert compute_calls == [ref]
    row = case.conn.execute("SELECT state, run_seq FROM WorkbenchRunJobs WHERE run_ref=?", (ref,)).fetchone()
    assert tuple(row) == ("complete", 1)
    assert runtime.ready is True and not runtime._stop.is_set()


def test_persist_failure_leaves_zero_db_rows_and_allows_clean_shutdown(runtime_api, monkeypatch, caplog):
    """Phase 3 落盘遇只读库失败：因之前未写库，数据库保持零脏行；运行时在内存环落成失败后回到空闲并正常停机。"""
    client, case, runtime = runtime_api
    value = intent(client, case, key="persist-readonly-fail-01")
    real_persist = WorkbenchRunWorker._persist
    db_path = str(case.path)
    db_dir = str(case.path.parent)

    def readonly_persist(self, bundle, conditions_archive_json, prepared, terminal):
        os.chmod(db_path, 0o400)
        os.chmod(db_dir, 0o500)
        return real_persist(self, bundle, conditions_archive_json, prepared, terminal)

    monkeypatch.setattr(WorkbenchRunWorker, "_persist", readonly_persist)
    try:
        response = client.post(BASE + "/runs", json=value)
        assert response.status_code == 202
        ref = response.get_json()["run_ref"]
        assert wait_runtime_idle(runtime, 20)
        assert runtime.shutdown(wait=True, timeout=15) is True
    finally:
        os.chmod(db_dir, 0o700)
        os.chmod(db_path, 0o600)

    mem = runtime.get_memory_run_status(ref)
    assert mem is not None and mem["state"] == "failed" and mem["result_persisted"] is False
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs").fetchone()[0] == 0
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunReceipts").fetchone()[0] == 0
    assert "排产未产出结果：" in caplog.text and ref in caplog.text


def test_idle_maintenance_rearms_when_deferred_by_slot_or_maintenance_window_or_transient_lock(
    owned_case, monkeypatch, caplog
):
    """自动维护因活跃槽位、维护锁、维护窗被占用或短暂锁忙延后时保留/重设节流计时，不丢失通知也不炸停 worker。"""
    case = owned_case
    case.app.config["BACKUP_DIR"] = str(case.path.parent)
    case.app.config["BACKUP_KEEP_DAYS"] = 7
    SystemConfigRepository(case.conn).set("auto_backup_enabled", "yes")
    case.conn.commit()
    runtime = run_runtime.WorkbenchRunRuntime(case.app)
    runtime.proof = RunRuntimeLockProof(runtime.db_path, case.lock_payload)
    runtime._ready = True

    monkeypatch.setattr(
        run_runtime,
        "lookup_workbench_request_lifecycle",
        lambda _path: Mock(status={"active": False, "state": "accepting"}),
    )

    # 1. 存在活跃槽位时直接跳过维护，零写库。
    expired_at = time.monotonic() - SystemMaintenanceService.CHECK_THROTTLE_SECONDS - 1
    runtime._maintenance_requested_at = expired_at
    runtime._phase = "solving"
    runtime._run_idle_maintenance()
    assert case.conn.execute("SELECT COUNT(*) FROM SystemJobState").fetchone()[0] == 0
    runtime._phase = "idle"

    # 2. 宿主进入 draining 非 ready 态时直接跳过维护，零写库。
    runtime._maintenance_requested_at = time.monotonic() - SystemMaintenanceService.CHECK_THROTTLE_SECONDS - 1
    monkeypatch.setattr(run_runtime, "restore_host", lambda _app: Mock(static_status=lambda: {"state": "draining"}))
    runtime._run_idle_maintenance()
    assert case.conn.execute("SELECT COUNT(*) FROM SystemJobState").fetchone()[0] == 0

    # 3. 外层维护互斥锁活跃期间零写库；退锁后立即执行到期维护并落库（不丢待办、无需再等一轮节流）。
    ready_owner = Mock(automatic_maintenance=lambda: nullcontext(), static_status=lambda: {"state": "ready"})
    monkeypatch.setattr(run_runtime, "restore_host", lambda _app: ready_owner)
    runtime._maintenance_requested_at = time.monotonic() - SystemMaintenanceService.CHECK_THROTTLE_SECONDS - 1
    with reserve_maintenance_mutex(runtime.db_path) as reserved:
        assert reserved is True
        runtime._run_idle_maintenance()
        assert case.conn.execute("SELECT COUNT(*) FROM SystemJobState").fetchone()[0] == 0
    runtime._run_idle_maintenance()
    assert case.conn.execute("SELECT COUNT(*) FROM SystemJobState").fetchone()[0] > 0

    @contextmanager
    def busy_window():
        raise MaintenanceWindowError("busy", "数据库正在维护/恢复中，请稍后重试。")
        yield

    fake_owner = Mock(automatic_maintenance=busy_window, static_status=lambda: {"state": "ready"})
    monkeypatch.setattr(run_runtime, "restore_host", lambda _app: fake_owner)

    # 4. 另一连接持排他锁阻塞维护读库：重排节流计时且不报 Automatic maintenance failed。
    expired_at = time.monotonic() - SystemMaintenanceService.CHECK_THROTTLE_SECONDS - 1
    runtime._maintenance_requested_at = expired_at
    with caplog.at_level("ERROR"), closing(open_test_connection(case.path)) as other, monkeypatch.context() as patch:
        patch.setattr(run_runtime, "get_connection", _quick_busy_connection)
        other.execute("BEGIN EXCLUSIVE")
        runtime._run_idle_maintenance()
    assert runtime._maintenance_requested_at is not None and runtime._maintenance_requested_at > expired_at
    assert "Automatic maintenance failed" not in caplog.text

    # 5. 手动维护抢占维护窗抛 MaintenanceWindowError 时同样通过 request_maintenance_check 重排节流计时。
    expired_at = time.monotonic() - SystemMaintenanceService.CHECK_THROTTLE_SECONDS - 1
    runtime._maintenance_requested_at = expired_at

    def run_using_window(_conn, **kwargs):
        with kwargs["admission_window"]():
            raise AssertionError("busy maintenance window must not enter body")

    monkeypatch.setattr(SystemMaintenanceService, "run_if_due", staticmethod(run_using_window))
    runtime._run_idle_maintenance()
    assert runtime._maintenance_requested_at is not None and runtime._maintenance_requested_at > expired_at


def test_maintenance_window_rejects_new_accept_until_release(runtime_api):
    """外预留+内维护窗活跃期间新排产受理立返 503 service_unavailable；最外层预留释放后受理与求解照常完成。"""
    client, case, runtime = runtime_api
    value = intent(client, case, key="maint-window-accept-0001")

    with reserve_maintenance_mutex(runtime.db_path) as reserved:
        assert reserved is True
        with maintenance_window(runtime.db_path):
            inside = client.post(BASE + "/runs", json=value)
            assert inside.status_code == 503 and inside.get_json()["error"]["code"] == "service_unavailable"
        # 内层维护窗已退但外层预留仍持有：依旧拒绝新受理。
        outer = client.post(BASE + "/runs", json=value)
        assert outer.status_code == 503 and outer.get_json()["error"]["code"] == "service_unavailable"
        assert runtime.status["phase"] == "idle" and runtime.ready is True

    after = client.post(BASE + "/runs", json=value)
    assert after.status_code == 202, after.get_json()
    ref = after.get_json()["run_ref"]
    assert wait_runtime_idle(runtime, 20)
    assert case.conn.execute("SELECT state FROM WorkbenchRunJobs WHERE run_ref=?", (ref,)).fetchone()[0] == "complete"
    assert runtime.ready is True


def test_due_maintenance_waits_for_last_request_ticket_release_without_spinning(owned_case, monkeypatch):
    """到期自动维护遇活跃请求票不自旋，最后一张请求票释放时精确唤醒并执行一次维护。"""
    case = owned_case
    case.app.config["BACKUP_DIR"] = str(case.path.parent)
    case.app.config["BACKUP_KEEP_DAYS"] = 7
    SystemConfigRepository(case.conn).set("auto_backup_enabled", "yes")
    case.conn.commit()
    gate = install_workbench_request_lifecycle(case.app)
    runtime = install(case)
    ran = threading.Event()
    backups = set(case.path.parent.glob("aps_backup_*.db"))
    completed = 0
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
        nonlocal completed
        real_run_if_due(*args, **kwargs)
        completed += 1
        ran.set()

    fake_owner = Mock(
        static_status=lambda: {"state": "ready"},
        automatic_maintenance=lambda: nullcontext(),
    )

    monkeypatch.setattr(runtime._condition, "wait", tracked_wait)
    monkeypatch.setattr(SystemMaintenanceService, "run_if_due", staticmethod(tracked_run_if_due))
    monkeypatch.setattr(run_runtime, "restore_host", lambda _app: fake_owner)
    ticket = gate.admit(case.app)
    assert ticket is not None
    try:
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
    finally:
        if not ticket.finished:
            gate.release(ticket)
        assert runtime.shutdown(timeout=15)
        assert gate.shutdown(timeout=15)
    assert completed == 1
    created = set(case.path.parent.glob("aps_backup_*.db")).difference(backups)
    assert len(created) == 1 and created.pop().stat().st_size > 0
