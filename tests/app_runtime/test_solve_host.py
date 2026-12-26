"""一次性求解进程宿主 ``SolveHost`` 的生命周期：用真实 aps-solver 跑合成求解请求，按“执行阶段 × 外部事件”逐格核对交付、
打断、超时、异常退出与回收（零孤儿、至多一个求解子进程、进度不串台），以及内核自己对父进程断开的自退。"""

import os
import signal
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from core.infrastructure import kernel_session
from core.infrastructure import wire_codec as wire
from core.infrastructure.kernel_session import (
    KernelAdmissionError,
    KernelClosedError,
    KernelProtocolError,
    KernelTimeoutError,
    read_exact,
    solver_binary_path,
    write_all,
)
from core.infrastructure.solve_host import SOLVE_STAGE_CODES, SolveHost
from core.infrastructure.transaction import TransactionManager
from tests._support.solve_host_support import wait_solve_progress
from tests._support.synthetic_solve_request import synthetic_solve_request

# 一次 improve + 深入档求解持续数秒、写出十几帧进度（本机约 3 秒，首帧约 0.4 秒）。
HEAVY = synthetic_solve_request(200, 5, days=120)
LIGHT = synthetic_solve_request(4, 3, algo_mode=wire.SOLVE_ALGO_GREEDY)
_KILLED = 1 if sys.platform == "win32" else -signal.SIGKILL
_EXTERNAL_KILL = signal.SIGTERM if sys.platform == "win32" else signal.SIGKILL


@pytest.fixture(scope="module")
def solver_exe():
    return solver_binary_path()


@pytest.fixture
def log_dir(tmp_path, monkeypatch, solver_exe):
    """求解日志写进本用例的临时日志目录；内核直接用已编译好的那份，不在用例里定位或编译。"""
    path = tmp_path / "logs"
    monkeypatch.setenv("APS_LOG_DIR", str(path))
    monkeypatch.setenv("APS_SOLVER_BIN", solver_exe)
    return path


