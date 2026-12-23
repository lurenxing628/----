"""真实计算下排产运行的求解进程生命周期（验收场景 5）。

五分厂样板库（93 批 858 工序）副本上装好真实工厂应用、运行锁、排产运行时与恢复宿主（``system_api``），经真实路由受理一次
improve + 深入档排产：worker 用运行时唯一的 ``SolveHost`` 跑真实 ``compute_candidate_run`` 与 aps-solver（本机一次求解约 3 秒、
几十帧进度），结果照常准备、落库。逐格核对：运行中状态查询的流式进度与零业务写入；交付确认前停机（``shutdown(wait=True/False)``
与系统恢复排空）强杀求解进程、在排产锁内一步落成中断；交付确认后停机不打断结果准备与落库；看门狗超时（含紧随其后的关闭）与
外部强杀都落成失败。需要确定窗口时只用包装真实函数的闸门暂停或记录，不替换任何计算。
"""

import json
import os
import re
import shutil
import signal
import sqlite3
import sys
import threading
import time

import pytest

from core.infrastructure import solve_host as solve_host_module
from core.infrastructure.kernel_session import solver_binary_path
from core.infrastructure.solve_host import SOLVE_STAGE_CODES, SolveHost
from core.services.scheduler.schedule_lock import RUN_SCHEDULE_LOCK
from core.services.workbench.run import worker as run_worker
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.solve_host_support import wait_solve_progress
from tests._support.wufenchang_business import (
    SKIP_WITHOUT_WUFENCHANG_DEMO,
    build_wufenchang_database,
    open_database,
    stored_settings,
)
from tests.workbench.wb_web_api_support import system_api as _system_api  # noqa: F401

pytestmark = SKIP_WITHOUT_WUFENCHANG_DEMO

BASE = "/api/workbench/v1/scheduling"
# 宿主强杀（``Popen.kill``）与外部强杀（``os.kill``）后求解进程记下的退出码。
_KILLED = 1 if sys.platform == "win32" else -signal.SIGKILL
_EXTERNAL_KILL = signal.SIGTERM if sys.platform == "win32" else signal.SIGKILL
_EXTERNALLY_KILLED = int(signal.SIGTERM) if sys.platform == "win32" else -signal.SIGKILL
_WRITE_SQL = re.compile(r"\s*(INSERT|UPDATE|DELETE|REPLACE)\b", re.IGNORECASE)
_RUN_STATE_SQL = re.compile(r"\s*UPDATE WorkbenchRunJobs\b")


@pytest.fixture(scope="module")
def wufenchang_template(tmp_path_factory):
    return build_wufenchang_database(tmp_path_factory.mktemp("wufenchang"))


@pytest.fixture
def db_path(wufenchang_template, tmp_path):
    """覆盖共享的 ``db_path``：``db_env`` 与它之上的真实宿主装配（``system_api``）落在样板库的一份副本上。"""
    path = tmp_path / "aps.db"
    shutil.copyfile(wufenchang_template, path)
    return str(path)


