"""aps-solver 常驻子进程的半双工帧会话（``KernelSession``）与它的二进制、Go 工具链定位。内核定位、子进程拉起、stderr
专属日志、管道精确读写与四类内核异常也是一次性求解宿主（``solve_host.SolveHost``）的共用原语。

一问一答：宿主写一帧请求（``wire_codec`` 的 20 字节帧头 + 体），读回一帧响应（24 字节帧头 + 结果体 + 观测体）。
两把锁分工固定：

- ``_call_lock`` 串行化管道字节收发与命令响应解码（含解码失败时立即废弃当前代子进程，阻断同代复用竞态）；请求编码在锁外。
- ``_state_lock`` 是不跨阻塞调用的微锁，只护会话状态（当前子进程、代数、请求序号、在途标记、已关闭）与
  ``kill()``；持有它时不拉起进程、不读写管道、不无界等待。

超时看门狗与 ``close()`` 只拿 ``_state_lock``，核对在途请求的代数与序号后 ``kill()``：内核关闭管道，唤醒阻塞在
读写上的调用线程，由它回收进程。管道出错、帧头坏、序号或命令不符、超时、关闭打断都直接废弃这一代进程（半帧管道
绝不复用），下一次调用再拉起新进程。会话不做任何“内核失败改用 Python 计算”的退路：失败照实抛给调用方。

跨进程调用只许发生在一切 SQLite 事务之外：会话发帧前先查当前线程的事务深度。"""

from __future__ import annotations

import atexit
import functools
import hashlib
import io
import logging
import os
import platform
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import BinaryIO, Callable, Dict, NamedTuple, Optional, Tuple, TypeVar, cast

from core.infrastructure import wire_codec
from core.infrastructure.runtime_paths import resolve_runtime_paths
from core.infrastructure.transaction import has_active_transaction_on_current_thread

logger = logging.getLogger(__name__)
_T = TypeVar("_T")

# 便携包里内核相对运行根目录的位置；打包与发布校验都按它找内核。
PORTABLE_SOLVER_REL_PATH = "tools/solver/aps-solver.exe"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SOLVER_SOURCE_ROOT = _REPO_ROOT / "solver_go"
_EXE_SUFFIX = ".exe" if sys.platform == "win32" else ""
_CREATION_FLAGS = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
_GO_VERSION_MARK = "go1.27"
_INTERACTIVE_STDERR_LOG_NAME = "kernel-interactive-{pid}.stderr.log"
# 启动新进程前超过这个大小就截断；运行期间不轮转。
_STDERR_LOG_LIMIT_BYTES = 4 * 1024 * 1024
_CALL_TIMEOUT_SECONDS = 30.0
_SHUTDOWN_WAIT_SECONDS = 0.5


class KernelProtocolError(RuntimeError):
    """管道断开、帧头损坏或响应与在途请求对不上；这一代子进程已废弃。"""


class KernelTimeoutError(RuntimeError):
    """请求超过截止时间未收完响应；这一代子进程已被强杀废弃。"""


class KernelClosedError(RuntimeError):
    """会话已关闭：不再拉起子进程，在途请求被关闭打断。"""


class KernelAdmissionError(RuntimeError):
    """内核按协议表准入拒绝了请求；会话与子进程照常可用。"""

    def __init__(self, code: int, subject_idx: int) -> None:
        super().__init__(f"aps-solver 拒绝了请求：拒绝码 {code}，第 {subject_idx} 项")
        self.code = code
        self.subject_idx = subject_idx


class KernelToolchainError(RuntimeError):
    """找不到可用的 Win7 兼容 Go 1.27 工具链，或用它编译 aps-solver 失败。"""


# 外层环境里会改变构建结果的 Go 变量：GOFLAGS（如 ``-n`` 只打印不构建）与交叉编译目标。
_GO_ENV_STRIPPED = ("GOFLAGS", "GOOS", "GOARCH", "GOARM", "GOAMD64", "GO386")


def go_command_env() -> Dict[str, str]:
    """调用 Go 工具链的宿主原生确定性环境：剥离外层的 GOFLAGS 与交叉编译变量，只用本地工具链、关闭 cgo，
    不读 go env 配置文件与 go.work。要交叉编译的调用方在返回的字典上显式叠加目标平台变量。"""
    env = {key: value for key, value in os.environ.items() if key not in _GO_ENV_STRIPPED}
    env.update(GOTOOLCHAIN="local", CGO_ENABLED="0", GOENV="off", GOWORK="off")
    return env


