"""真实计算下排产运行的求解进程生命周期（验收场景 5）。

样板库（93 批 858 工序）副本上装好真实工厂应用、运行锁、排产运行时与恢复宿主（``system_api``），经真实路由受理一次
improve + 深入档排产：worker 用运行时唯一的 ``SolveHost`` 跑真实 ``compute_prepared_run`` 与 aps-solver（本机一次求解
约 3 秒、几十帧进度），成功结果单事务落库，失败与中断只记内存环零写库。逐格核对：运行中状态查询的流式进度与零业务写入；
交付确认前停机（``shutdown(wait=True/False)`` 与系统恢复排空）强杀求解进程、内存落成中断且零写库；交付确认后停机不打断
结果准备与落库；看门狗超时（含紧随其后的关闭）与外部强杀都内存落成失败且零写库。需要确定窗口时只用包装真实函数的闸门暂停
或记录，不替换任何计算。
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
    """经真实路由做排产检查、受理预览与受理（全部批次、深入档）；受理即写入内存槽并唤醒运行时 worker。"""
    with open_database(api.database) as conn:
        settings = dict(stored_settings(conn), search_depth_tier="deep")
    checked = api.client.post(BASE + "/preflight", json=settings)
    assert checked.status_code == 200, checked.get_json()
    input_ref = checked.get_json()["data"]["input_ref"]
    preview = api.client.post(BASE + "/runs/preview", json={"input_ref": input_ref})
    assert preview.status_code == 200, preview.get_json()
    assert preview.get_json()["data"]["capabilities"]["scheduling.run"] is True
    accepted = api.client.post(BASE + "/runs", json={"input_ref": input_ref, "request_key": key})
    assert accepted.status_code == 202, accepted.get_json()
    return accepted.get_json()["run_ref"]


def _run_state(path, run_ref):
    """已落盘运行的终态、回执、序号与已存候选数。"""
    with open_database(path) as conn:
        state, run_seq, result_json = conn.execute(
            "SELECT j.state, j.run_seq, r.result_json FROM WorkbenchRunJobs j JOIN WorkbenchRunReceipts r USING (run_ref) "
            "WHERE j.run_ref=?",
            (run_ref,),
        ).fetchone()
        candidates = conn.execute("SELECT COUNT(*) FROM WorkbenchRunCandidates WHERE run_ref=?", (run_ref,)).fetchone()[
            0
        ]
    return state, run_seq, json.loads(result_json), candidates


def _assert_reaped(child, returncode):
    """求解子进程已被宿主回收（退出码已记下、管道已关），系统里也查不到它：没有孤儿。"""
    assert child.popen.returncode == returncode
    assert child.stdin.closed and child.stdout.closed
    if sys.platform != "win32":
        with pytest.raises(ProcessLookupError):
            os.kill(child.popen.pid, 0)


def _wait_until(condition, timeout=30.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.005)


def _record_writes(monkeypatch):
    """此后新开的每个非 ``:memory:`` SQLite 连接记下执行的写语句与时刻。"""
    writes = []
    connect = sqlite3.connect

    def record(sql):
        if _WRITE_SQL.match(sql):
            writes.append((time.monotonic(), sql))

    def tracing_connect(*args, **kwargs):
        conn = connect(*args, **kwargs)
        target = args[0] if args else kwargs.get("database", "")
        if str(target).strip() != ":memory:":
            conn.set_trace_callback(record)
        return conn

    monkeypatch.setattr(sqlite3, "connect", tracing_connect)
    return writes


def test_running_status_streams_monotonic_progress_without_business_writes(system_api, solver_children, monkeypatch):
    """运行中的状态查询从内存直接合并单调不减的求解进度，求解全过程零 SQLite 写入；终态单事务落库且不带进度。"""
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
            assert data["state"] == "running" and data["result_persisted"] is False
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

    # 受理和求解全过程零写库：最后一次带进度的查询发出之前没有任何写语句，只有终态后单事务写入任务与候选。
    window_start, window_end = polls[0][1], polls[-1][0]
    assert window_start < window_end
    assert [sql for at, sql in writes if at < window_end] == []
    persisted_jobs = [sql for at, sql in writes if at >= window_end and "INSERT INTO WorkbenchRunJobs" in sql]
    persisted_cands = [sql for at, sql in writes if at >= window_end and "INSERT INTO WorkbenchRunCandidates" in sql]
    assert persisted_jobs and persisted_cands
    state, run_seq, _receipt, candidates = _run_state(system_api.database, ref)
    assert state == data["state"] and run_seq == 1 and candidates >= 1
    [child] = solver_children
    _assert_reaped(child, 0)


@pytest.mark.parametrize("wait", (True, False), ids=("wait", "no-wait"))
def test_shutdown_before_delivery_kills_the_solver_and_interrupts_in_memory(
    system_api, solver_children, monkeypatch, caplog, wait
):
    """交付确认前停机：宿主当场强杀求解进程并由调用线程回收；worker 仅在内存环落成中断、零写库并记 1 条中文告警日志。"""
    writes = _record_writes(monkeypatch)
    runtime = system_api.app.extensions["workbench_run_runtime"]
    ref = _accept(system_api, "real-shutdown-request-" + ("01" if wait else "02"))
    in_flight = wait_solve_progress(runtime.solve_host, ref)
    assert in_flight["completed_decodes"] < in_flight["total_budget_decodes"]
    started = time.monotonic()
    stopped = runtime.shutdown(wait=wait)
    if wait:
        assert stopped is True, runtime.status
    else:
        assert time.monotonic() - started < 1.0, "不等 worker 的停机只关宿主、等 preparing 结束就返回"
        assert runtime.join(30), runtime.status
    [child] = solver_children
    _assert_reaped(child, _KILLED)
    mem = runtime.get_memory_run_status(ref)
    assert mem is not None
    assert mem["state"] == "interrupted" and mem["error"]["code"] == "run_interrupted", mem
    assert mem["candidates"] == [] and mem["result_persisted"] is False
    assert writes == []
    with open_database(system_api.database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs WHERE run_ref=?", (ref,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM WorkbenchRunReceipts WHERE run_ref=?", (ref,)).fetchone()[0] == 0
    assert runtime.status["reason"] == "runtime_shutdown", runtime.status
    assert runtime.solve_host.progress_for(ref) is None
    assert "排产未产出结果：" in caplog.text and ref in caplog.text


def test_system_restore_drain_interrupts_an_undelivered_solve(system_api, solver_children):
    """系统恢复排空走的停机（``shutdown(wait=False)`` 再等 worker）同样强杀求解进程、内存落成中断且零写库：
    保护副本与恢复后的现库都没有脏运行记录。"""
    system_api.backup()
    runtime = system_api.app.extensions["workbench_run_runtime"]
    host = system_api.app.extensions["workbench_system_restore_host"]
    ref = _accept(system_api, "real-restore-request-001")
    wait_solve_progress(runtime.solve_host, ref)
    assert host.status["operations_available"]
    response = system_api.file_action("restore")
    assert response.status_code == 200, response.get_json()
    operation = response.get_json()["data"]["operation"]
    assert operation["state"] == "succeeded", operation
    [child] = solver_children
    _assert_reaped(child, _KILLED)
    mem = runtime.get_memory_run_status(ref)
    assert mem is not None and mem["state"] == "interrupted" and mem["error"]["code"] == "run_interrupted", mem
    for target_db in (system_api.backups / operation["protection_filename"], system_api.database):
        with open_database(target_db) as conn:
            assert conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs WHERE run_ref=?", (ref,)).fetchone()[0] == 0
    assert runtime.claim_stopped and not runtime.ready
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
    """交付确认后停机（求解进程已以 0 退出并回收，worker 正要准备结果或正要落库）：停机关掉宿主也不打断这次结果，
    候选、回执、读模型与影响账单照常单事务落库成完成态。"""
    entered, release = threading.Event(), threading.Event()
    if gate_at == "prepare_run_result":
        monkeypatch.setattr(run_worker, "prepare_run_result", _gate(entered, release, run_worker.prepare_run_result))
    else:
        monkeypatch.setattr(WorkbenchRunWorker, "_persist", _gate(entered, release, WorkbenchRunWorker._persist))
    runtime = system_api.app.extensions["workbench_run_runtime"]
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

    state, run_seq, receipt, candidates = _run_state(system_api.database, ref)
    assert state in ("complete", "partial") and run_seq == 1 and receipt["result_persisted"] is True, receipt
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
    assert runtime.status["reason"] == "runtime_shutdown", runtime.status


def test_watchdog_timeout_fails_the_run_even_when_shutdown_closes_the_host_right_after(
    system_api, solver_children, monkeypatch, caplog
):
    """看门狗超时强杀之后、求解线程定案之前紧跟一次停机关宿主：首个打断原因仍是超时，运行在内存环精确落成失败（不被洗成
    中断）且零写库。"""
    writes = _record_writes(monkeypatch)
    runtime = system_api.app.extensions["workbench_run_runtime"]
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
        runtime.shutdown(wait=False)
    finally:
        closed.set()
    assert runtime.join(60), runtime.status
    assert gated, "关闭确实落在看门狗强杀之后、求解线程读帧定案之前"
    mem = runtime.get_memory_run_status(ref)
    assert mem is not None
    assert mem["state"] == "failed" and mem["error"]["code"] == "candidate_computation_failed", mem
    assert mem["candidates"] == [] and mem["result_persisted"] is False
    assert writes == []
    with open_database(system_api.database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs WHERE run_ref=?", (ref,)).fetchone()[0] == 0
    [child] = solver_children
    _assert_reaped(child, _KILLED)
    assert "排产未产出结果：" in caplog.text and ref in caplog.text


def test_external_kill_of_the_solver_fails_the_run_and_dispatch_stays_ready(
    system_api, solver_children, monkeypatch, caplog
):
    """求解进程被外部强杀（非零退出、帧读到一半断流）：运行在内存环精确落成失败且零写库，运行时恢复空闲照常接活。"""
    writes = _record_writes(monkeypatch)
    runtime = system_api.app.extensions["workbench_run_runtime"]
    ref = _accept(system_api, "real-external-kill-req-1")
    wait_solve_progress(runtime.solve_host, ref)
    [child] = solver_children
    os.kill(child.popen.pid, _EXTERNAL_KILL)
    _wait_until(lambda: system_api.client.get(BASE + "/runs/" + ref).get_json()["data"]["state"] == "failed", 60)
    data = system_api.client.get(BASE + "/runs/" + ref).get_json()["data"]
    assert data["state"] == "failed" and data["error"]["code"] == "candidate_computation_failed", data
    assert data["candidates"] == [] and data["result_persisted"] is False
    assert writes == []
    with open_database(system_api.database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs WHERE run_ref=?", (ref,)).fetchone()[0] == 0
    _assert_reaped(child, _EXTERNALLY_KILLED)
    active, failures = runtime.session_runs()
    assert active is None and [item["run_ref"] for item in failures] == [ref]
    assert runtime.ready and runtime.status["reason"] == "ready", runtime.status
    assert "排产未产出结果：" in caplog.text and ref in caplog.text
