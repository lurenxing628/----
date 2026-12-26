"""KernelSession 与真实 aps-solver 子进程：会话生命周期 × 并发调用者 / 超时看门狗 / 子进程异常 / 关闭 / SQLite 事务。

每格转移都用真实子进程走一遍：进程的拉起、废弃与关闭从会话自己的日志读出（第几代、pid、退出码），阻塞靠冻住真实
内核进程制造（POSIX 发 SIGSTOP，Windows 调 NtSuspendProcess），不替换管道也不在会话里留测试口。"""

from __future__ import annotations

import base64
import json
import logging
import os
import pickle
import platform
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Tuple

import pytest

from core.infrastructure import kernel_session
from core.infrastructure import wire_codec as wire
from core.infrastructure.kernel_session import (
    KernelAdmissionError,
    KernelClosedError,
    KernelProtocolError,
    KernelSession,
    KernelTimeoutError,
    KernelToolchainError,
    close_default_kernel_session,
    default_kernel_session,
    go_command_env,
    resolve_go_binary,
    solver_binary_path,
)
from core.infrastructure.transaction import TransactionManager

_LOGGER = "core.infrastructure.kernel_session"
_STARTED = "aps-solver 第 %d 代进程已启动，pid=%d"
_DISCARDED = "aps-solver 第 %d 代进程已废弃（%s），退出码 %s"
_CLOSED = "aps-solver 第 %d 代进程已关闭，退出码 %s"

if sys.platform == "win32":
    import ctypes

    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _KERNEL32.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    _KERNEL32.OpenProcess.restype = ctypes.c_void_p
    _KERNEL32.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    _KERNEL32.WaitForSingleObject.restype = ctypes.c_uint32
    _KERNEL32.CloseHandle.argtypes = (ctypes.c_void_p,)
    _NTDLL = ctypes.WinDLL("ntdll")
    _NTDLL.NtSuspendProcess.argtypes = (ctypes.c_void_p,)
    _NTDLL.NtSuspendProcess.restype = ctypes.c_long
    _PROCESS_SUSPEND_RESUME = 0x0800
    _SYNCHRONIZE = 0x00100000
    _WAIT_OBJECT_0 = 0
    # Popen.kill() 是 TerminateProcess(句柄, 1)；os.kill 以信号值作退出码调 TerminateProcess。
    _KILLED_BY_SESSION = 1
    _KILLED_EXTERNALLY = signal.SIGTERM

    def _open(pid, access):
        handle = _KERNEL32.OpenProcess(access, False, pid)
        assert handle, (pid, ctypes.get_last_error())
        return handle

    def _freeze(pid):
        handle = _open(pid, _PROCESS_SUSPEND_RESUME)
        try:
            assert _NTDLL.NtSuspendProcess(handle) == 0, pid
        finally:
            _KERNEL32.CloseHandle(handle)

    def _kill_externally(pid):
        os.kill(pid, signal.SIGTERM)

    def _wait_exited(pid):
        """等被外部强杀的进程真正退出；进程句柄仍由会话的 Popen 持有，回收交给会话自己。"""
        handle = _open(pid, _SYNCHRONIZE)
        try:
            assert _KERNEL32.WaitForSingleObject(handle, 10_000) == _WAIT_OBJECT_0, pid
        finally:
            _KERNEL32.CloseHandle(handle)

    def _is_gone(pid):
        handle = _KERNEL32.OpenProcess(_SYNCHRONIZE, False, pid)
        if not handle:
            return True
        try:
            return _KERNEL32.WaitForSingleObject(handle, 0) == _WAIT_OBJECT_0
        finally:
            _KERNEL32.CloseHandle(handle)
