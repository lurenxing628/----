"""aps-solver 一次性求解进程宿主（``SolveHost``）与求解阶段的公开阶段码。

每次 ``run`` 拉起一个新的 aps-solver 子进程（Windows 下无窗口、低于正常优先级），写一帧 ``CMD_SOLVE``，单线程流式读帧：进度帧
只原子替换内存里本次运行的进度快照（零 SQLite 写），终帧之后写 ``CMD_SHUTDOWN``、关 stdin、等子进程退出，再在 ``_lock`` 内做唯一
的交付分界判定。

- ``_lock`` 只护 ``(closed, active, abort_reason, progress)``，持有时不读写管道、不等进程；``_call_lock`` 让同一宿主任一时刻至多
  一个求解子进程。
- 调用线程是子进程唯一的 ``wait()`` 与句柄关闭者。``close()`` 与看门狗只在 ``_lock`` 内对已登记的子进程首次记下打断原因并强杀，
  原因一经记下不再覆盖：超时不被随后的关闭洗白，关闭也不被当成内核失败。
- 看门狗覆盖写请求起至子进程退出止；交付分界撤销登记，此后的关闭不打断这次已交付的结果。

宿主不做任何“内核失败改用 Python 计算”的退路，也只在一切 SQLite 事务之外求解：``run`` 进门先查当前线程的事务深度。
"""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
from typing import Any, Dict, Optional, Tuple, Union

from core.infrastructure import wire_codec
from core.infrastructure.kernel_session import (
    KernelAdmissionError,
    KernelClosedError,
    KernelPipes,
    KernelProtocolError,
    KernelTimeoutError,
    launch_kernel,
    read_exact,
    remove_empty_stderr_log,
    solver_binary_path,
    stderr_log_path,
    write_all,
)
from core.infrastructure.transaction import has_active_transaction_on_current_thread

logger = logging.getLogger(__name__)

# 求解阶段（``SolveStage``）的唯一公开阶段码：进度快照、候选来源与保存的优化过程都按这张表把线上阶段号翻成阶段码。
SOLVE_STAGE_CODES = {
    wire_codec.SOLVE_STAGE_CONSTRUCT: "construct",
    wire_codec.SOLVE_STAGE_INSERT_ONLY: "insert_only",
    wire_codec.SOLVE_STAGE_CUTPOINTS: "cutpoints",
    wire_codec.SOLVE_STAGE_RELAX: "relax",
    wire_codec.SOLVE_STAGE_PROFILES: "profiles",
    wire_codec.SOLVE_STAGE_GRAPH_READY: "graph_ready",
    wire_codec.SOLVE_STAGE_REPAIR: "repair",
    wire_codec.SOLVE_STAGE_VNS: "vns",
    wire_codec.SOLVE_STAGE_ITERATED_GREEDY: "iterated_greedy",
}

_SOLVE_TIMEOUT_SECONDS = 600.0
_SOLVE_STDERR_LOG_NAME = "kernel-solve-{pid}.stderr.log"
_SOLVE_CREATION_FLAGS = (
    subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS if sys.platform == "win32" else 0
)
# 一次性求解进程只收这一帧请求，响应帧都回显这个序号。
_SOLVE_SEQ = 1
_TIMEOUT = "timeout"
_CLOSED = "closed"

_SolveOutcome = Tuple[Union[wire_codec.SolveResponse, wire_codec.AdmissionRejection], int]


def _kill(popen: subprocess.Popen[bytes]) -> None:
    """强杀求解子进程（看门狗、``close()`` 与调用线程回收共用）。进程可能已自行退出、或调用线程正阻塞在它的 ``wait()`` 里：POSIX
    上进程刚被回收、退出码还没记下时，Python 3.8 的 ``kill`` 会报进程不存在，这时它已经退出，无需再杀。"""
    try:
        popen.kill()
    except ProcessLookupError:
        pass