@pytest.fixture
def solver_children(monkeypatch):
    """求解宿主拉起的每个 aps-solver 子进程：照常经真实 ``launch_kernel`` 拉起，只记下句柄；内核用已编译好的那份。"""
    monkeypatch.setenv("APS_SOLVER_BIN", solver_binary_path())
    children = []
    launch = solve_host_module.launch_kernel

    def recording_launch(*args, **kwargs):
        child = launch(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(solve_host_module, "launch_kernel", recording_launch)
    return children


def _accept(api, key):
    """经真实路由做排产检查、受理预览与受理（全部批次、深入档）；受理即唤醒运行时 worker。"""
    with open_database(api.database) as conn:
        settings = dict(stored_settings(conn), search_depth_tier="deep")
    checked = api.client.post(BASE + "/preflight", json=settings)
    assert checked.status_code == 200, checked.get_json()
    input_ref = checked.get_json()["data"]["input_ref"]
    preview = api.client.post(BASE + "/runs/preview", json={"input_ref": input_ref})
    assert preview.status_code == 200, preview.get_json()
    token = preview.get_json()["data"]["write_context"]["write_token"]
    accepted = api.client.post(BASE + "/runs", json={"input_ref": input_ref, "write_token": token, "request_key": key})
    assert accepted.status_code == 202, accepted.get_json()
    return accepted.get_json()["run_ref"]


def _run_state(path, run_ref):
    """运行的终态、回执与已存候选数（``path`` 可以是现库，也可以是恢复前保护副本）。"""
    with open_database(path) as conn:
        state, result_json = conn.execute(
            "SELECT j.state, r.result_json FROM WorkbenchRunJobs j JOIN WorkbenchRunReceipts r USING (run_ref) "
            "WHERE j.run_ref=?",
            (run_ref,),
        ).fetchone()
        candidates = conn.execute("SELECT COUNT(*) FROM WorkbenchRunCandidates WHERE run_ref=?", (run_ref,)).fetchone()[
            0
        ]
    return state, json.loads(result_json), candidates


def _assert_reaped(child, returncode):
    """求解子进程已被宿主回收（退出码已记下、管道已关），系统里也查不到它：没有孤儿。"""
    assert child.popen.returncode == returncode
    assert child.stdin.closed and child.stdout.closed
    if sys.platform != "win32":
        with pytest.raises(ProcessLookupError):
            os.kill(child.popen.pid, 0)


def _assert_scheduler_lock_released():
    assert RUN_SCHEDULE_LOCK.acquire(timeout=10), "worker 落完终态后放开排产锁"
    RUN_SCHEDULE_LOCK.release()


def _wait_until(condition, timeout=30.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.005)


def _record_writes(monkeypatch):
    """此后新开的每个 SQLite 连接（worker 每次认领、每个状态查询请求都新开连接）记下执行的写语句、时刻与执行时排产锁是否
    被持有（记录在执行语句的线程里取）。"""
    writes = []
    connect = sqlite3.connect

    def record(sql):
        if _WRITE_SQL.match(sql):
            writes.append((time.monotonic(), sql, RUN_SCHEDULE_LOCK.locked()))

    def tracing_connect(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(record)
        return conn

    monkeypatch.setattr(sqlite3, "connect", tracing_connect)
    return writes


def _run_state_writes(writes, since):
    """``since`` 之后每条改运行状态的写语句执行时，排产锁是否被持有。"""
    return [held for at, sql, held in writes if at >= since and _RUN_STATE_SQL.match(sql)]


def test_running_status_streams_monotonic_progress_without_business_writes(system_api, solver_children, monkeypatch):
    """运行中的状态查询合并内存里单调不减的求解进度；首末两次带进度的查询之间，进程里新开的任何连接都没有写业务库；终态不带进度。"""
    writes = _record_writes(monkeypatch)
    ref = _accept(system_api, "real-progress-request-01")
    polls = []  # (查询发出时刻, 答复时刻, 进度)
    deadline = time.monotonic() + 120
    while True:
        asked = time.monotonic()
        response = system_api.client.get(BASE + "/runs/" + ref)
        answered = time.monotonic()
        assert response.status_code == 200, response.get_json()
        data = response.get_json()["data"]
        if data["state"] not in ("queued", "running"):
            break
        if "progress" in data:
            assert data["state"] == "running"
            polls.append((asked, answered, data["progress"]))
        assert time.monotonic() < deadline, data
        time.sleep(0.01)
    assert data["state"] in ("complete", "partial") and data["result_persisted"] is True, data
    assert (
        "progress" not in data
        and system_api.app.extensions["workbench_run_runtime"].solve_host.progress_for(ref) is None
    )
    assert data["scope_summary"]["run_options"]["search_depth_tier"] == "deep"

    progress = [item for _, _, item in polls]
    assert all(set(item) == {"completed_decodes", "total_budget_decodes", "stage"} for item in progress)
    completed = [item["completed_decodes"] for item in progress]
    assert len(set(completed)) >= 2, progress
    assert completed == sorted(completed)
    [total] = {item["total_budget_decodes"] for item in progress}
    assert all(0 <= value <= total for value in completed)
    assert {item["stage"] for item in progress} <= set(SOLVE_STAGE_CODES.values())
    with open_database(system_api.database) as conn:
        process = json.loads(
            conn.execute("SELECT process_json FROM WorkbenchRunDecisionReadModels WHERE run_ref=?", (ref,)).fetchone()[
                0
            ]
        )
    assert total == process["budget_decodes"] and completed[-1] <= process["consumed_decodes"]

    # 首次带进度的答复之前认领已提交；最后一次带进度的查询发出之后结果才落库。两者之间只能是求解在跑。
    window_start, window_end = polls[0][1], polls[-1][0]
    assert window_start < window_end
    assert [sql for at, sql, _ in writes if window_start < at < window_end] == []
    claim = [sql for at, sql, _ in writes if at <= window_start and _RUN_STATE_SQL.match(sql)]
    persisted = [sql for at, sql, _ in writes if at >= window_end and "INSERT INTO WorkbenchRunCandidates" in sql]
    assert claim and persisted, "写语句记录确实覆盖 worker 的认领与落库连接"
    [child] = solver_children
    _assert_reaped(child, 0)


@pytest.mark.parametrize("wait", (True, False), ids=("wait", "no-wait"))
def test_shutdown_before_delivery_kills_the_solver_and_interrupts_under_the_scheduler_lock(
    system_api, solver_children, monkeypatch, wait
):
    """交付确认前停机：宿主当场强杀求解进程并由调用线程回收；worker 在仍持有的排产锁内一步落成中断，不误记失败、不走事后
    对账，停机后运行时只是关闭。"""
    writes = _record_writes(monkeypatch)
    runtime = system_api.app.extensions["workbench_run_runtime"]
    startup_recovery = runtime.recovery
    ref = _accept(system_api, "real-shutdown-request-" + ("01" if wait else "02"))
    in_flight = wait_solve_progress(runtime.solve_host, ref)
    assert in_flight["completed_decodes"] < in_flight["total_budget_decodes"]
    started = time.monotonic()
    stopped = runtime.shutdown(wait=wait)
    if wait:
        assert stopped is True, runtime.status
    else:
        assert time.monotonic() - started < 1.0, "不等 worker 的停机只关宿主、过认领屏障就返回"
        assert runtime.join(30), runtime.status
    [child] = solver_children
    _assert_reaped(child, _KILLED)
    state, receipt, candidates = _run_state(system_api.database, ref)
    assert state == "interrupted" and receipt["error"]["code"] == "run_interrupted", receipt
    assert receipt["candidates"] == [] and candidates == 0
    assert _run_state_writes(writes, started) == [True], "停机后只有一条状态写，执行时排产锁仍被 worker 持有"
    _assert_scheduler_lock_released()
    assert runtime.recovery is startup_recovery, "中断由 worker 在排产锁内落定，没有放锁后再对账"
    assert runtime.status["reason"] == "runtime_shutdown", runtime.status
    assert runtime.solve_host.progress_for(ref) is None


def test_system_restore_drain_interrupts_an_undelivered_solve(system_api, solver_children, monkeypatch):
    """系统恢复排空走的停机（``shutdown(wait=False)`` 再等 worker）同样强杀求解进程、在排产锁内把运行落成中断。备份取在受理之前，
    恢复后现库回到没有这次运行的样子，中断终态记在恢复前保护副本里（排空之后、覆盖之前的库）。"""
    system_api.backup()
    writes = _record_writes(monkeypatch)
    runtime = system_api.app.extensions["workbench_run_runtime"]
    host = system_api.app.extensions["workbench_system_restore_host"]
    startup_recovery = runtime.recovery
    ref = _accept(system_api, "real-restore-request-001")
    wait_solve_progress(runtime.solve_host, ref)
    assert host.status["operations_available"]
    started = time.monotonic()
    response = system_api.file_action("restore")
    assert response.status_code == 200, response.get_json()
    operation = response.get_json()["data"]["operation"]
    assert operation["state"] == "succeeded", operation
    [child] = solver_children
    _assert_reaped(child, _KILLED)
    state, receipt, candidates = _run_state(system_api.backups / operation["protection_filename"], ref)
    assert state == "interrupted" and receipt["error"]["code"] == "run_interrupted", receipt
    assert candidates == 0 and _run_state_writes(writes, started) == [True]
    with open_database(system_api.database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs WHERE run_ref=?", (ref,)).fetchone()[0] == 0
    _assert_scheduler_lock_released()
    assert runtime.recovery is startup_recovery and runtime.claim_stopped and not runtime.ready
    assert host.static_status()["restart_required"] is True


def _gate(entered, release, real):
    """调用真实函数之前置位 ``entered`` 并等测试放行；参数与结果原样经过。"""

    def call(*args, **kwargs):
        entered.set()
        assert release.wait(60), "测试没有放行"
        return real(*args, **kwargs)

    return call


@pytest.mark.parametrize(("gate_at", "wait"), (("prepare_run_result", True), ("persist", False)))
def test_shutdown_after_delivery_lets_the_result_persist(system_api, solver_children, monkeypatch, gate_at, wait):
    """交付确认后停机（求解进程已以 0 退出并回收，worker 正要准备结果或正要落库）：停机关掉宿主、过了认领屏障，也不打断这次
    结果，候选、回执、读模型与影响账单照常落库成完成态。"""
    entered, release = threading.Event(), threading.Event()
    if gate_at == "prepare_run_result":
        monkeypatch.setattr(run_worker, "prepare_run_result", _gate(entered, release, run_worker.prepare_run_result))
    else:
        monkeypatch.setattr(WorkbenchRunWorker, "_persist", _gate(entered, release, WorkbenchRunWorker._persist))
    runtime = system_api.app.extensions["workbench_run_runtime"]
    startup_recovery = runtime.recovery
    ref = _accept(system_api, "real-delivered-request-" + ("1" if wait else "2"))
    assert entered.wait(120)
    [child] = solver_children
    _assert_reaped(child, 0)
    outcome = []
    stopper = threading.Thread(target=lambda: outcome.append(runtime.shutdown(wait=wait, timeout=60)))
    stopper.start()
    try:
        _wait_until(lambda: runtime.claim_stopped)
    finally:
        release.set()
    stopper.join(60)
    [stopped] = outcome
    assert stopped or not wait, "等 worker 的停机要等这次结果落库完才返回"
    assert runtime.join(60), runtime.status

    state, receipt, candidates = _run_state(system_api.database, ref)
    assert state in ("complete", "partial") and receipt["result_persisted"] is True, receipt
    refs = {row["candidate_ref"] for row in receipt["candidates"]}
    assert refs and candidates == len(refs)
    with open_database(system_api.database) as conn:
        header_state = json.loads(
            conn.execute("SELECT header_json FROM WorkbenchRunDecisionReadModels WHERE run_ref=?", (ref,)).fetchone()[0]
        )["state"]
        impact_targets = {
            target
            for (target,) in conn.execute(
                "SELECT DISTINCT target_ref FROM WorkbenchPlanImpacts WHERE target_kind='run_candidate'"
            )
        }
    assert header_state == state and impact_targets == refs
    _assert_scheduler_lock_released()
    assert runtime.recovery is startup_recovery
    assert runtime.status["reason"] == "runtime_shutdown", runtime.status


def test_watchdog_timeout_fails_the_run_even_when_shutdown_closes_the_host_right_after(
    system_api, solver_children, monkeypatch
):
    """看门狗超时强杀之后、求解线程定案之前紧跟一次停机关宿主：首个打断原因仍是超时，运行精确落成失败，不被洗成中断。

    运行时构造宿主不收超时参数，用例把运行时还没用过的宿主换成看门狗很短的同类实例；求解线程第一次读帧前等到看门狗强杀与
    停机都已发生，窗口与机器快慢无关。"""
    writes = _record_writes(monkeypatch)
    runtime = system_api.app.extensions["workbench_run_runtime"]
    startup_recovery = runtime.recovery
    monkeypatch.setattr(runtime, "solve_host", SolveHost(timeout_seconds=0.5))
    killed, closed, gated = threading.Event(), threading.Event(), []
    kill, read_exact = solve_host_module._kill, solve_host_module.read_exact

    def recording_kill(popen):
        kill(popen)
        killed.set()

    def gated_read_exact(stream, size):
        if not gated:
            gated.append(size)
            assert killed.wait(30) and closed.wait(30)
        return read_exact(stream, size)

    monkeypatch.setattr(solve_host_module, "_kill", recording_kill)
    monkeypatch.setattr(solve_host_module, "read_exact", gated_read_exact)
    ref = _accept(system_api, "real-timeout-request-001")
    try:
        assert killed.wait(60)
        started = time.monotonic()
        runtime.shutdown(wait=False)
    finally:
        closed.set()
    assert runtime.join(60), runtime.status
    assert gated, "关闭确实落在看门狗强杀之后、求解线程读帧定案之前"
    state, receipt, candidates = _run_state(system_api.database, ref)
    assert state == "failed" and receipt["error"]["code"] == "candidate_computation_failed", receipt
    assert receipt["diagnostic"]["exception_type"] == "KernelTimeoutError" and candidates == 0
    assert _run_state_writes(writes, started) == [True], "失败在排产锁内一步落定"
    [child] = solver_children
    _assert_reaped(child, _KILLED)
    _assert_scheduler_lock_released()
    assert runtime.recovery is startup_recovery, "失败由 worker 在排产锁内落定，没有走事后对账"


def test_external_kill_of_the_solver_fails_the_run_and_dispatch_stays_ready(system_api, solver_children, monkeypatch):
    """求解进程被外部强杀（非零退出、帧读到一半断流）：运行在排产锁内精确落成失败、随后放锁，运行时照常接活。"""
    writes = _record_writes(monkeypatch)
    runtime = system_api.app.extensions["workbench_run_runtime"]
    startup_recovery = runtime.recovery
    ref = _accept(system_api, "real-external-kill-req-1")
    wait_solve_progress(runtime.solve_host, ref)
    [child] = solver_children
    started = time.monotonic()
    os.kill(child.popen.pid, _EXTERNAL_KILL)
    _wait_until(lambda: system_api.client.get(BASE + "/runs/" + ref).get_json()["data"]["state"] == "failed", 60)
    _assert_scheduler_lock_released()
    state, receipt, candidates = _run_state(system_api.database, ref)
    assert state == "failed" and receipt["error"]["code"] == "candidate_computation_failed", receipt
    assert receipt["diagnostic"]["exception_type"] == "KernelProtocolError" and candidates == 0
    assert _run_state_writes(writes, started) == [True]
    _assert_reaped(child, _EXTERNALLY_KILLED)
    assert runtime.recovery is startup_recovery
    assert runtime.ready and runtime.status["reason"] == "ready", runtime.status