@pytest.fixture
def launched(monkeypatch):
    """记下宿主拉起的每个求解子进程（真实进程），并核对拉起新进程时此前的都已被回收。"""
    processes = []

    class RecordingPopen(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            assert all(p.returncode is not None for p in processes), "同一宿主同时只有一个求解子进程"
            super().__init__(*args, **kwargs)
            processes.append(self)

    monkeypatch.setattr(subprocess, "Popen", RecordingPopen)
    return processes


def _solve_log(log_dir):
    return log_dir / f"kernel-solve-{os.getpid()}.stderr.log"


def _assert_reaped(process, returncode):
    assert process.returncode == returncode
    assert process.stdin.closed and process.stdout.closed
    if sys.platform != "win32":
        with pytest.raises(ProcessLookupError):
            os.kill(process.pid, 0)


def _run_in_thread(host, run_ref, request):
    outcome = {}

    def target():
        try:
            outcome["result"] = host.run(run_ref, request)
        except BaseException as exc:  # 线程里的任何结局都交回测试线程断言
            outcome["error"] = exc

    thread = threading.Thread(target=target, name="solve-" + run_ref)
    thread.start()
    return thread, outcome


def test_solve_streams_monotonic_progress_and_delivers_the_final_frame(log_dir, launched):
    host = SolveHost()
    seen = []
    stop = threading.Event()

    def poll():
        while not stop.is_set():
            progress = host.progress_for("run-a")
            assert host.progress_for("run-b") is None, "进度绑定本次运行，别的运行查不到"
            if progress is not None and (not seen or seen[-1] != progress):
                seen.append(progress)
            time.sleep(0.002)

    with ThreadPoolExecutor(max_workers=1) as pool:
        poller = pool.submit(poll)
        try:
            response, elapsed_us = host.run("run-a", HEAVY)
        finally:
            stop.set()
            poller.result()
    assert len(seen) >= 2, seen
    totals = {p["total_budget_decodes"] for p in seen}
    assert totals == {1168}
    completed = [p["completed_decodes"] for p in seen]
    assert completed == sorted(completed) and 0 <= completed[0] and completed[-1] <= 1168
    assert {p["stage"] for p in seen} <= set(SOLVE_STAGE_CODES.values())
    assert isinstance(response, wire.SolveResponse) and response.has_selected_card
    assert response.proc_budget_decodes == 1168 and response.proc_consumed_decodes >= completed[-1]
    assert elapsed_us >= 0
    assert host.progress_for("run-a") is None
    [process] = launched
    _assert_reaped(process, 0)
    host.close()
    assert not log_dir.exists() or os.listdir(log_dir) == []


def test_closed_host_encodes_and_launches_nothing(log_dir, launched, monkeypatch):
    """已关闭的宿主在编码整帧求解请求之前就拒绝：不编码、不拉起进程、不建日志。"""
    encodes = []
    encode = wire.encode_solve_request

    def counting_encode(request):
        encodes.append(None)
        return encode(request)

    monkeypatch.setattr(wire, "encode_solve_request", counting_encode)
    open_host = SolveHost()
    open_host.run("run-open", LIGHT)
    open_host.close()
    assert len(encodes) == 1 and len(launched) == 1, "计数替身截住了宿主的整帧编码"
    host = SolveHost()
    host.close()
    host.close()
    with pytest.raises(KernelClosedError):
        host.run("run-closed", LIGHT)
    assert len(encodes) == 1 and len(launched) == 1
    assert not _solve_log(log_dir).exists()


def test_solve_inside_a_transaction_is_rejected_before_any_process(log_dir, launched, tmp_path):
    host = SolveHost()
    conn = sqlite3.connect(str(tmp_path / "solve-tx.sqlite"))
    try:
        for begin_immediate in (False, True):
            with TransactionManager(conn).transaction(begin_immediate=begin_immediate):
                with pytest.raises(RuntimeError, match="SQLite 事务内") as rejected:
                    host.run("run-tx", LIGHT)
                assert type(rejected.value) is RuntimeError
        assert launched == []
        host.run("run-tx", LIGHT)
        assert len(launched) == 1
    finally:
        host.close()
        conn.close()


def test_close_racing_the_launch_reaps_the_just_started_child(log_dir, monkeypatch):
    """Popen 刚返回、还没登记时被关闭：启动线程当场强杀、回收、关句柄，不留迟到的孤儿。"""
    host = SolveHost()
    processes = []

    class ClosingPopen(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            processes.append(self)
            host.close()

    monkeypatch.setattr(subprocess, "Popen", ClosingPopen)
    with pytest.raises(KernelClosedError):
        host.run("run-w2", HEAVY)
    [process] = processes
    _assert_reaped(process, _KILLED)
    assert not _solve_log(log_dir).exists()


def test_close_during_the_solve_interrupts_and_reaps_it(log_dir, launched):
    host = SolveHost()
    thread, outcome = _run_in_thread(host, "run-w3", HEAVY)
    wait_solve_progress(host, "run-w3")
    started = time.monotonic()
    host.close()
    assert time.monotonic() - started < 0.5, "close() 不等在途求解结束"
    thread.join(30)
    assert not thread.is_alive()
    assert isinstance(outcome["error"], KernelClosedError), outcome
    assert host.progress_for("run-w3") is None
    [process] = launched
    _assert_reaped(process, _KILLED)


def test_watchdog_timeout_kills_the_solve(log_dir, launched):
    host = SolveHost(timeout_seconds=0.5)
    with pytest.raises(KernelTimeoutError):
        host.run("run-timeout", HEAVY)
    assert host.progress_for("run-timeout") is None
    [process] = launched
    _assert_reaped(process, _KILLED)
    host.close()


class _EofGate:
    """真实 stdout 管道，读到 EOF 时先等测试放行：让关闭确定地落在看门狗强杀之后、交付分界之前。"""

    def __init__(self, raw, gate):
        self._raw, self._gate = raw, gate

    def readinto(self, view):
        count = self._raw.readinto(view)
        if not count:
            assert self._gate.wait(30)
        return count

    def close(self):
        self._raw.close()


def test_watchdog_timeout_is_not_washed_out_by_a_following_close(log_dir, monkeypatch):
    host = SolveHost(timeout_seconds=0.5)
    killed, closed = threading.Event(), threading.Event()
    processes = []

    class GatedPopen(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            processes.append(self)
            self.stdout = _EofGate(self.stdout, closed)

        def kill(self):
            super().kill()
            killed.set()

    def close_after_watchdog():
        assert killed.wait(30)
        host.close()
        closed.set()

    monkeypatch.setattr(subprocess, "Popen", GatedPopen)
    closer = threading.Thread(target=close_after_watchdog)
    closer.start()
    with pytest.raises(KernelTimeoutError):
        host.run("run-timeout-then-close", HEAVY)
    closer.join(30)
    assert closed.is_set()
    [process] = processes
    assert process.returncode == _KILLED


def _gate_first_wait(monkeypatch, before_wait):
    """收齐终帧、发完 ``CMD_SHUTDOWN`` 后调用线程第一次 ``wait()`` 之前先跑 ``before_wait``：确定地命中“终帧已收、退出未确认”。
    记下的进程被强杀时置位 ``killed``。"""
    processes = []

    class GatedWaitPopen(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            processes.append(self)
            self.gated = False
            self.killed = threading.Event()

        def kill(self):
            super().kill()
            self.killed.set()

        def wait(self, timeout=None):
            if not self.gated:
                self.gated = True
                before_wait(self)
            return super().wait(timeout)

    monkeypatch.setattr(subprocess, "Popen", GatedWaitPopen)
    return processes


def test_close_after_the_final_frame_but_before_exit_is_confirmed_interrupts(log_dir, monkeypatch):
    host = SolveHost()
    processes = _gate_first_wait(monkeypatch, lambda _process: host.close())
    with pytest.raises(KernelClosedError):
        host.run("run-w4-close", LIGHT)
    [process] = processes
    assert process.returncode is not None and process.stdout.closed


def test_watchdog_covers_waiting_for_the_exit_after_the_final_frame(log_dir, monkeypatch):
    """收完终帧后迟迟确认不了退出：看门狗照样强杀并记超时，即便子进程其实已以 0 退出。"""
    host = SolveHost(timeout_seconds=0.5)
    processes = _gate_first_wait(monkeypatch, lambda process: process.killed.wait(30))
    with pytest.raises(KernelTimeoutError):
        host.run("run-w4-timeout", LIGHT)
    [process] = processes
    assert process.killed.is_set() and process.returncode is not None and process.stdout.closed
    host.close()


def test_external_kill_of_the_solve_is_a_protocol_error(log_dir, launched):
    host = SolveHost()
    thread, outcome = _run_in_thread(host, "run-killed", HEAVY)
    wait_solve_progress(host, "run-killed")
    os.kill(launched[0].pid, _EXTERNAL_KILL)
    thread.join(30)
    assert not thread.is_alive()
    assert isinstance(outcome["error"], KernelProtocolError), outcome
    [process] = launched
    assert process.returncode is not None and process.stdout.closed
    host.close()


@pytest.mark.skipif(sys.platform == "win32", reason="用 POSIX 脚本冒充内核写半帧")
def test_half_frame_then_clean_exit_is_a_protocol_error(tmp_path, monkeypatch, log_dir):
    """内核写到一帧中途就退出（哪怕退出码是 0）：不是交付，是协议错。"""
    fake = tmp_path / "half-frame-solver"
    header = struct.pack("<QBBHIII", wire.WIRE_SCHEMA_HASH, wire.FRAME_SOLVE_PROGRESS, wire.CMD_SOLVE, 0, 1, 12, 0)
    fake.write_text(
        f"#!{sys.executable} -I\n"
        "import struct, sys\n"
        "head = sys.stdin.buffer.read(20)\n"
        "sys.stdin.buffer.read(struct.unpack('<QBBHII', head)[5])\n"
        f"sys.stdout.buffer.write({header + b'12345'!r})\n"
        "sys.stdout.buffer.flush()\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    monkeypatch.setenv("APS_SOLVER_BIN", str(fake))
    host = SolveHost()
    with pytest.raises(KernelProtocolError, match="中途结束"):
        host.run("run-half-frame", LIGHT)
    host.close()


def test_admission_rejection_is_delivered_after_a_clean_exit(log_dir, launched):
    host = SolveHost()
    rejected = LIGHT._replace(solve_authorizations=[wire.SolveAuthorizationRow(9, 0, True, wire.SOLVE_SKILL_EXPERT)])
    with pytest.raises(KernelAdmissionError) as admission:
        host.run("run-rejected", rejected)
    assert admission.value.code == wire.REJECT_INVALID_SOLVE_AUTHORIZATION
    [process] = launched
    _assert_reaped(process, 0)
    host.close()


def test_runs_on_one_host_are_serialized_to_one_child_at_a_time(log_dir, launched):
    host = SolveHost()
    runs = [_run_in_thread(host, f"run-serial-{k}", LIGHT) for k in range(3)]
    for thread, outcome in runs:
        thread.join(30)
        assert isinstance(outcome["result"][0], wire.SolveResponse), outcome
    assert len(launched) == 3
    assert all(process.returncode == 0 for process in launched)
    host.close()


def test_stderr_log_is_truncated_over_the_limit_and_dropped_when_empty(log_dir, monkeypatch):
    log = _solve_log(log_dir)
    sizes_at_launch = []

    class SizingPopen(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            sizes_at_launch.append(os.path.getsize(log))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", SizingPopen)
    host = SolveHost()
    log_dir.mkdir()
    log.write_bytes(b"x" * (kernel_session._STDERR_LOG_LIMIT_BYTES + 1))
    host.run("run-log-over-limit", LIGHT)
    assert sizes_at_launch == [0], "启动前把超限的日志截断"
    assert not log.exists(), "内核没写 stderr 的空日志不留在日志目录"
    log.write_bytes(b"panic: earlier solve\n")
    host.run("run-log-kept", LIGHT)
    assert sizes_at_launch == [0, len(b"panic: earlier solve\n")]
    assert log.read_bytes() == b"panic: earlier solve\n", "写过的日志照留、不截断"
    host.close()
    assert log.read_bytes() == b"panic: earlier solve\n"


def _frames(data):
    """把一段 stdout 字节切成完整响应帧的帧类型序列（末尾不完整的半帧不计）。"""
    kinds, offset = [], 0
    while offset + wire.RESPONSE_HEADER_SIZE <= len(data):
        header = wire.decode_response_header(data[offset : offset + wire.RESPONSE_HEADER_SIZE])
        end = offset + wire.RESPONSE_HEADER_SIZE + header.det_len + header.obs_len
        if end > len(data):
            break
        kinds.append(header.frame_kind)
        offset = end
    return kinds


def test_solver_exits_70_at_once_when_the_parent_closes_stdin_mid_solve(solver_exe):
    """先真实读到一帧求解进度（求解已在跑）再关 stdin：内核不算完就以 70 退出，剩下的输出里没有终帧。
    30 秒看门狗强杀不退出的内核并记下超时，超时一律判失败。"""
    body = wire.encode_solve_request(HEAVY)
    child = subprocess.Popen([solver_exe], stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
    timed_out = threading.Event()

    def kill_on_timeout():
        timed_out.set()
        child.kill()

    watchdog = threading.Timer(30, kill_on_timeout)
    watchdog.start()
    try:
        write_all(child.stdin, wire.encode_request_header(wire.CMD_SOLVE, 1, len(body)) + body)
        header = wire.decode_response_header(read_exact(child.stdout, wire.RESPONSE_HEADER_SIZE))
        assert (header.frame_kind, header.command_id, header.request_seq, header.obs_len) == (
            wire.FRAME_SOLVE_PROGRESS,
            wire.CMD_SOLVE,
            1,
            0,
        )
        progress = wire.decode_solve_progress(read_exact(child.stdout, header.det_len))
        assert progress.completed_decodes < progress.total_budget_decodes, progress
        child.stdin.close()
        rest = child.stdout.read()
        returncode = child.wait()
    finally:
        watchdog.cancel()
        if child.poll() is None:
            child.kill()
        child.wait()
        child.stdin.close()
        child.stdout.close()
    assert not timed_out.is_set(), "关 stdin 后 30 秒内核仍没退出，被看门狗强杀"
    assert returncode == 70
    assert wire.FRAME_OK not in _frames(rest), "求解途中父进程断开，内核不算完就退出"


def test_solver_exits_71_when_the_parent_closes_stdin_inside_a_frame(solver_exe):
    body = wire.encode_solve_request(LIGHT)
    request = wire.encode_request_header(wire.CMD_SOLVE, 1, len(body)) + body[: len(body) // 2]
    completed = subprocess.run([solver_exe], input=request, stdout=subprocess.PIPE, timeout=30)
    assert completed.stdout == b"", "帧头或请求体被截断时内核不向 stdout 写任何字节"
    assert completed.returncode == 71


@pytest.mark.parametrize(
    ("frame_kind", "obs_len"),
    [
        (wire.FRAME_OK, 0),
        (wire.FRAME_ADMISSION_REJECTED, 0),
        (wire.FRAME_SOLVE_PROGRESS, 8),
        (99, 0),
    ],
)
def test_decode_response_header_rejects_mismatched_observation_length(frame_kind, obs_len):
    bad_header = struct.pack("<QBBHIII", wire.WIRE_SCHEMA_HASH, frame_kind, wire.CMD_SOLVE, 0, 1, 0, obs_len)
    with pytest.raises(wire.WireFormatError):
        wire.decode_response_header(bad_header)


def test_solve_host_enforces_64mib_request_and_response_frame_limits(log_dir, launched, monkeypatch):
    import io

    host = SolveHost()
    try:
        monkeypatch.setattr(wire, "encode_solve_request", lambda _req: b"x" * (wire.MAX_WIRE_BODY_BYTES + 1))
        with pytest.raises(KernelProtocolError, match="超限"):
            host.run("run-oversize-req", LIGHT)
        assert launched == []

        bad_header = struct.pack(
            "<QBBHIII",
            wire.WIRE_SCHEMA_HASH,
            wire.FRAME_OK,
            wire.CMD_SOLVE,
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
            host._stream("run-oversize-resp", fake_pipes, b"")
    finally:
        host.close()