class _GoToolchain(NamedTuple):
    """验证通过的工具链：go 可执行文件路径，与它的身份（真实路径加 ``go version`` 输出）。"""

    path: str
    identity: str


def resolve_go_binary() -> str:
    """Win7 兼容 Go 1.27 工具链的 go 可执行文件：``APS_GO_WIN7_BIN`` 优先，否则用默认安装位置。"""
    return _resolve_go_toolchain().path


def _resolve_go_toolchain() -> _GoToolchain:
    default = os.path.expanduser("~/.local/go-legacy-win7/bin/go" + _EXE_SUFFIX)
    return _verified_go_toolchain(os.environ.get("APS_GO_WIN7_BIN") or default)


@functools.lru_cache(maxsize=None)
def _verified_go_toolchain(path: str) -> _GoToolchain:
    try:
        completed = subprocess.run(
            [path, "version"], env=go_command_env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
    except OSError as exc:
        raise KernelToolchainError(_toolchain_message(path, str(exc))) from exc
    output = completed.stdout.decode("utf-8", "replace").strip()
    if completed.returncode != 0 or _GO_VERSION_MARK not in output:
        raise KernelToolchainError(_toolchain_message(path, output or f"退出码 {completed.returncode}"))
    return _GoToolchain(path, f"{os.path.realpath(path)}\0{output}")


def _toolchain_message(path: str, detail: str) -> str:
    return (
        f"找不到可用的 Win7 兼容 Go 1.27 工具链（{path}）：{detail}。"
        "请把环境变量 APS_GO_WIN7_BIN 设为 go-legacy-win7 工具链里 go 可执行文件的完整路径"
        "（默认位置 ~/.local/go-legacy-win7/bin/go）。"
    )


def _runtime_base_dir() -> Path:
    """运行根目录，与 ``web/bootstrap/paths.py:runtime_base_dir`` 同一口径：冻结态是 exe 所在目录，源码态是仓库根。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return _REPO_ROOT


def solver_binary_path() -> str:
    """aps-solver 可执行文件：冻结态用便携包自带的；源码态 ``APS_SOLVER_BIN`` 优先，否则按源码内容编译到仓外缓存。"""
    if getattr(sys, "frozen", False):
        return str(_runtime_base_dir().joinpath(*PORTABLE_SOLVER_REL_PATH.split("/")))
    explicit = os.environ.get("APS_SOLVER_BIN")
    if explicit:
        return explicit
    return _dev_build()


def _build_digest(toolchain: _GoToolchain) -> str:
    """开发态编译产物的摘要：工具链身份加参与构建的全部源码。"""
    root = _SOLVER_SOURCE_ROOT
    sources = [root / "go.mod"]
    sources.extend(
        sorted(path for path in (root / "cmd" / "aps-solver").glob("*.go") if not path.name.endswith("_test.go"))
    )
    sources.extend(sorted(path for path in (root / "internal").rglob("*.go") if not path.name.endswith("_test.go")))
    digest = hashlib.blake2b(digest_size=8)
    digest.update(toolchain.identity.encode("utf-8") + b"\0")
    for path in sources:
        data = path.read_bytes()
        digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0")
        digest.update(len(data).to_bytes(8, "little"))
        digest.update(data)
    return digest.hexdigest()


def _dev_build() -> str:
    """为当前宿主平台编译：先解析并验证当前选定的工具链（不可用就照实报错，不复用旧缓存）；同一平台、同一工具链的
    同一份源码只编译一次，先编到本进程独有的暂存名，再原子换名成按宿主平台与工具链加源码摘要命名的缓存文件。"""
    toolchain = _resolve_go_toolchain()
    cache_dir = os.path.join(tempfile.gettempdir(), "aps-solver-dev-cache")
    host = f"{sys.platform}-{platform.machine().lower()}"
    target = os.path.join(cache_dir, f"aps-solver-{host}-{_build_digest(toolchain)}{_EXE_SUFFIX}")
    if os.path.isfile(target):
        return target
    os.makedirs(cache_dir, exist_ok=True)
    staging = f"{target}.{os.getpid()}-{threading.get_ident()}.partial{_EXE_SUFFIX}"
    completed = subprocess.run(
        [toolchain.path, "build", "-o", staging, "./cmd/aps-solver"],
        cwd=str(_SOLVER_SOURCE_ROOT),
        env=go_command_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if completed.returncode != 0:
        raise KernelToolchainError("编译 aps-solver 失败：" + completed.stdout.decode("utf-8", "replace").strip())
    try:
        os.replace(staging, target)
    except PermissionError:
        # Windows 锁住正在运行的 exe：另一个进程已换名并拉起了同一摘要的成品，复用它。
        if not os.path.isfile(target):
            raise
        os.remove(staging)
    return target


def stderr_log_path(name_template: str) -> str:
    """本进程一类内核子进程的 stderr 专属日志，放在应用日志目录（便携包是 ``user-data/logs``，源码运行是 ``APS_LOG_DIR``
    或仓库 ``logs``）。``name_template`` 是带 ``{pid}`` 的文件名：常驻交互会话与一次性求解各用一个模板，文件名带本进程
    PID，各进程、各类子进程各写各的文件，启动前的超限截断只动自己那份。"""
    log_dir = resolve_runtime_paths(str(_runtime_base_dir())).log_dir
    return os.path.join(log_dir, name_template.format(pid=os.getpid()))


def remove_empty_stderr_log(path: str) -> None:
    """内核没写过 stderr 的空日志不留在日志目录；写过的照留。只在拉起过内核、这份日志已无人持有时调用。"""
    try:
        if os.path.getsize(path) == 0:
            os.remove(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        logger.warning("清理空的内核 stderr 日志失败（%s）：%s", path, exc)


class KernelFrame(NamedTuple):
    """一帧响应的原始字节：帧类型、结果体、观测体。"""

    frame_kind: int
    det: bytes
    obs: bytes


class KernelPipes(NamedTuple):
    """一个已拉起的 aps-solver 子进程与它的三个句柄：无缓冲的 stdin/stdout 管道和追加写的 stderr 日志。"""

    popen: subprocess.Popen[bytes]
    stdin: io.FileIO
    stdout: io.FileIO
    stderr_log: BinaryIO

    def close_handles(self) -> None:
        self.stdin.close()
        self.stdout.close()
        self.stderr_log.close()


def launch_kernel(exe_path: str, stderr_path: str, *, creationflags: int) -> KernelPipes:
    """拉起一个 aps-solver 子进程：stderr 追加写进专属日志（启动前超过上限就截断，运行期间不轮转）。"""
    os.makedirs(os.path.dirname(stderr_path), exist_ok=True)
    stderr_log = open(stderr_path, "ab")
    if stderr_log.tell() > _STDERR_LOG_LIMIT_BYTES:
        stderr_log.truncate(0)
        stderr_log.seek(0)
    try:
        popen = subprocess.Popen(
            [exe_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_log,
            bufsize=0,
            close_fds=True,
            creationflags=creationflags,
        )
    except BaseException:
        stderr_log.close()
        raise
    return KernelPipes(popen, cast(io.FileIO, popen.stdin), cast(io.FileIO, popen.stdout), stderr_log)


class _KernelProcess(NamedTuple):
    pipes: KernelPipes
    generation: int


def write_all(stream: io.FileIO, data: bytes) -> None:
    view = memoryview(data)
    sent = 0
    while sent < len(view):
        sent += stream.write(view[sent:])


def read_exact(stream: io.FileIO, size: int) -> bytes:
    buffer = bytearray(size)
    view = memoryview(buffer)
    received = 0
    while received < size:
        count = stream.readinto(view[received:])
        if not count:
            raise KernelProtocolError("aps-solver 的输出在一帧中途结束")
        received += count
    return bytes(buffer)


def _exchange(child: KernelPipes, command_id: int, seq: int, body: bytes) -> KernelFrame:
    write_all(child.stdin, wire_codec.encode_request_header(command_id, seq, len(body)))
    write_all(child.stdin, body)
    header = wire_codec.decode_response_header(read_exact(child.stdout, wire_codec.RESPONSE_HEADER_SIZE))
    if (
        header.request_seq != seq
        or header.command_id != command_id
        or header.frame_kind not in (wire_codec.FRAME_OK, wire_codec.FRAME_ADMISSION_REJECTED)
    ):
        raise KernelProtocolError(
            f"aps-solver 的响应与在途请求对不上：序号 {header.request_seq}/{seq}，"
            f"命令 {header.command_id}/{command_id}，帧类型 {header.frame_kind}"
        )
    if header.det_len + header.obs_len > wire_codec.MAX_WIRE_BODY_BYTES:
        raise KernelProtocolError(
            f"aps-solver 的响应体总长度超限：{header.det_len + header.obs_len} > {wire_codec.MAX_WIRE_BODY_BYTES}"
        )
    det = read_exact(child.stdout, header.det_len)
    obs = read_exact(child.stdout, header.obs_len)
    return KernelFrame(header.frame_kind, det, obs)


def _reason(exc: BaseException) -> str:
    return f"{type(exc).__name__}：{exc}"


class KernelSession:
    """一个 aps-solver 子进程会话；首个请求惰性拉起进程，进程废弃后下一个请求再拉起新的一代。"""

    def __init__(self, exe_path: str, *, stderr_path: str, timeout_seconds: float = _CALL_TIMEOUT_SECONDS) -> None:
        self._exe_path = exe_path
        self._stderr_path = stderr_path
        self._timeout_seconds = timeout_seconds
        self._call_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._proc: Optional[_KernelProcess] = None
        self._generation = 0
        self._req_seq = 0
        self._inflight: Optional[_KernelProcess] = None
        self._closed = False

    def project(self, request: wire_codec.ProjectRequest) -> wire_codec.ProjectResponse:
        """``project`` 命令：锁外编码请求、锁内帧往返与解码；准入拒绝抛 ``KernelAdmissionError``。"""
        return self._command(
            wire_codec.CMD_PROJECT,
            "project",
            wire_codec.encode_project_request(request),
            wire_codec.decode_project_response,
        )

    def evaluate(self, request: wire_codec.EvalRequest) -> wire_codec.EvalResponse:
        """``evaluate`` 命令：试调改行顺延、净调重放与草稿/候选核对，与 ``project`` 同一种帧往返。"""
        return self._command(
            wire_codec.CMD_EVALUATE,
            "evaluate",
            wire_codec.encode_eval_request(request),
            wire_codec.decode_eval_response,
        )

    def preflight(self, request: wire_codec.PreflightRequest) -> wire_codec.PreflightResponse:
        """``preflight`` 命令：排产检查、保留种子复核与跳过工序扩窗诊断，与 ``project`` 同一种帧往返。"""
        return self._command(
            wire_codec.CMD_PREFLIGHT,
            "preflight",
            wire_codec.encode_preflight_request(request),
            wire_codec.decode_preflight_response,
        )

    def _command(self, command_id: int, name: str, body: bytes, decoder: Callable[[bytes], _T]) -> _T:
        """一条命令的帧往返与锁内解码：合法准入拒绝复用进程，解码格式错在释锁前废弃当前代进程。"""
        if has_active_transaction_on_current_thread():
            raise RuntimeError("aps-solver 调用不能发生在 SQLite 事务内：请先退出读快照或写事务，再在事务外调用内核。")
        if len(body) > wire_codec.MAX_WIRE_BODY_BYTES:
            raise KernelProtocolError(f"aps-solver 请求体长度超限：{len(body)} > {wire_codec.MAX_WIRE_BODY_BYTES}")
        with self._call_lock:
            child, seq = self._begin_call()
            expired = threading.Event()
            watchdog = threading.Timer(self._timeout_seconds, self._expire, (child, seq, expired))
            watchdog.daemon = True
            watchdog.start()
            try:
                frame = _exchange(child.pipes, command_id, seq, body)
            except BaseException as exc:
                interruption = self._end_call(watchdog, expired)
                self._discard(child, _reason(exc if interruption is None else interruption))
                if interruption is not None:
                    raise interruption from exc
                if isinstance(exc, (OSError, wire_codec.WireFormatError)):
                    raise KernelProtocolError(f"aps-solver 管道或帧头出错：{exc}") from exc
                raise
            interruption = self._end_call(watchdog, expired)
            if interruption is not None:
                self._discard(child, _reason(interruption))
                raise interruption
            try:
                elapsed_us = wire_codec.decode_command_observation(frame.obs).elapsed_us
                logger.debug("aps-solver %s 用时 %d 微秒", name, elapsed_us)
                if frame.frame_kind == wire_codec.FRAME_ADMISSION_REJECTED:
                    rejection = wire_codec.decode_admission_rejection(frame.det)
                    raise KernelAdmissionError(rejection.code, rejection.subject_idx)
                return decoder(frame.det)
            except wire_codec.WireFormatError as exc:
                self._discard(child, _reason(exc))
                raise KernelProtocolError(f"aps-solver 响应体解码失败：{exc}") from exc

    def close(self) -> None:
        """关闭会话：在途请求被强杀打断；空闲进程收到 ``CMD_SHUTDOWN`` 后限时退出，逾时强杀。拉起过内核而日志仍为空时删掉
        日志文件（每个进程一份，空文件不留在日志目录）；内核写过 stderr 的日志保留。幂等。"""
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            if self._inflight is not None:
                self._inflight.pipes.popen.kill()
        with self._call_lock:
            with self._state_lock:
                child, self._proc = self._proc, None
            if child is not None:
                self._shutdown(child)
            if self._generation:
                remove_empty_stderr_log(self._stderr_path)

    def _begin_call(self) -> Tuple[_KernelProcess, int]:
        with self._state_lock:
            if self._closed:
                raise KernelClosedError("aps-solver 会话已关闭")
            child = self._proc
        if child is not None and child.pipes.popen.poll() is not None:
            self._discard(child, "进程已自行退出")
            child = None
        if child is None:
            child = self._spawn()
        with self._state_lock:
            if self._closed:
                raise KernelClosedError("aps-solver 会话已关闭")
            self._req_seq += 1
            self._inflight = child
            return child, self._req_seq

    def _end_call(self, watchdog: threading.Timer, expired: threading.Event) -> Optional[RuntimeError]:
        """结束在途标记；此后看门狗与 ``close()`` 都不会再杀这一代。返回打断这次请求的原因（若有）。"""
        watchdog.cancel()
        with self._state_lock:
            self._inflight = None
            closed = self._closed
        if closed:
            return KernelClosedError("aps-solver 会话在请求途中被关闭")
        if expired.is_set():
            return KernelTimeoutError(f"aps-solver 超过 {self._timeout_seconds} 秒未返回完整响应")
        return None

    def _expire(self, child: _KernelProcess, seq: int, expired: threading.Event) -> None:
        with self._state_lock:
            if self._inflight is child and self._req_seq == seq:
                expired.set()
                child.pipes.popen.kill()

    def _spawn(self) -> _KernelProcess:
        pipes = launch_kernel(self._exe_path, self._stderr_path, creationflags=_CREATION_FLAGS)
        with self._state_lock:
            self._generation += 1
            child = _KernelProcess(pipes, self._generation)
            closed = self._closed
            if not closed:
                self._proc, self._req_seq = child, 0
        if closed:
            self._terminate(child, "会话在启动途中被关闭")
            raise KernelClosedError("aps-solver 会话已关闭")
        logger.info("aps-solver 第 %d 代进程已启动，pid=%d", child.generation, pipes.popen.pid)
        return child

    def _discard(self, child: _KernelProcess, reason: str) -> None:
        with self._state_lock:
            self._proc = None
        self._terminate(child, reason)

    @staticmethod
    def _terminate(child: _KernelProcess, reason: str) -> None:
        child.pipes.popen.kill()
        returncode = child.pipes.popen.wait()
        child.pipes.close_handles()
        logger.warning("aps-solver 第 %d 代进程已废弃（%s），退出码 %s", child.generation, reason, returncode)

    @staticmethod
    def _shutdown(child: _KernelProcess) -> None:
        pipes = child.pipes
        try:
            write_all(pipes.stdin, wire_codec.encode_request_header(wire_codec.CMD_SHUTDOWN, 0, 0))
        except OSError as exc:
            logger.warning("aps-solver 第 %d 代进程在关闭前已断开管道：%s", child.generation, exc)
        pipes.stdin.close()
        try:
            returncode = pipes.popen.wait(_SHUTDOWN_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            pipes.popen.kill()
            returncode = pipes.popen.wait()
        pipes.close_handles()
        logger.info("aps-solver 第 %d 代进程已关闭，退出码 %s", child.generation, returncode)


_DEFAULT_LOCK = threading.Lock()
_DEFAULT_SESSION: Optional[KernelSession] = None


def default_kernel_session() -> KernelSession:
    """进程级默认交互会话：首次使用时定位（源码态按需编译）内核并创建，进程退出时关闭。"""
    global _DEFAULT_SESSION
    with _DEFAULT_LOCK:
        if _DEFAULT_SESSION is None:
            _DEFAULT_SESSION = KernelSession(
                solver_binary_path(), stderr_path=stderr_log_path(_INTERACTIVE_STDERR_LOG_NAME)
            )
            atexit.register(close_default_kernel_session)
        return _DEFAULT_SESSION


def close_default_kernel_session() -> None:
    """关闭进程级默认会话并放下它；之后再用会新建一个。宿主停机清理链与进程退出都走这里。"""
    global _DEFAULT_SESSION
    with _DEFAULT_LOCK:
        session, _DEFAULT_SESSION = _DEFAULT_SESSION, None
    if session is not None:
        atexit.unregister(close_default_kernel_session)
        session.close()
