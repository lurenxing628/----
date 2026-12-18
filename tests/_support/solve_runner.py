"""测试侧的一次 CMD_SOLVE：拉起一个 aps-solver（``solver_binary_path()``：``APS_SOLVER_BIN`` 或仓外开发构建），可给子进程设
``GOMAXPROCS``，写一帧 CMD_SOLVE，逐帧收进度帧（确定性体是 SolveProgress、观测体为空）直到终帧，再发 CMD_SHUTDOWN 等它以 0
退出。每帧都核命令号与请求序号。看门狗覆盖拉起进程之后到子进程退出的全程：超时强杀子进程，并按超时报错。

这是测试专用的并行度控制；生产的求解进程由 ``core.infrastructure.solve_host.SolveHost`` 管，两者互不导入。
"""

from __future__ import annotations

import io
import os
import subprocess
import threading
from pathlib import Path
from typing import NamedTuple, Optional, Tuple, cast

from core.infrastructure import wire_codec
from core.infrastructure.kernel_session import KernelProtocolError, read_exact, solver_binary_path, write_all

_REJECT_NAMES = {value: name for name, value in vars(wire_codec).items()
                 if name.startswith("REJECT_") and isinstance(value, int)}
_SEQ = 1
# 看门狗只防内核卡死拖住整轮测试；最重的测试求解（五分厂深入档）一次不到一分钟。
_TIMEOUT_SECONDS = 300.0


class SolveRun(NamedTuple):
    """按到达顺序的进度帧、终帧响应、终帧确定性体的原始字节与终帧观测的耗时。"""

    progress: Tuple[wire_codec.SolveProgress, ...]
    response: wire_codec.SolveResponse
    det: bytes
    elapsed_us: int


def _stream(stdin: io.FileIO, stdout: io.FileIO, body: bytes) -> SolveRun:
    write_all(stdin, wire_codec.encode_request_header(wire_codec.CMD_SOLVE, _SEQ, len(body)))
    write_all(stdin, body)
    progress = []
    while True:
        header = wire_codec.decode_response_header(read_exact(stdout, wire_codec.RESPONSE_HEADER_SIZE))
        if header.command_id != wire_codec.CMD_SOLVE or header.request_seq != _SEQ:
            raise AssertionError(f"aps-solver 的帧与在途请求对不上：命令 {header.command_id}，序号 "
                                 f"{header.request_seq}")
        det = read_exact(stdout, header.det_len)
        obs = read_exact(stdout, header.obs_len)
        if header.frame_kind == wire_codec.FRAME_SOLVE_PROGRESS:
            if obs:
                raise AssertionError("进度帧带了观测体")
            progress.append(wire_codec.decode_solve_progress(det))
            continue
        if header.frame_kind == wire_codec.FRAME_ADMISSION_REJECTED:
            rejection = wire_codec.decode_admission_rejection(det)
            raise AssertionError(f"aps-solver 拒绝了 CMD_SOLVE：{_REJECT_NAMES[rejection.code]}"
                                 f"（{rejection.code}），下标 {rejection.subject_idx}")
        if header.frame_kind != wire_codec.FRAME_OK:
            raise AssertionError(f"aps-solver 回了未知帧类型 {header.frame_kind}")
        elapsed_us = wire_codec.decode_command_observation(obs).elapsed_us
        if elapsed_us < 0:
            raise AssertionError(f"aps-solver 终帧观测体的耗时为负：{elapsed_us}")
        return SolveRun(tuple(progress), wire_codec.decode_solve_response(det), det, elapsed_us)


def _timed_out(stderr_path: Path) -> AssertionError:
    return AssertionError(f"aps-solver 超过 {_TIMEOUT_SECONDS:g} 秒没跑完这次 CMD_SOLVE，看门狗已强杀子进程"
                          f"（stderr 见 {stderr_path}）")


def run_solve(request: wire_codec.SolveRequest, *, stderr_path: Path, gomaxprocs: Optional[int] = None) -> SolveRun:
    """一帧必须求解成功的 CMD_SOLVE（准入拒绝报出拒绝码名与下标）；``gomaxprocs`` 给子进程设 ``GOMAXPROCS``，不给时沿用
    测试进程的环境。stderr 追加写进 ``stderr_path``（仓外临时目录）。"""
    env = dict(os.environ)
    if gomaxprocs is not None:
        env["GOMAXPROCS"] = str(gomaxprocs)
    body = wire_codec.encode_solve_request(request)
    with open(stderr_path, "ab") as stderr:
        child = subprocess.Popen([solver_binary_path()], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=stderr, bufsize=0, env=env)
        stdin, stdout = cast(io.FileIO, child.stdin), cast(io.FileIO, child.stdout)
        expired = threading.Event()

        def expire() -> None:
            expired.set()
            child.kill()

        watchdog = threading.Timer(_TIMEOUT_SECONDS, expire)
        watchdog.daemon = True
        watchdog.start()
        try:
            try:
                run = _stream(stdin, stdout, body)
                write_all(stdin, wire_codec.encode_request_header(wire_codec.CMD_SHUTDOWN, _SEQ + 1, 0))
                stdin.close()
                rc = child.wait()
            except (OSError, KernelProtocolError) as exc:
                if expired.is_set():
                    raise _timed_out(stderr_path) from exc
                raise
            if expired.is_set():
                raise _timed_out(stderr_path)
            if rc != 0:
                raise AssertionError(f"aps-solver 停机后退出码 {rc}（stderr 见 {stderr_path}）")
            return run
        finally:
            watchdog.cancel()
            if child.poll() is None:
                child.kill()
                child.wait()
            stdout.close()
            if not stdin.closed:
                stdin.close()