class SolveHost:
    """由排产运行时唯一持有的求解进程宿主；构造不定位内核、不起进程，``close()`` 之后不可再用。"""

    def __init__(self, *, timeout_seconds: float = _SOLVE_TIMEOUT_SECONDS) -> None:
        self._timeout_seconds = timeout_seconds
        self._call_lock = threading.Lock()
        self._lock = threading.Lock()
        self._closed = False
        self._active: Optional[subprocess.Popen[bytes]] = None
        self._abort_reason: Optional[str] = None
        self._progress: Optional[Tuple[str, wire_codec.SolveProgress]] = None

    def run(self, run_ref: str, request: wire_codec.SolveRequest) -> Tuple[wire_codec.SolveResponse, int]:
        """拉起一个求解子进程跑完一帧 ``CMD_SOLVE``，返回终帧 ``SolveResponse`` 与终帧观测的内核用时（微秒）。

        准入拒绝抛 ``KernelAdmissionError``；交付分界前被关闭抛 ``KernelClosedError``；看门狗超时抛 ``KernelTimeoutError``；
        非零退出、半帧、提前 EOF 或帧对不上抛 ``KernelProtocolError``。"""
        if has_active_transaction_on_current_thread():
            raise RuntimeError("aps-solver 求解不能发生在 SQLite 事务内：请先退出读快照或写事务，再在事务外求解。")
        with self._call_lock:
            with self._lock:
                if self._closed:
                    raise KernelClosedError("aps-solver 求解宿主已关闭")
            body = wire_codec.encode_solve_request(request)
            if len(body) > wire_codec.MAX_WIRE_BODY_BYTES:
                raise KernelProtocolError(
                    f"aps-solver 求解请求体长度超限：{len(body)} > {wire_codec.MAX_WIRE_BODY_BYTES}"
                )
            stderr_path = stderr_log_path(_SOLVE_STDERR_LOG_NAME)
            child = launch_kernel(solver_binary_path(), stderr_path, creationflags=_SOLVE_CREATION_FLAGS)
            logger.info("aps-solver 求解进程已启动：run_ref=%s pid=%d", run_ref, child.popen.pid)
            try:
                with self._lock:
                    registered = not self._closed
                    if registered:
                        self._active, self._abort_reason = child.popen, None
                if not registered:
                    raise KernelClosedError("aps-solver 求解宿主在拉起求解进程途中被关闭")
                return self._solve(run_ref, child, body)
            finally:
                # ``_call_lock`` 串行化各次求解，进度快照此时只可能属于本次运行：清掉它，绝不残留到下一次运行。
                with self._lock:
                    self._active, self._progress = None, None
                _kill(child.popen)
                returncode = child.popen.wait()
                child.close_handles()
                remove_empty_stderr_log(stderr_path)
                logger.info("aps-solver 求解进程已回收：run_ref=%s 退出码 %s", run_ref, returncode)

    def progress_for(self, run_ref: str) -> Optional[Dict[str, Any]]:
        """``run_ref`` 这次求解最近一帧进度的公开快照；还没收到进度帧、已结束或在算别的运行时返回 None。只读内存。"""
        with self._lock:
            snapshot = self._progress
        if snapshot is None or snapshot[0] != run_ref:
            return None
        progress = snapshot[1]
        return {
            "completed_decodes": progress.completed_decodes,
            "total_budget_decodes": progress.total_budget_decodes,
            "stage": SOLVE_STAGE_CODES[progress.stage],
        }

    def close(self) -> None:
        """关闭宿主（幂等、不可逆）：之后 ``run`` 一律 ``KernelClosedError``；交付分界前的在途求解记下关闭原因并被强杀，由它的
        调用线程回收。不等在途求解结束。"""
        with self._lock:
            self._closed = True
            if self._active is not None and self._abort_reason is None:
                self._abort_reason = _CLOSED
                _kill(self._active)

    def _expire(self, popen: subprocess.Popen[bytes]) -> None:
        with self._lock:
            if self._active is popen and self._abort_reason is None:
                self._abort_reason = _TIMEOUT
                _kill(popen)

    def _solve(self, run_ref: str, child: KernelPipes, body: bytes) -> Tuple[wire_codec.SolveResponse, int]:
        watchdog = threading.Timer(self._timeout_seconds, self._expire, (child.popen,))
        watchdog.daemon = True
        watchdog.start()
        try:
            try:
                outcome = self._stream(run_ref, child, body)
                write_all(child.stdin, wire_codec.encode_request_header(wire_codec.CMD_SHUTDOWN, 0, 0))
                child.stdin.close()
                returncode = child.popen.wait()
            finally:
                watchdog.cancel()
        except (OSError, wire_codec.WireFormatError, KernelProtocolError) as exc:
            raise self._settle() or KernelProtocolError(f"aps-solver 求解管道或帧出错：{exc}") from exc
        interruption = self._settle()
        if interruption is not None:
            raise interruption
        if returncode != 0:
            raise KernelProtocolError(f"aps-solver 求解进程退出码 {returncode}")
        final, elapsed_us = outcome
        if isinstance(final, wire_codec.AdmissionRejection):
            raise KernelAdmissionError(final.code, final.subject_idx)
        return final, elapsed_us

    def _settle(self) -> Optional[RuntimeError]:
        """唯一交付分界：撤销子进程登记（此后关闭与看门狗都不再碰它），按首次记下的打断原因给出打断异常；没被打断返回 None。"""
        with self._lock:
            self._active = None
            reason = self._abort_reason
        if reason == _TIMEOUT:
            return KernelTimeoutError(f"aps-solver 求解超过 {self._timeout_seconds} 秒未完成")
        if reason == _CLOSED:
            return KernelClosedError("aps-solver 求解在交付前被关闭")
        return None

    def _stream(self, run_ref: str, child: KernelPipes, body: bytes) -> _SolveOutcome:
        """写一帧求解请求，逐帧读到终帧：进度帧原子替换本次运行的进度快照，终帧解出结果或准入拒绝与内核用时。"""
        write_all(child.stdin, wire_codec.encode_request_header(wire_codec.CMD_SOLVE, _SOLVE_SEQ, len(body)))
        write_all(child.stdin, body)
        completed = 0
        while True:
            header = wire_codec.decode_response_header(read_exact(child.stdout, wire_codec.RESPONSE_HEADER_SIZE))
            kind = header.frame_kind
            if header.command_id != wire_codec.CMD_SOLVE or header.request_seq != _SOLVE_SEQ:
                raise KernelProtocolError(
                    f"aps-solver 的求解响应帧对不上：命令 {header.command_id}，序号 {header.request_seq}，"
                    f"帧类型 {kind}，观测体 {header.obs_len} 字节"
                )
            if header.det_len + header.obs_len > wire_codec.MAX_WIRE_BODY_BYTES:
                raise KernelProtocolError(
                    f"aps-solver 的求解响应体总长度超限：{header.det_len + header.obs_len} > {wire_codec.MAX_WIRE_BODY_BYTES}"
                )
            det = read_exact(child.stdout, header.det_len)
            if kind == wire_codec.FRAME_SOLVE_PROGRESS:
                progress = wire_codec.decode_solve_progress(det)
                if not completed <= progress.completed_decodes <= progress.total_budget_decodes:
                    raise KernelProtocolError(
                        f"aps-solver 的求解进度越界或回退：已完成 {progress.completed_decodes}"
                        f"（上一帧 {completed}），总预算 {progress.total_budget_decodes}"
                    )
                completed = progress.completed_decodes
                with self._lock:
                    self._progress = (run_ref, progress)
                continue
            final: Union[wire_codec.SolveResponse, wire_codec.AdmissionRejection] = (
                wire_codec.decode_solve_response(det)
                if kind == wire_codec.FRAME_OK
                else wire_codec.decode_admission_rejection(det)
            )
            elapsed_us = wire_codec.decode_command_observation(read_exact(child.stdout, header.obs_len)).elapsed_us
            if elapsed_us < 0:
                raise KernelProtocolError(f"aps-solver 的求解用时为负：{elapsed_us} 微秒")
            return final, elapsed_us