else:
    _KILLED_BY_SESSION = -signal.SIGKILL
    _KILLED_EXTERNALLY = -signal.SIGKILL

    def _freeze(pid):
        os.kill(pid, signal.SIGSTOP)

    def _kill_externally(pid):
        os.kill(pid, signal.SIGKILL)

    def _wait_exited(pid):
        """等被外部强杀的进程变成僵尸；不能 waitpid，回收交给会话自己（否则会话的 Popen.wait 拿不到退出码）。"""
        deadline = time.monotonic() + 10
        while subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], stdout=subprocess.PIPE).stdout.strip()[:1] != b"Z":
            assert time.monotonic() < deadline, pid
            time.sleep(0.01)

    def _is_gone(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False


@pytest.fixture(scope="module")
def solver_exe():
    return solver_binary_path()


@pytest.fixture
def kernel_log(caplog):
    caplog.set_level(logging.INFO, logger=_LOGGER)
    return caplog


def _session(solver_exe, tmp_path, timeout_seconds=30.0):
    return KernelSession(solver_exe, stderr_path=str(tmp_path / "kernel.stderr.log"), timeout_seconds=timeout_seconds)


def _events(caplog, template) -> List[Tuple]:
    return [record.args for record in caplog.records if record.name == _LOGGER and record.msg == template]


def _summary(downtime_us: int, machine_count: int = 1) -> wire.ProjectRequest:
    """窗口 [0, 10^9) 里每台机一条 [0, downtime_us) 停机与一道同区间工序：每台机的归并时长与重叠都等于 downtime_us。"""
    return wire.ProjectRequest(
        output_mask=wire.BIT_DOWNTIME_OVERLAP,
        mode=wire.PROJECT_MODE_MACHINE_WINDOW_SUMMARY,
        need_hit_details=False,
        max_intersections=0,
        machine_count=machine_count,
        operator_count=0,
        window_start_us=0,
        window_end_excl_us=10**9,
        downtimes=[wire.DowntimeInputRow(machine, 0, downtime_us, machine) for machine in range(machine_count)],
        tasks=[wire.TaskInputRow(True, machine, 0, downtime_us) for machine in range(machine_count)],
        gantt_tasks=[],
        gantt_predecessors=[],
        gantt_segments=[],
    )


def _gantt(*, cyclic: bool) -> wire.ProjectRequest:
    """两道工序 [0, 10) 与 [10, 20)，后道以前道为工艺前驱；``cyclic`` 时前道也以后道为前驱，两道互等成环。"""
    first_preds = [wire.GanttPredecessorInputRow(1)] if cyclic else []
    return wire.ProjectRequest(
        output_mask=wire.BIT_GANTT_GRAPH,
        mode=wire.PROJECT_MODE_GANTT_CRITICAL_CHAIN,
        need_hit_details=False,
        max_intersections=0,
        machine_count=0,
        operator_count=0,
        window_start_us=0,
        window_end_excl_us=0,
        downtimes=[],
        tasks=[],
        gantt_tasks=[
            wire.GanttTaskInputRow(0, 10, 0, 0, len(first_preds), 0, 0),
            wire.GanttTaskInputRow(10, 20, 1, len(first_preds), 1, 0, 0),
        ],
        gantt_predecessors=[*first_preds, wire.GanttPredecessorInputRow(0)],
        gantt_segments=[],
    )


def _external_chain(status: int, *, mandatory: bool) -> wire.PfChainRow:
    """一道外协链路行：没有工种、预设资源、工时与齐套日；``mandatory`` 是受保护且必出。"""
    return wire.PfChainRow(status, 0, True, False, mandatory, False, 0, False, 0, False, 0, 0, 0, 0, False, 0, False, 0)


def _seed_check(seed_op_idx: int = 1) -> wire.PreflightRequest:
    """排产检查一帧：同批两道外协工序，前道已报工完工、数据有效（执行处置已证完工，受保护必出；实际开完工 [40, 100)，
    首次实开就是实际开工），后道（``seed_op_idx``）是钉死批次保留的原安排 [50, 60)，早于前道完工。外协原安排不按日历推算，
    日历上下文只占纪元首日。"""
    from core.services.workbench.facts.eval_frame import EvalCalendar

    calendar = EvalCalendar(lambda name: (), {"machine": {}, "operator": {}}).resources.encode(0, 0, {}, {})
    return wire.PreflightRequest(
        mode=wire.PREFLIGHT_MODE_EVALUATE,
        **calendar,
        pf_ops=[wire.PfOpRow(1, 1, 0, 0, False, 0, 0), wire.PfOpRow(2, 2, 1, 1, False, 0, 1)],
        pf_preds=[wire.PfIndexRow(0)],
        pf_chain=[
            _external_chain(wire.PF_PROTECTED, mandatory=True),
            _external_chain(wire.PF_ELIGIBLE, mandatory=False),
        ],
        pf_ledger=[wire.PfLedgerRow(0, wire.PF_LEDGER_COMPLETED, True, 40, 40, 100, False, 0, False, 0, 0)],
        pf_seeds=[
            wire.PfSeedRow(
                seed_op_idx,
                wire.PF_SEED_BATCH_PINNED,
                50,
                60,
                True,
                False,
                0,
                False,
                0,
                False,
                0,
                False,
                False,
                False,
                0,
                False,
                0,
                False,
                0,
            )
        ],
    )


def _assert_gantt_chain(response):
    assert response.gantt_critical_tasks == [wire.GanttCriticalTaskRow(0), wire.GanttCriticalTaskRow(1)]
    assert response.gantt_critical_edges == [
        wire.GanttCriticalEdgeRow(0, 1, wire.GANTT_EDGE_PROCESS, False, 0, False, 0)
    ]
    assert (response.machine_impacts, response.task_overlaps, response.task_hits) == ([], [], [])


def _assert_summary(response, downtime_us, machine_count=1):
    assert response.machine_impacts == [
        wire.MachineDowntimeImpactRow(machine, 1, downtime_us, downtime_us, 1) for machine in range(machine_count)
    ]


def _run_in_thread(target):
    outcome: Dict[str, Any] = {"value": None, "error": None}

    def run():
        try:
            outcome["value"] = target()
        except BaseException as exc:  # 线程里的结果原样交回主线程断言
            outcome["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


def _wait_blocked(session_thread):
    """调用线程已发出请求并阻塞在读响应上（进程被冻住，线程不会自己结束）。"""
    session_thread.join(0.3)
    assert session_thread.is_alive()


def test_calls_inside_read_or_write_transactions_are_rejected_before_any_lock_or_process(
    solver_exe, tmp_path, kernel_log
):
    conn = sqlite3.connect(str(tmp_path / "kernel-tx.sqlite"))
    session = _session(solver_exe, tmp_path)
    try:

        def violations():
            for begin_immediate in (False, True):
                with TransactionManager(conn).transaction(begin_immediate=begin_immediate):
                    with pytest.raises(RuntimeError, match="SQLite 事务内") as rejected:
                        session.project(_summary(5))
                    assert type(rejected.value) is RuntimeError

        violations()
        # 未启动时的两次违例没拉起任何进程：事务外第一次调用才是第 1 代。
        _assert_summary(session.project(_summary(5)), 5)
        assert [generation for generation, _ in _events(kernel_log, _STARTED)] == [1]
        violations()
        _assert_summary(session.project(_summary(6)), 6)
        assert [generation for generation, _ in _events(kernel_log, _STARTED)] == [1]
        session.close()
        # 关闭之后，事务违例仍先于“已关闭”暴露。
        with TransactionManager(conn).transaction():
            with pytest.raises(RuntimeError, match="SQLite 事务内") as rejected:
                session.project(_summary(5))
            assert type(rejected.value) is RuntimeError
    finally:
        session.close()
        conn.close()


def test_admission_rejection_keeps_the_same_process_serving(solver_exe, tmp_path, kernel_log):
    session = _session(solver_exe, tmp_path)
    try:
        _assert_summary(session.project(_summary(7)), 7)
        with pytest.raises(KernelAdmissionError) as rejected:
            session.project(_summary(7)._replace(window_end_excl_us=0))
        assert (rejected.value.code, rejected.value.subject_idx) == (wire.REJECT_INVALID_WINDOW, 0)
        bad_row = _summary(7, machine_count=4)
        bad_row = bad_row._replace(downtimes=[*bad_row.downtimes[:3], wire.DowntimeInputRow(4, 0, 7, 3)])
        with pytest.raises(KernelAdmissionError) as rejected:
            session.project(bad_row)
        assert (rejected.value.code, rejected.value.subject_idx) == (wire.REJECT_INVALID_DOWNTIME_ROW, 3)
        _assert_summary(session.project(_summary(8)), 8)
        assert [generation for generation, _ in _events(kernel_log, _STARTED)] == [1]
        assert _events(kernel_log, _DISCARDED) == []
    finally:
        session.close()


def test_gantt_cycle_rejection_keeps_the_same_process_serving(solver_exe, tmp_path, kernel_log):
    session = _session(solver_exe, tmp_path)
    try:
        _assert_gantt_chain(session.project(_gantt(cyclic=False)))
        with pytest.raises(KernelAdmissionError) as rejected:
            session.project(_gantt(cyclic=True))
        assert (rejected.value.code, rejected.value.subject_idx) == (wire.REJECT_CYCLIC_GANTT_DEPENDENCIES, 0)
        _assert_gantt_chain(session.project(_gantt(cyclic=False)))
        _assert_summary(session.project(_summary(9)), 9)
        assert [generation for generation, _ in _events(kernel_log, _STARTED)] == [1]
        assert _events(kernel_log, _DISCARDED) == []
    finally:
        session.close()


def test_preflight_round_trip_and_admission_rejection_keep_the_same_process_serving(solver_exe, tmp_path, kernel_log):
    session = _session(solver_exe, tmp_path)
    finish_issue = wire.HeldIssueRow(0, wire.PF_SEED_PREDECESSOR_FINISH, 0, 0, 100, 0, wire.PF_FINISH_COMPLETED)
    try:
        assert session.preflight(_seed_check()).seed_issues == [finish_issue]
        with pytest.raises(KernelAdmissionError) as rejected:
            session.preflight(_seed_check(seed_op_idx=5))
        assert (rejected.value.code, rejected.value.subject_idx) == (wire.REJECT_INVALID_PF_SEED, 0)
        assert session.preflight(_seed_check()).seed_issues == [finish_issue]
        assert [generation for generation, _ in _events(kernel_log, _STARTED)] == [1]
        assert _events(kernel_log, _DISCARDED) == []
    finally:
        session.close()


def test_concurrent_callers_each_receive_their_own_response(solver_exe, tmp_path, kernel_log):
    session = _session(solver_exe, tmp_path)
    results = {}

    def worker(index):
        results[index] = [
            session.project(_summary(1000 + index * 10 + round_, machine_count=1 + index % 3)) for round_ in range(25)
        ]

    try:
        threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        assert sorted(results) == list(range(8))
        for index, responses in results.items():
            assert len(responses) == 25
            for round_, response in enumerate(responses):
                _assert_summary(response, 1000 + index * 10 + round_, machine_count=1 + index % 3)
        assert [generation for generation, _ in _events(kernel_log, _STARTED)] == [1]
    finally:
        session.close()


def test_timeout_kills_the_generation_and_a_queued_caller_is_served_by_a_new_one(solver_exe, tmp_path, kernel_log):
    session = _session(solver_exe, tmp_path, timeout_seconds=1.0)
    try:
        _assert_summary(session.project(_summary(3)), 3)
        ((_, pid),) = _events(kernel_log, _STARTED)
        _freeze(pid)
        blocked, blocked_outcome = _run_in_thread(lambda: session.project(_summary(4)))
        _wait_blocked(blocked)
        queued, queued_outcome = _run_in_thread(lambda: session.project(_summary(9)))
        blocked.join(10)
        queued.join(10)
        assert not blocked.is_alive() and not queued.is_alive()
        assert isinstance(blocked_outcome["error"], KernelTimeoutError)
        _assert_summary(queued_outcome["value"], 9)
        assert [generation for generation, _ in _events(kernel_log, _STARTED)] == [1, 2]
        ((generation, reason, returncode),) = _events(kernel_log, _DISCARDED)
        assert (generation, reason.split("：")[0], returncode) == (1, "KernelTimeoutError", _KILLED_BY_SESSION)
    finally:
        session.close()


def test_externally_killed_process_is_replaced_idle_or_in_flight(solver_exe, tmp_path, kernel_log):
    session = _session(solver_exe, tmp_path)
    try:
        _assert_summary(session.project(_summary(11)), 11)
        ((_, first_pid),) = _events(kernel_log, _STARTED)
        # 空闲时被外部强杀：下一次调用探测到进程已退出，回收后拉起第 2 代照常返回。
        _kill_externally(first_pid)
        _wait_exited(first_pid)
        _assert_summary(session.project(_summary(12)), 12)
        (_, (_, second_pid)) = _events(kernel_log, _STARTED)
        # 在途时被外部强杀：读到半帧即废弃这一代并报协议错误，不复用这条管道。
        _freeze(second_pid)
        threading.Timer(0.3, _kill_externally, (second_pid,)).start()
        with pytest.raises(KernelProtocolError):
            session.project(_summary(13))
        _assert_summary(session.project(_summary(14)), 14)
        assert [generation for generation, _ in _events(kernel_log, _STARTED)] == [1, 2, 3]
        discarded = _events(kernel_log, _DISCARDED)
        assert [(generation, returncode) for generation, _, returncode in discarded] == [
            (1, _KILLED_EXTERNALLY),
            (2, _KILLED_EXTERNALLY),
        ]
        assert discarded[1][1].startswith("KernelProtocolError")
    finally:
        session.close()


def test_close_shuts_the_idle_process_down_with_exit_zero_and_stays_closed(solver_exe, tmp_path, kernel_log):
    session = _session(solver_exe, tmp_path)
    _assert_summary(session.project(_summary(21)), 21)
    ((_, pid),) = _events(kernel_log, _STARTED)
    session.close()
    assert _events(kernel_log, _CLOSED) == [(1, 0)]
    assert _is_gone(pid)
    with pytest.raises(KernelClosedError):
        session.project(_summary(22))
    session.close()
    assert _events(kernel_log, _CLOSED) == [(1, 0)]
    assert [generation for generation, _ in _events(kernel_log, _STARTED)] == [1]


def test_close_drops_an_empty_stderr_log_and_keeps_one_the_kernel_wrote(solver_exe, tmp_path):
    log = tmp_path / "kernel.stderr.log"
    quiet = _session(solver_exe, tmp_path)
    _assert_summary(quiet.project(_summary(23)), 23)
    assert log.exists() and log.stat().st_size == 0
    quiet.close()
    assert not log.exists()
    noisy = _session(solver_exe, tmp_path)
    _assert_summary(noisy.project(_summary(24)), 24)
    with open(log, "ab") as stream:
        stream.write(b"panic: kernel stderr\n")
    noisy.close()
    assert log.read_bytes() == b"panic: kernel stderr\n"


# 派生的计算子进程：读一行请求（pickle 的 ProjectRequest），它自己那份内核日志已经长到超限，用进程级默认会话投影一次，
# 报告 PID、日志路径与拉起内核后的日志大小和响应；再读到一行就关闭默认会话，报告日志还在不在。
_CHILD_SESSION = """
import base64, json, os, pickle, sys
from core.infrastructure import kernel_session

request = pickle.loads(base64.b64decode(sys.stdin.readline()))
log = kernel_session.stderr_log_path(kernel_session._INTERACTIVE_STDERR_LOG_NAME)
os.makedirs(os.path.dirname(log), exist_ok=True)
with open(log, "wb") as stream:
    stream.write(b"x" * (kernel_session._STDERR_LOG_LIMIT_BYTES + 1))
response = kernel_session.default_kernel_session().project(request)
print(json.dumps({"pid": os.getpid(), "log": log, "log_size": os.path.getsize(log),
                  "response": base64.b64encode(pickle.dumps(response)).decode()}), flush=True)
sys.stdin.readline()
kernel_session.close_default_kernel_session()
print(json.dumps({"log_exists": os.path.exists(log)}), flush=True)
"""


def test_parent_and_child_processes_keep_their_own_default_session_and_stderr_log(
    solver_exe, tmp_path, monkeypatch, kernel_log
):
    """Web 主进程与派生的计算子进程在同一日志目录里各自拉起内核：日志按 PID 各用一份，两个内核同时在跑；
    子进程启动内核前截断自己超限的日志、关闭时删掉空日志，都碰不到主进程在用的会话和它那份日志。"""
    log_dir = tmp_path / "logs"
    monkeypatch.setenv("APS_LOG_DIR", str(log_dir))
    monkeypatch.setenv("APS_SOLVER_BIN", solver_exe)
    close_default_kernel_session()
    # 前序用例留下的默认会话刚被关掉，它的关闭日志不属于本用例的主进程会话。
    kernel_log.clear()
    parent = default_kernel_session()
    child = None
    try:
        _assert_summary(parent.project(_summary(61)), 61)
        # 主进程那份日志也已超限：两个进程若共用一份日志，子进程拉起内核时就会把它截掉。
        parent_log = log_dir / f"kernel-interactive-{os.getpid()}.stderr.log"
        line = b"panic: parent kernel stderr\n"
        written = line * (kernel_session._STDERR_LOG_LIMIT_BYTES // len(line) + 1)
        with open(parent_log, "ab") as stream:
            stream.write(written)
        child = subprocess.Popen(
            [sys.executable, "-c", _CHILD_SESSION],
            cwd=str(kernel_session._REPO_ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        child.stdin.write(base64.b64encode(pickle.dumps(_summary(71))).decode() + "\n")
        child.stdin.flush()
        started = json.loads(child.stdout.readline())
        _assert_summary(pickle.loads(base64.b64decode(started["response"])), 71)
        child_log = log_dir / f"kernel-interactive-{started['pid']}.stderr.log"
        assert started["pid"] != os.getpid() and started["log"] == str(child_log)
        assert started["log_size"] == 0, "子进程拉起内核前把自己超限的日志截断"
        # 两个内核同时在跑：主进程这时照常投影，仍是第 1 代；两份日志各归各的 PID，主进程那份原样不动。
        _assert_summary(parent.project(_summary(62)), 62)
        assert sorted(os.listdir(log_dir)) == sorted([parent_log.name, child_log.name])
        assert parent_log.read_bytes() == written
        child.stdin.write("\n")
        child.stdin.flush()
        assert json.loads(child.stdout.readline()) == {"log_exists": False}
        assert child.wait(10) == 0
        # 子进程关掉自己的会话后，主进程的会话、内核与日志都照旧。
        assert default_kernel_session() is parent
        _assert_summary(parent.project(_summary(63)), 63)
        assert [generation for generation, _ in _events(kernel_log, _STARTED)] == [1]
        assert _events(kernel_log, _DISCARDED) == []
        assert os.listdir(log_dir) == [parent_log.name] and parent_log.read_bytes() == written
    finally:
        if child is not None and child.poll() is None:
            child.kill()
            child.wait()
        close_default_kernel_session()
    assert _events(kernel_log, _CLOSED) == [(1, 0)]
    assert parent_log.read_bytes() == written


def test_closing_an_unstarted_session_never_starts_a_process(solver_exe, tmp_path, kernel_log):
    session = _session(solver_exe, tmp_path)
    session.close()
    with pytest.raises(KernelClosedError):
        session.project(_summary(1))
    assert _events(kernel_log, _STARTED) == [] and _events(kernel_log, _CLOSED) == []


def test_close_interrupts_the_in_flight_call_and_releases_queued_callers(solver_exe, tmp_path, kernel_log):
    conn = sqlite3.connect(str(tmp_path / "kernel-inflight.sqlite"))
    session = _session(solver_exe, tmp_path)
    try:
        _assert_summary(session.project(_summary(31)), 31)
        ((_, pid),) = _events(kernel_log, _STARTED)
        _freeze(pid)
        blocked, blocked_outcome = _run_in_thread(lambda: session.project(_summary(32)))
        _wait_blocked(blocked)
        queued, queued_outcome = _run_in_thread(lambda: session.project(_summary(33)))
        # 另一个线程在途时，事务内的调用也在拿锁前就被拒绝，不排队等锁。
        with TransactionManager(conn).transaction():
            with pytest.raises(RuntimeError, match="SQLite 事务内"):
                session.project(_summary(34))
        closer, closer_outcome = _run_in_thread(session.close)
        for thread in (closer, blocked, queued):
            thread.join(10)
            assert not thread.is_alive()
        assert closer_outcome["error"] is None
        assert isinstance(blocked_outcome["error"], KernelClosedError)
        assert isinstance(queued_outcome["error"], KernelClosedError)
        ((generation, reason, returncode),) = _events(kernel_log, _DISCARDED)
        assert (generation, reason.split("：")[0], returncode) == (1, "KernelClosedError", _KILLED_BY_SESSION)
        assert [generation for generation, _ in _events(kernel_log, _STARTED)] == [1]
        assert _is_gone(pid)
    finally:
        session.close()
        conn.close()


def test_default_session_is_shared_until_closed_then_recreated():
    close_default_kernel_session()
    first = default_kernel_session()
    assert default_kernel_session() is first
    _assert_summary(first.project(_summary(41)), 41)
    close_default_kernel_session()
    with pytest.raises(KernelClosedError):
        first.project(_summary(42))
    second = default_kernel_session()
    assert second is not first
    _assert_summary(second.project(_summary(43)), 43)
    close_default_kernel_session()


@pytest.fixture
def fresh_go_probe():
    """工具链探测按路径缓存结果；前后清空，让本用例的每次解析都真实运行一次 ``go version``。"""
    kernel_session._verified_go_toolchain.cache_clear()
    yield
    kernel_session._verified_go_toolchain.cache_clear()


def test_go_toolchain_must_be_a_runnable_go_1_27(tmp_path, monkeypatch, fresh_go_probe):
    # 正例：当前环境选定的工具链（APS_GO_WIN7_BIN 或默认安装位置）能运行，且确是 Go 1.27。
    go = resolve_go_binary()
    version = subprocess.run([go, "version"], env=go_command_env(), stdout=subprocess.PIPE, check=True).stdout
    assert version.startswith(b"go version go1.27"), version
    monkeypatch.setenv("APS_GO_WIN7_BIN", str(tmp_path / "missing-go"))
    with pytest.raises(KernelToolchainError, match="APS_GO_WIN7_BIN"):
        resolve_go_binary()
    # 一个能运行、但不是 Go 1.27 的程序（Python 解释器把 version 当脚本名，报错退出）。
    monkeypatch.setenv("APS_GO_WIN7_BIN", sys.executable)
    with pytest.raises(KernelToolchainError, match="APS_GO_WIN7_BIN"):
        resolve_go_binary()
    # 没设变量时只认默认安装位置：空家目录里没有它，照实报错并点名该位置。
    monkeypatch.delenv("APS_GO_WIN7_BIN")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    with pytest.raises(KernelToolchainError, match="APS_GO_WIN7_BIN") as missing:
        resolve_go_binary()
    assert str(tmp_path) in str(missing.value)


def test_fuzz_seed_event_verification_requires_all_domain_packages_and_nonzero_seeds():
    import json

    from tools import run_solver_go_fuzz as fuzz_mod

    assert fuzz_mod.MIN_TARGETS == 15
    assert len(fuzz_mod.REQUIRED_PACKAGES) == 9

    def _event_lines(targets, *, zero_seed_target=None, skip_pass_target=None):
        lines = [
            # 混入普通单测事件，核对不会误计为 Fuzz 目标
            json.dumps(
                {
                    "Action": "run",
                    "Package": f"{fuzz_mod.MODULE_PATH}/internal/decode",
                    "Test": "TestDecodeFuzzSeedsCover",
                }
            ),
            json.dumps(
                {
                    "Action": "pass",
                    "Package": f"{fuzz_mod.MODULE_PATH}/internal/decode",
                    "Test": "TestDecodeFuzzSeedsCover",
                }
            ),
        ]
        for pkg, name in targets:
            full_pkg = f"{fuzz_mod.MODULE_PATH}/{pkg}"
            lines.append(json.dumps({"Action": "run", "Package": full_pkg, "Test": name}))
            if (pkg, name) != zero_seed_target:
                lines.append(json.dumps({"Action": "pass", "Package": full_pkg, "Test": f"{name}/seed#0"}))
            if (pkg, name) != skip_pass_target:
                lines.append(json.dumps({"Action": "pass", "Package": full_pkg, "Test": name}))
        return "\n".join(lines) + "\n"

    base_targets = [(pkg, f"FuzzTarget{i}") for i, pkg in enumerate(fuzz_mod.REQUIRED_PACKAGES)]
    extra_targets = [(fuzz_mod.REQUIRED_PACKAGES[i % 9], f"FuzzExtra{i}") for i in range(6)]
    all_15 = base_targets + extra_targets

    # 正例：9 包 15 目标且每个目标至少 1 条直接种子子测试通过
    ok = fuzz_mod.verify_seed_events(fuzz_mod.read_seed_events(_event_lines(all_15)))
    assert ok.coverage_errors == []
    assert ok.missing == []
    assert len(ok.targets) == 15 and ok.seeds == 15

    # 负例 1：顶层 pass 但 0 条种子子测试必须拦截（防空种子假绿）
    zero_res = fuzz_mod.verify_seed_events(fuzz_mod.read_seed_events(_event_lines(all_15, zero_seed_target=all_15[0])))
    assert zero_res.coverage_errors == []
    assert zero_res.missing == [fuzz_mod.FuzzTarget(*all_15[0])]

    # 负例 2：顶层 run 但未 pass（如被跳过）不得在目标集中消失且必须拦截
    skip_res = fuzz_mod.verify_seed_events(fuzz_mod.read_seed_events(_event_lines(all_15, skip_pass_target=all_15[1])))
    assert skip_res.missing == [fuzz_mod.FuzzTarget(*all_15[1])]

    # 负例 3：少于 15 目标或缺必需领域包必须拦截
    short_res = fuzz_mod.verify_seed_events(fuzz_mod.read_seed_events(_event_lines(all_15[:-1])))
    assert any("15" in err for err in short_res.coverage_errors)
    without_first_pkg = [item for item in all_15 if item[0] != fuzz_mod.REQUIRED_PACKAGES[0]]
    missing_pkg_res = fuzz_mod.verify_seed_events(fuzz_mod.read_seed_events(_event_lines(without_first_pkg)))
    assert any(fuzz_mod.REQUIRED_PACKAGES[0] in err for err in missing_pkg_res.coverage_errors)


def test_dev_build_compiles_a_host_native_kernel_whatever_go_settings_the_shell_left_behind(
    tmp_path, monkeypatch, kernel_log
):
    # 终端残留的 GOFLAGS=-n（只打印命令不构建）、跨平台目标变量、go env 配置文件与不存在的 go.work 都不影响开发态编译：
    # 产物落在按宿主平台命名的缓存里，能被当前宿主直接拉起并完成一次帧往返。
    go_env_file = tmp_path / "go.env"
    go_env_file.write_text("GOFLAGS=-n\n", encoding="utf-8")
    monkeypatch.setenv("GOFLAGS", "-n")
    monkeypatch.setenv("GOOS", "linux" if sys.platform == "win32" else "windows")
    monkeypatch.setenv("GOARCH", "amd64")
    monkeypatch.setenv("GOENV", str(go_env_file))
    monkeypatch.setenv("GOWORK", str(tmp_path / "missing.work"))
    monkeypatch.delenv("APS_SOLVER_BIN", raising=False)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    exe = solver_binary_path()
    cache_dir = tmp_path / "aps-solver-dev-cache"
    assert os.path.dirname(exe) == str(cache_dir)
    assert os.path.basename(exe).startswith(f"aps-solver-{sys.platform}-{platform.machine().lower()}-")
    assert os.listdir(cache_dir) == [os.path.basename(exe)]
    session = _session(exe, tmp_path)
    try:
        _assert_summary(session.project(_summary(51)), 51)
    finally:
        session.close()
    assert _events(kernel_log, _CLOSED) == [(1, 0)]
    # 缓存已编好之后把工具链换成不是 Go 1.27 的程序：照实报错，不拿旧缓存顶替。
    monkeypatch.setenv("APS_GO_WIN7_BIN", sys.executable)
    with pytest.raises(KernelToolchainError, match="APS_GO_WIN7_BIN"):
        solver_binary_path()


def test_frame_limit_locked_decode_discard_stderr_cleanup_and_core_logger(
    solver_exe, tmp_path, monkeypatch, caplog, kernel_log
):
    """核对请求/响应帧限、锁内解码并发阻塞与坏进程废弃、空 stderr 清理容错与 AppLogger 共享 core 双日志实写。"""
    import io
    import struct

    from core.infrastructure.logging import AppLogger

    # 1) 请求超帧限在启动子进程前即拒（0 进程拉起），走公开 project() 入口。
    session = _session(solver_exe, tmp_path)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(wire, "MAX_WIRE_BODY_BYTES", 16)
            with pytest.raises(KernelProtocolError, match="超限"):
                session.project(_summary(5))
        assert session._generation == 0

        # 2) 响应帧头 det_len + obs_len > MAX_WIRE_BODY_BYTES 在分配正文前即拒。
        bad_header = struct.pack(
            "<QBBHIII",
            wire.WIRE_SCHEMA_HASH,
            wire.FRAME_OK,
            wire.CMD_PROJECT,
            0,
            1,
            wire.MAX_WIRE_BODY_BYTES,
            8,
        )
        fake_pipes = kernel_session.KernelPipes(
            popen=None,  # type: ignore[arg-type]
            stdin=io.BytesIO(),  # type: ignore[arg-type]
            stdout=io.BytesIO(bad_header),  # type: ignore[arg-type]
            stderr_log=io.BytesIO(),
        )
        with pytest.raises(KernelProtocolError, match="超限"):
            kernel_session._exchange(fake_pipes, wire.CMD_PROJECT, 1, b"")

        # 3) 首请求解码挂起时次请求必在 _call_lock 外阻塞；首请求解码抛 WireFormatError 释锁前废弃第 1 代，次请求在第 2 代成功。
        _assert_summary(session.project(_summary(5)), 5)
        assert session._generation == 1
        real_decode = wire.decode_project_response
        decode_entered, release_decode = threading.Event(), threading.Event()
        injected = {"done": False}

        def fail_once_blocking(data):
            if not injected["done"]:
                injected["done"] = True
                decode_entered.set()
                assert release_decode.wait(timeout=10)
                raise wire.WireFormatError("injected corrupt body")
            return real_decode(data)

        monkeypatch.setattr(wire, "decode_project_response", fail_once_blocking)
        first_thread, first_outcome = _run_in_thread(lambda: session.project(_summary(6)))
        assert decode_entered.wait(timeout=10)
        second_thread, second_outcome = _run_in_thread(lambda: session.project(_summary(7)))
        second_thread.join(0.15)
        assert second_thread.is_alive(), "锁内解码未结束前，次请求不得越过 _call_lock 复用第 1 代进程"
        assert session._generation == 1
        release_decode.set()
        first_thread.join(10)
        second_thread.join(10)
        assert not first_thread.is_alive() and not second_thread.is_alive()
        assert isinstance(first_outcome["error"], KernelProtocolError)
        assert "解码失败" in str(first_outcome["error"])
        _assert_summary(second_outcome["value"], 7)
        assert [generation for generation, _ in _events(kernel_log, _STARTED)] == [1, 2]
        ((discarded_gen, discarded_reason, _returncode),) = _events(kernel_log, _DISCARDED)
        assert discarded_gen == 1 and discarded_reason.startswith("WireFormatError")
    finally:
        session.close()

    # 4) remove_empty_stderr_log 对不存在静默返回，对其他 OSError 仅记 warning 不抛出。
    kernel_session.remove_empty_stderr_log(str(tmp_path / "missing.stderr.log"))
    empty_file = tmp_path / "locked.stderr.log"
    empty_file.write_bytes(b"")
    monkeypatch.setattr(os, "remove", lambda _p: (_ for _ in ()).throw(PermissionError("locked")))
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        kernel_session.remove_empty_stderr_log(str(empty_file))
    assert "清理空的内核 stderr 日志失败" in caplog.text

    # 5) AppLogger：APS 独占管理、core 共享 handlers 且保持 propagate=True 供 caplog，实发 INFO/ERROR 双日志文件真实命中。
    log_dir = tmp_path / "app-logs"
    app_logger = AppLogger(app_name="APS", log_dir=str(log_dir), log_level="WARNING")
    app_logger2 = None
    try:
        core_logger = logging.getLogger("core")
        assert core_logger.propagate is True
        assert core_logger.handlers == app_logger.logger.handlers
        assert core_logger.level == logging.WARNING
        app_logger2 = AppLogger(app_name="APS", log_dir=str(log_dir), log_level="INFO")
        assert app_logger2.logger.level == logging.INFO and core_logger.level == logging.INFO
        error_path = os.path.abspath(str(log_dir / "aps_error.log"))
        for handler in app_logger2.logger.handlers:
            if isinstance(handler, logging.FileHandler) and os.path.abspath(handler.baseFilename) == error_path:
                assert handler.level == logging.ERROR
            else:
                assert handler.level == logging.INFO

        probe_logger = logging.getLogger("core.test_kernel_dual_log")
        info_marker = "core-dual-log-info-probe"
        error_marker = "core-dual-log-error-probe"
        probe_logger.info(info_marker)
        probe_logger.error(error_marker)
        for handler in app_logger2.logger.handlers:
            handler.flush()
        main_log_text = (log_dir / "aps.log").read_text(encoding="utf-8")
        error_log_text = (log_dir / "aps_error.log").read_text(encoding="utf-8")
        assert main_log_text.count(info_marker) == 1
        assert main_log_text.count(error_marker) == 1
        assert error_log_text.count(info_marker) == 0
        assert error_log_text.count(error_marker) == 1
    finally:
        if app_logger2 is not None:
            app_logger2._reset_handlers()
        else:
            app_logger._reset_handlers()
