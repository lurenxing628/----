"""真浏览器 CDP 双阶段冒烟自证探针：仓外 /tmp SQLite + 真 Flask + 真 Go aps-solver + 本机 Chrome/Chromium。

用法：
    python -m tools.verify_ui_cdp_smoke [--views dashboard,batches,...] [--chrome /path/to/chrome] [--total-timeout 180] [--keep-work-dir]

流程：
    1. 阶段 1（空库）：逐页校验 16 个工作台视图（派生自 VIEW_TITLES）+ /workbench/trial 共 17 个入口，
       仅精确放行 3 处合法无计划终态（reports/review 的 409 plan_unavailable 与 fieldgantt 缺当前正式计划）。
    2. 同会话注入 (2, 12) 样板 → preflight → solve → recommended → adopt_candidate 发布正式计划，
       再创建 1 份试调草稿 + 1 笔真实外协发出登记。
    3. 阶段 2（有计划成功态）：再扫全部 17 个入口，全部严格 0 HTTP >=400、0 错误框、0 aria-busy，
       并硬断言核心业务视图真实 DOM 非空命中。批次入口通过后，另测空修改的 422 仅在当前窗口展示一次。

退出码：
    0  双阶段全部入口通过
    1  启动、样板准备或任一入口校验失败
    2  未找到可用 Chrome/Chromium 或参数/临时目录不合法
"""

import argparse
import base64
import hashlib
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Protocol, Sequence, Tuple
from urllib.error import URLError
from urllib.parse import urlparse

from web.local_http import urlopen_local
from web.routes.workbench.navigation_metadata import VIEW_TITLES

REPO_ROOT = Path(__file__).resolve().parents[1]
STAGE_EMPTY = "empty"
STAGE_POPULATED = "populated"
TRIAL_STANDALONE_PATH = "/workbench/trial"
DEFAULT_SETTLE_SECONDS = 0.11
POLL_INTERVAL_SECONDS = 0.025
PAGE_TIMEOUT_SECONDS = 15.0
DEFAULT_TOTAL_TIMEOUT_SECONDS = 180.0
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_PLAN_TAB_VIEWS = frozenset({"analysis", "gantt", "delay"})
_ANALYTICS_EMPTY_VIEWS = frozenset({"reports", "review"})
_FIELDGANTT_MISSING_PLAN_TEXT = "没有可读取的当前正式计划"


class _SmokeInterrupted(BaseException):
    """工作进程收到终止信号时的受控中断异常，触发各级 finally 有序收尾。"""


class _CdpSession(Protocol):
    events: List[Dict[str, Any]]

    def call(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 15.0) -> Dict[str, Any]: ...

    def drain_events(self, wait_seconds: float) -> None: ...

    def eval_js(self, expression: str, timeout: float = 10.0) -> Any: ...


@dataclass(frozen=True)
class SmokeTarget:
    name: str
    view: str
    path: str
    expected_title: str


def build_default_targets() -> Tuple[SmokeTarget, ...]:
    """从 navigation_metadata.VIEW_TITLES 单源派生全部 16 个工作台视图并追加独立试调路由。"""
    standard = tuple(
        SmokeTarget(name=view, view=view, path=f"/workbench?view={view}", expected_title=title)
        for view, title in VIEW_TITLES.items()
    )
    standalone_trial = SmokeTarget(
        name=TRIAL_STANDALONE_PATH,
        view="trial",
        path=TRIAL_STANDALONE_PATH,
        expected_title=VIEW_TITLES["trial"],
    )
    return standard + (standalone_trial,)


DEFAULT_TARGETS: Tuple[SmokeTarget, ...] = build_default_targets()
DEFAULT_VIEWS: Tuple[str, ...] = tuple(target.name for target in DEFAULT_TARGETS)
_TARGET_BY_NAME: Dict[str, SmokeTarget] = {target.name: target for target in DEFAULT_TARGETS}


def resolve_targets(raw_views: Optional[str]) -> Tuple[SmokeTarget, ...]:
    """解析 --views 参数；未传时返回全部 17 个默认入口，传入非法名或空串抛 ValueError。"""
    if raw_views is None:
        return DEFAULT_TARGETS
    names = [item.strip() for item in raw_views.split(",") if item.strip()]
    if not names:
        raise ValueError("--views 不能为空。")
    unknown = [name for name in names if name not in _TARGET_BY_NAME]
    if unknown:
        raise ValueError(f"--views 包含未知入口：{', '.join(unknown)}（可选：{', '.join(DEFAULT_VIEWS)}）")
    return tuple(_TARGET_BY_NAME[name] for name in dict.fromkeys(names))


@dataclass(frozen=True)
class HttpErrorRecord:
    request_id: str
    method: str
    url: str
    status: int
    error_code: str = ""


def pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_get_json(url: str, timeout: float = 5.0) -> Any:
    with urlopen_local(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def find_chrome_binary(explicit: Optional[str] = None) -> Optional[str]:
    """按参数 > APS_CHROME_PATH > 系统常见 Chrome/Chromium 路径探测浏览器可执行文件。"""
    candidate = explicit or os.environ.get("APS_CHROME_PATH")
    if candidate:
        resolved = shutil.which(candidate) if os.path.sep not in candidate else candidate
        if resolved and os.path.isfile(resolved):
            return resolved
        return None
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome", "msedge"):
        found = shutil.which(name)
        if found:
            return found
    for fixed in (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ):
        if os.path.isfile(fixed):
            return fixed
    return None


class CdpProtocolError(RuntimeError):
    """CDP WebSocket 传输或协议调用失败。"""


class CdpClient:
    """纯标准库最小 RFC 6455 WebSocket + Chrome DevTools Protocol 客户端（Python 3.8 兼容）。"""

    def __init__(self, ws_url: str, timeout: float = 15.0) -> None:
        parsed = urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        resource = parsed.path or "/"
        if parsed.query:
            resource += "?" + parsed.query
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buf = bytearray()
        self._next_id = 0
        self.events: List[Dict[str, Any]] = []
        self._handshake(host, port, resource)

    def _handshake(self, host: str, port: int, resource: str) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
        request = (
            f"GET {resource} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(request.encode("ascii"))
        header_end = -1
        while header_end < 0:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise CdpProtocolError("CDP WebSocket 握手被远端关闭")
            self._buf.extend(chunk)
            header_end = self._buf.find(b"\r\n\r\n")
        raw_header = bytes(self._buf[:header_end]).decode("iso-8859-1")
        del self._buf[: header_end + 4]
        lines = raw_header.split("\r\n")
        if not lines or " 101 " not in lines[0]:
            raise CdpProtocolError("CDP WebSocket 握手失败：" + (lines[0] if lines else ""))
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        if headers.get("sec-websocket-accept") != expected_accept:
            raise CdpProtocolError("CDP WebSocket Sec-WebSocket-Accept 校验不匹配")

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise CdpProtocolError("CDP WebSocket 连接意外断开")
            self._buf.extend(chunk)
        data = bytes(self._buf[:n])
        del self._buf[:n]
        return data

    def _send_frame(self, payload: bytes, opcode: int = 0x1) -> None:
        mask_key = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | opcode])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_message(self, timeout: float) -> Optional[Dict[str, Any]]:
        self._sock.settimeout(timeout)
        fragments: List[bytes] = []
        while True:
            try:
                head = self._read_exact(2)
            except (socket.timeout, BlockingIOError):
                return None
            fin = (head[0] & 0x80) != 0
            opcode = head[0] & 0x0F
            masked = (head[1] & 0x80) != 0
            length = head[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else None
            data = self._read_exact(length)
            if mask is not None:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            if opcode == 0x9:
                self._send_frame(data, opcode=0xA)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x8:
                raise CdpProtocolError("CDP WebSocket 收到关闭帧")
            fragments.append(data)
            if fin:
                return json.loads(b"".join(fragments).decode("utf-8"))

    def call(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 15.0) -> Dict[str, Any]:
        self._next_id += 1
        call_id = self._next_id
        body: Dict[str, Any] = {"id": call_id, "method": method}
        if params is not None:
            body["params"] = params
        self._send_frame(json.dumps(body).encode("utf-8"))
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CdpProtocolError(f"CDP 调用超时：{method}")
            msg = self._recv_message(remaining)
            if msg is None:
                raise CdpProtocolError(f"CDP 调用超时：{method}")
            if msg.get("id") == call_id:
                if "error" in msg:
                    raise CdpProtocolError(f"CDP {method} 返回错误：{msg['error']}")
                return msg.get("result") or {}
            if "method" in msg:
                self.events.append(msg)

    def drain_events(self, wait_seconds: float) -> None:
        if wait_seconds <= 0:
            while True:
                msg = self._recv_message(0.0)
                if msg is None:
                    return
                if "method" in msg:
                    self.events.append(msg)
        deadline = time.monotonic() + wait_seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            msg = self._recv_message(min(remaining, POLL_INTERVAL_SECONDS))
            if msg is not None and "method" in msg:
                self.events.append(msg)

    def eval_js(self, expression: str, timeout: float = 10.0) -> Any:
        result = self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            timeout=timeout,
        )
        if "exceptionDetails" in result:
            raise CdpProtocolError(f"页面脚本求值异常：{result['exceptionDetails']}")
        return (result.get("result") or {}).get("value")

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


def _remaining_budget(deadline: Optional[float], phase: str) -> Optional[float]:
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"全链总超时：{phase}阶段预算已耗尽")
    return remaining


def _bounded_timeout(cap: float, deadline: Optional[float], phase: str) -> float:
    remaining = _remaining_budget(deadline, phase)
    return cap if remaining is None else min(cap, remaining)


@contextmanager
def _install_signal_handlers(on_signal: Callable[[int], None]) -> Iterator[None]:
    """仅在主线程按需接管终止信号，退出时无条件恢复原处理器（模块导入零副作用）。"""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    signals: List[int] = []
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if isinstance(sig, int) and (name != "SIGBREAK" or os.name == "nt"):
            signals.append(sig)
    previous: Dict[int, Any] = {}

    def _handler(signum: int, _frame: Any) -> None:
        on_signal(signum)

    try:
        for sig in signals:
            previous[sig] = signal.getsignal(sig)
            signal.signal(sig, _handler)
        yield
    finally:
        for sig, old in previous.items():
            signal.signal(sig, old)


def _pgid_has_members(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _signal_posix_group(proc: subprocess.Popen, sig: int) -> None:
    """向独立进程组发信号；macOS XNU 对仅剩僵尸/退出中成员的进程组会返回 EPERM，顺手 poll 回收组长即可。"""
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        proc.poll()


def _terminate_posix_process_group(proc: subprocess.Popen, *, grace_seconds: float) -> None:
    """回收独立 POSIX 进程组内全体存活成员：组长退出后仍检查组员，TERM 限时后 KILL 并 wait。"""
    pgid = proc.pid
    proc.poll()
    if proc.returncode is not None and not _pgid_has_members(pgid):
        return
    _signal_posix_group(proc, signal.SIGTERM)
    grace_deadline = time.monotonic() + max(0.0, grace_seconds)
    while time.monotonic() < grace_deadline:
        proc.poll()
        if proc.returncode is not None and not _pgid_has_members(pgid):
            return
        time.sleep(0.05)
    proc.poll()
    if proc.returncode is None or _pgid_has_members(pgid):
        _signal_posix_group(proc, signal.SIGKILL)
        kill_deadline = time.monotonic() + 3.0
        while time.monotonic() < kill_deadline:
            proc.poll()
            if proc.returncode is not None and not _pgid_has_members(pgid):
                return
            time.sleep(0.05)
    if proc.returncode is None:
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


def _terminate_windows_process_tree(proc: subprocess.Popen, *, grace_seconds: float, forced: bool) -> None:
    """Windows 独立进程组与进程树回收：限时 CTRL_BREAK 后 taskkill /T /F 兜底。"""
    if proc.poll() is None:
        ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", None)
        if isinstance(ctrl_break, int):
            try:
                proc.send_signal(ctrl_break)
            except (OSError, ValueError):
                pass
        try:
            proc.wait(timeout=max(0.0, grace_seconds))
        except subprocess.TimeoutExpired:
            pass
    if forced or proc.poll() is None:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    if proc.poll() is None:
        proc.kill()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            pass


def _terminate_worker_tree(proc: subprocess.Popen, *, grace_seconds: float, forced: bool = False) -> None:
    if os.name == "nt":
        _terminate_windows_process_tree(proc, grace_seconds=grace_seconds, forced=forced)
    else:
        _terminate_posix_process_group(proc, grace_seconds=grace_seconds)


def _ensure_solver_bin(work_dir: Path, *, deadline: Optional[float] = None) -> Optional[str]:
    """未显式指定 APS_SOLVER_BIN 且宿主缺少 go-legacy-win7 时，用本机 go 编译纯标准库 aps-solver 到仓外临时目录。"""
    if os.environ.get("APS_SOLVER_BIN"):
        return None
    win7_go = os.environ.get("APS_GO_WIN7_BIN") or str(Path.home() / ".local" / "go-legacy-win7" / "bin" / "go")
    if os.path.isfile(win7_go):
        return None
    go_bin = shutil.which("go")
    if not go_bin:
        return None
    remaining = _remaining_budget(deadline, "编译临时 aps-solver")
    suffix = ".exe" if sys.platform == "win32" else ""
    target = work_dir / "bin" / ("aps-solver" + suffix)
    target.parent.mkdir(parents=True, exist_ok=True)
    build_env = dict(os.environ, CGO_ENABLED="0")
    proc = subprocess.Popen(
        [go_bin, "build", "-o", str(target), "./cmd/aps-solver"],
        cwd=str(REPO_ROOT / "solver_go"),
        env=build_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        out, _ = proc.communicate(timeout=remaining)
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        proc.communicate()
        raise TimeoutError("编译临时 aps-solver 超时") from exc
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
    if proc.returncode != 0:
        raise RuntimeError("编译临时 aps-solver 失败：" + out.decode("utf-8", "replace").strip())
    return str(target)


@contextmanager
def _running_flask_and_solver(work_dir: Path, *, deadline: Optional[float] = None) -> Iterator[str]:
    """在仓外 work_dir 启动真 Flask 与真 Go aps-solver，退出时按运行时生命周期有序停机并恢复环境。"""
    db_path = work_dir / "db" / "aps.db"
    log_dir = work_dir / "logs"
    backup_dir = work_dir / "backups"
    excel_dir = work_dir / "templates_excel"
    launcher_dir = work_dir / "launcher"
    for directory in (db_path.parent, log_dir, backup_dir, excel_dir, launcher_dir):
        directory.mkdir(parents=True, exist_ok=True)

    env_keys = (
        "APS_ENV",
        "APS_SOLVER_BIN",
        "APS_SHARED_DATA_ROOT",
        "APS_DB_PATH",
        "APS_LOG_DIR",
        "APS_BACKUP_DIR",
        "APS_EXCEL_TEMPLATE_DIR",
    )
    saved_env = {key: os.environ.get(key) for key in env_keys}
    from werkzeug.serving import ThreadedWSGIServer

    from core.infrastructure.kernel_session import close_default_kernel_session
    from web.bootstrap.factory import create_app_core
    from web.bootstrap.launcher_paths import current_runtime_owner
    from web.bootstrap.launcher_runtime_lock import acquire_runtime_lock, release_runtime_lock
    from web.bootstrap.workbench_run_lifecycle import stop_run_runtime
    from web.bootstrap.workbench_run_runtime import install_workbench_run_runtime
    from web.bootstrap.workbench_system_restore import install_workbench_system_restore_host

    lock: Optional[Dict[str, Any]] = None
    registered: Any = None
    server: Optional[ThreadedWSGIServer] = None
    thread: Optional[threading.Thread] = None
    thread_started = False
    body_succeeded = False
    try:
        os.environ["APS_ENV"] = "production"
        built_solver = _ensure_solver_bin(work_dir, deadline=deadline)
        if built_solver:
            os.environ["APS_SOLVER_BIN"] = built_solver
        os.environ["APS_SHARED_DATA_ROOT"] = str(work_dir)
        os.environ["APS_DB_PATH"] = str(db_path)
        os.environ["APS_LOG_DIR"] = str(log_dir)
        os.environ["APS_BACKUP_DIR"] = str(backup_dir)
        os.environ["APS_EXCEL_TEMPLATE_DIR"] = str(excel_dir)

        _remaining_budget(deadline, "创建应用")
        app = create_app_core()
        lock = acquire_runtime_lock(
            str(launcher_dir),
            owner=current_runtime_owner(),
            exe_path=sys.executable,
            db_path=app.config["DATABASE_PATH"],
        )
        runtime = install_workbench_run_runtime(app, runtime_lock=lock)
        registered = runtime
        if runtime.status.get("ready") is not True:
            raise RuntimeError(f"Go 求解器排产运行时未就绪：{runtime.status}")
        install_workbench_system_restore_host(app, runtime=runtime)
        server = ThreadedWSGIServer("127.0.0.1", 0, app)
        port = int(server.server_address[1])
        thread = threading.Thread(target=server.serve_forever, name="ui-cdp-smoke-wsgi", daemon=True)
        thread.start()
        thread_started = True
        yield f"http://127.0.0.1:{port}"
        body_succeeded = True
    finally:
        wsgi_stopped = True
        if server is not None:
            if thread_started:
                server.shutdown()
            server.server_close()
        if thread is not None and thread_started:
            thread.join(timeout=5.0)
            wsgi_stopped = not thread.is_alive()

        runtime_stopped = True
        shutdown_error: Optional[Exception] = None
        try:
            if registered is not None:
                stop_run_runtime(registered)
        except Exception as exc:
            runtime_stopped = False
            shutdown_error = exc
        finally:
            close_default_kernel_session()
            if lock is not None and wsgi_stopped and runtime_stopped:
                release_runtime_lock(str(launcher_dir), expected_payload=lock)
            for key, old in saved_env.items():
                if old is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old
        if body_succeeded:
            if shutdown_error is not None:
                raise shutdown_error
            if not wsgi_stopped:
                raise RuntimeError("WSGI 服务线程在 5 秒内未退出，未释放运行锁。")


@contextmanager
def _running_headless_chrome(
    chrome_path: str, work_dir: Path, *, deadline: Optional[float] = None
) -> Iterator[CdpClient]:
    """启动无头 Chrome/Chromium 并连接到首个页面目标的 CDP WebSocket。"""
    _remaining_budget(deadline, "启动 Chrome")
    debug_port = pick_free_port()
    profile_dir = work_dir / "chrome-profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        chrome_path,
        "--headless=new",
        "--disable-gpu",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-extensions",
        f"--remote-debugging-port={debug_port}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={profile_dir}",
        "about:blank",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    client: Optional[CdpClient] = None
    try:
        ws_url = wait_for_cdp_target(debug_port, proc, timeout=_bounded_timeout(15.0, deadline, "等待 Chrome CDP"))
        client = CdpClient(ws_url, timeout=_bounded_timeout(15.0, deadline, "连接 Chrome CDP"))
        for method in ("Page.enable", "Runtime.enable", "Network.enable"):
            client.call(method, timeout=_bounded_timeout(10.0, deadline, f"初始化 {method}"))
        yield client
    finally:
        if client is not None:
            client.close()
        if proc.poll() is None:
            proc.terminate()
            wait_cap = 5.0 if deadline is None else min(5.0, max(0.5, deadline - time.monotonic()))
            try:
                proc.wait(timeout=wait_cap)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
        if proc.stderr is not None:
            proc.stderr.close()


def wait_for_cdp_target(debug_port: int, proc: subprocess.Popen, timeout: float = 15.0) -> str:
    deadline = time.monotonic() + timeout
    list_url = f"http://127.0.0.1:{debug_port}/json/list"
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            stderr_text = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
            raise RuntimeError(f"Chrome 启动后立即退出（code={proc.returncode}）：{stderr_text.strip()}")
        try:
            targets = _http_get_json(list_url, timeout=1.0)
            if isinstance(targets, list):
                for item in targets:
                    if isinstance(item, dict) and item.get("type") == "page" and item.get("webSocketDebuggerUrl"):
                        return str(item["webSocketDebuggerUrl"])
        except (URLError, OSError, ValueError):
            time.sleep(0.1)
    raise RuntimeError(f"等待 Chrome CDP 端口 {debug_port} 就绪超时")


def _is_external_url(url: str) -> bool:
    if not url or url.startswith(("data:", "blob:", "about:", "chrome:", "chrome-extension:")):
        return False
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https", "ws", "wss"):
        return False
    return (parsed.hostname or "").lower() not in _LOCAL_HOSTS


def _is_trackable_http_url(url: str) -> bool:
    """只跟踪同源 http/https 请求；data:/blob: 与非 HTTP 协议不入在途等待集。"""
    if not url or url.startswith(("data:", "blob:", "about:", "chrome:", "chrome-extension:")):
        return False
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and (parsed.hostname or "").lower() in _LOCAL_HOSTS


def _format_console_args(args: Sequence[Mapping[str, Any]]) -> str:
    parts = []
    for arg in args:
        if "value" in arg:
            parts.append(str(arg["value"]))
        elif "description" in arg:
            parts.append(str(arg["description"]))
        else:
            parts.append(str(arg.get("type", "")))
    return " ".join(parts)


class PageEventTracker:
    """单页导航期间的 CDP 网络、异常与帧生命周期状态机。"""

    def __init__(self, *, frame_id: str = "", loader_id: str = "", started_at: float = 0.0) -> None:
        self.frame_id = frame_id
        self.loader_id = loader_id
        self.navigated = not frame_id
        self.last_activity_at = started_at
        self.in_flight: Dict[str, str] = {}
        self.requests: Dict[str, Dict[str, Any]] = {}
        self.http_errors: List[HttpErrorRecord] = []
        self.failed_requests: List[str] = []
        self.console_errors: List[str] = []
        self.page_errors: List[str] = []
        self.external_urls: List[str] = []

    def consume(self, event: Mapping[str, Any], *, now: float) -> None:
        method = str(event.get("method") or "")
        params = event.get("params") or {}
        if method == "Page.frameNavigated":
            frame = params.get("frame") or {}
            frame_id = str(frame.get("id") or "")
            loader_id = str(frame.get("loaderId") or "")
            if self.frame_id and frame_id == self.frame_id:
                if not self.loader_id or not loader_id or loader_id == self.loader_id:
                    self.navigated = True
                    self.last_activity_at = now
        elif method == "Runtime.consoleAPICalled" and params.get("type") == "error":
            self.console_errors.append(_format_console_args(params.get("args") or []))
        elif method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            exc_obj = details.get("exception") or {}
            self.page_errors.append(str(exc_obj.get("description") or details.get("text") or "uncaught exception"))
        elif method == "Network.webSocketCreated":
            ws_url = str(params.get("url") or "")
            if _is_external_url(ws_url):
                self.external_urls.append(ws_url)
        elif method == "Network.requestWillBeSent":
            req = params.get("request") or {}
            req_url = str(req.get("url") or "")
            req_method = str(req.get("method") or "GET").upper()
            req_id = str(params.get("requestId") or "")
            if _is_external_url(req_url):
                self.external_urls.append(req_url)
            if req_id and _is_trackable_http_url(req_url):
                self.requests[req_id] = {
                    "method": req_method,
                    "url": req_url,
                    "status": None,
                }
                self.in_flight[req_id] = req_url
                self.last_activity_at = now
        elif method == "Network.responseReceived":
            req_id = str(params.get("requestId") or "")
            resp = params.get("response") or {}
            resp_url = str(resp.get("url") or "")
            status = int(resp.get("status") or 0)
            if _is_external_url(resp_url):
                self.external_urls.append(resp_url)
            record = self.requests.get(req_id)
            if record is not None:
                record["status"] = status
                if resp_url:
                    record["url"] = resp_url
                self.last_activity_at = now
            if status >= 400 and _is_trackable_http_url(resp_url):
                http_method = record["method"] if record is not None else "GET"
                self.http_errors.append(
                    HttpErrorRecord(request_id=req_id, method=http_method, url=resp_url, status=status)
                )
        elif method == "Network.loadingFinished":
            req_id = str(params.get("requestId") or "")
            if req_id in self.in_flight:
                del self.in_flight[req_id]
                self.last_activity_at = now
        elif method == "Network.loadingFailed":
            req_id = str(params.get("requestId") or "")
            if req_id in self.in_flight:
                del self.in_flight[req_id]
                self.last_activity_at = now
            canceled = bool(params.get("canceled"))
            error_text = str(params.get("errorText") or "")
            if not canceled and error_text != "net::ERR_ABORTED":
                record = self.requests.get(req_id)
                req_url = record["url"] if record is not None else ""
                self.failed_requests.append(f"{error_text} {req_url}".strip())

    def attach_error_code(self, request_id: str, error_code: str) -> None:
        if not error_code:
            return
        self.http_errors = [
            HttpErrorRecord(
                request_id=item.request_id,
                method=item.method,
                url=item.url,
                status=item.status,
                error_code=error_code,
            )
            if item.request_id == request_id
            else item
            for item in self.http_errors
        ]

    def request_ids_for_path(
        self, path: str, *, method: Optional[str] = None, status: Optional[int] = None
    ) -> List[str]:
        matched: List[str] = []
        for req_id, record in self.requests.items():
            if urlparse(record["url"]).path != path:
                continue
            if method is not None and record["method"] != method:
                continue
            if status is not None and record["status"] != status:
                continue
            matched.append(req_id)
        return matched


_DOM_SNAPSHOT_JS = """(() => {
  const root = document.getElementById('root');
  const panel = document.getElementById('wb-view-panel');
  const bootState = root ? (root.getAttribute('data-workbench-boot') || '') : '';
  const panelText = (panel && panel.innerText ? panel.innerText : '').trim();
  const unknownViewFallback = Boolean(document.querySelector('#wb-view-panel > .wb-page-panel'));
  const renderFailures = document.querySelectorAll('.wb-render-failure').length;
  const wbErrors = Array.from(document.querySelectorAll('.wb-error')).map((el) => ({
    text: (el.innerText || '').trim(),
    codes: Array.from(el.querySelectorAll('.wb-ref code')).map((c) => (c.textContent || '').trim()),
  }));
  const serverErrorMessages = Array.from(
    document.querySelectorAll('.wb-server-message[data-kind="error"], .wb-server-message[data-kind="danger"]')
  ).map((el) => (el.innerText || '').trim());
  const busyNodes = Array.from(document.querySelectorAll('[aria-busy="true"]')).map((el) => {
    const tag = el.tagName.toLowerCase();
    const cls = typeof el.className === 'string' ? el.className.trim().split(/\\s+/).filter(Boolean).join('.') : '';
    return cls ? tag + '.' + cls : tag;
  });
  const activeTab = document.querySelector('.plan-view-tabs [role="tab"][aria-selected="true"]');
  const choosePlanButtons = Array.from(document.querySelectorAll('#wb-view-panel button')).filter(
    (btn) => (btn.innerText || '').trim() === '选择计划'
  ).length;
  return {
    readyState: document.readyState,
    path: location.pathname + location.search,
    title: document.title,
    bootState,
    hasPanel: Boolean(panel),
    panelChildren: panel ? panel.childElementCount : 0,
    panelTextLen: panelText.length,
    unknownViewFallback,
    renderFailures,
    wbErrors,
    serverErrorMessages,
    busyNodes,
    activeTabId: activeTab ? (activeTab.id || '') : '',
    dataHits: {
      planProjectionButtons: document.querySelectorAll('[data-wb-scroll-key="plan-projection-table"] tbody button').length,
      planBars: document.querySelectorAll('[data-plan-bar]').length,
      planGraphState: document.querySelectorAll('[data-plan-graph-state]').length,
      fieldTasks: document.querySelectorAll('[data-field-task]').length,
      actualGanttRows: document.querySelectorAll('[data-actual-scroll] [data-task-row]').length,
      reportRows: document.querySelectorAll('[data-wb-scroll-key="report-primary-table"] tbody tr').length,
      outsourcingRefs: document.querySelectorAll('[data-outsourcing-ref]').length,
      trialRefs: document.querySelectorAll('[data-trial-ref]').length,
      choosePlanButtons,
    },
  };
})()"""

_BOOT_PROBE_JS = """(() => {
  const root = document.getElementById('root');
  return {
    readyState: document.readyState,
    bootState: root ? (root.getAttribute('data-workbench-boot') || '') : '',
    renderFailures: document.querySelectorAll('.wb-render-failure').length,
  };
})()"""


def _check_populated_business_hits(view: str, hits: Mapping[str, int], failures: List[str]) -> None:
    if view in ("analysis", "delay"):
        if hits["planProjectionButtons"] <= 0:
            failures.append('populated_dom_missing: [data-wb-scroll-key="plan-projection-table"] tbody button')
    elif view == "gantt":
        if hits["planBars"] <= 0:
            failures.append("populated_dom_missing: [data-plan-bar]")
        if hits["planGraphState"] > 0:
            failures.append("populated_dom_unexpected: [data-plan-graph-state]")
    elif view == "field":
        if hits["fieldTasks"] <= 0:
            failures.append("populated_dom_missing: [data-field-task]")
    elif view == "fieldgantt":
        if hits["actualGanttRows"] <= 0:
            failures.append("populated_dom_missing: [data-actual-scroll] [data-task-row]")
    elif view in ("reports", "review"):
        if hits["reportRows"] <= 0:
            failures.append('populated_dom_missing: [data-wb-scroll-key="report-primary-table"] tbody tr')
    elif view == "outsourcing":
        if hits["outsourcingRefs"] <= 0:
            failures.append("populated_dom_missing: [data-outsourcing-ref]")
    elif view == "trial":
        if hits["trialRefs"] <= 0:
            failures.append("populated_dom_missing: [data-trial-ref]")


def evaluate_page_result(
    *,
    stage: str,
    target: SmokeTarget,
    dom: Optional[Mapping[str, Any]],
    tracker: PageEventTracker,
    timed_out: bool = False,
    navigation_error: str = "",
    plans_list_empty: Optional[bool] = None,
) -> Tuple[bool, Dict[str, Any]]:
    """纯函数裁决单页 CDP 冒烟结果：统一收口两阶段通用不变量、空库 3 处精确白名单与有计划业务 DOM 命中。"""
    failures: List[str] = []
    if navigation_error:
        failures.append(f"navigation_error: {navigation_error}")
    if timed_out:
        failures.append(f"timeout: in_flight={list(tracker.in_flight.values())}")
    if tracker.console_errors:
        failures.append(f"console_errors: {tracker.console_errors}")
    if tracker.page_errors:
        failures.append(f"page_errors: {tracker.page_errors}")
    if tracker.failed_requests:
        failures.append(f"failed_requests: {tracker.failed_requests}")
    if tracker.external_urls:
        failures.append(f"external_urls: {tracker.external_urls}")

    if dom is None:
        failures.append("dom_snapshot_missing")
        actual_path = ""
        actual_title = ""
        boot_state = ""
        panel_children = 0
        panel_text_len = 0
        wb_errors: List[Dict[str, Any]] = []
        busy_nodes: List[str] = []
        data_hits: Mapping[str, int] = {}
    else:
        ready_state = dom["readyState"]
        boot_state = dom["bootState"]
        actual_path = dom["path"]
        actual_title = dom["title"]
        render_failures = dom["renderFailures"]
        unknown_fallback = dom["unknownViewFallback"]
        has_panel = dom["hasPanel"]
        panel_children = dom["panelChildren"]
        panel_text_len = dom["panelTextLen"]
        wb_errors = dom["wbErrors"]
        server_errors = dom["serverErrorMessages"]
        busy_nodes = dom["busyNodes"]
        data_hits = dom["dataHits"]

        if ready_state != "complete":
            failures.append(f"ready_state={ready_state!r}")
        if boot_state != "ready":
            failures.append(f"boot_state={boot_state!r}")
        if render_failures > 0:
            failures.append(f"render_failures={render_failures}")
        if actual_path != target.path:
            failures.append(f"path_mismatch: expected={target.path!r} actual={actual_path!r}")
        if target.expected_title not in actual_title:
            failures.append(f"title_mismatch: expected_contains={target.expected_title!r} actual={actual_title!r}")
        if unknown_fallback:
            failures.append("unknown_view_fallback: #wb-view-panel > .wb-page-panel")
        if not has_panel or panel_children <= 0 or panel_text_len <= 0:
            failures.append(f"panel_empty: has_panel={has_panel} children={panel_children} text_len={panel_text_len}")
        if target.view in _PLAN_TAB_VIEWS:
            expected_tab = f"wb-view-tab-{target.view}"
            if dom["activeTabId"] != expected_tab:
                failures.append(f"active_tab_mismatch: expected={expected_tab!r} actual={dom['activeTabId']!r}")
        if server_errors:
            failures.append(f"server_error_messages: {server_errors}")

        if busy_nodes:
            failures.append(f"busy_nodes: {busy_nodes}")
        if stage == STAGE_EMPTY and target.view in _ANALYTICS_EMPTY_VIEWS:
            if len(tracker.http_errors) != 1:
                failures.append(f"expected_single_409_analytics: got={len(tracker.http_errors)}")
            else:
                err = tracker.http_errors[0]
                if err.method != "GET" or urlparse(err.url).path != "/api/workbench/v1/analytics" or err.status != 409:
                    failures.append(f"unexpected_http_error: {err.method} {err.status} {err.url}")
                if err.error_code != "plan_unavailable":
                    failures.append(f"unexpected_analytics_error_code: {err.error_code!r}")
            if len(wb_errors) != 1 or "plan_unavailable" not in wb_errors[0]["codes"]:
                failures.append(f"expected_plan_unavailable_wb_error: got={wb_errors}")
        elif stage == STAGE_EMPTY and target.view == "fieldgantt":
            if tracker.http_errors:
                failures.append(f"http_errors: {[f'{e.method} {e.status} {e.url}' for e in tracker.http_errors]}")
            if plans_list_empty is None:
                failures.append("missing_plans_200_request")
            elif plans_list_empty is not True:
                failures.append("plans_list_not_empty")
            if tracker.request_ids_for_path("/api/workbench/v1/actual-gantt"):
                failures.append("unexpected_actual_gantt_request_on_empty_db")
            if len(wb_errors) != 1 or _FIELDGANTT_MISSING_PLAN_TEXT not in wb_errors[0]["text"]:
                failures.append(f"expected_missing_plan_wb_error: got={wb_errors}")
            if data_hits["choosePlanButtons"] <= 0:
                failures.append("missing_choose_plan_button")
        else:
            if tracker.http_errors:
                failures.append(f"http_errors: {[f'{e.method} {e.status} {e.url}' for e in tracker.http_errors]}")
            if wb_errors:
                failures.append(f"wb_errors: {wb_errors}")
            if stage == STAGE_POPULATED:
                _check_populated_business_hits(target.view, data_hits, failures)

    report: Dict[str, Any] = {
        "stage": stage,
        "target": target.name,
        "view": target.view,
        "path": actual_path,
        "title": actual_title,
        "boot_state": boot_state,
        "panel_children": panel_children,
        "panel_text_len": panel_text_len,
        "requests_seen": len(tracker.requests),
        "in_flight_remaining": list(tracker.in_flight.values()),
        "http_errors": [
            {
                "method": item.method,
                "status": item.status,
                "url": item.url,
                "error_code": item.error_code,
            }
            for item in tracker.http_errors
        ],
        "wb_errors": wb_errors,
        "busy_nodes": busy_nodes,
        "console_errors": list(tracker.console_errors),
        "page_errors": list(tracker.page_errors),
        "failed_requests": list(tracker.failed_requests),
        "external_urls": list(tracker.external_urls),
        "data_hits": dict(data_hits),
        "timed_out": bool(timed_out),
        "failures": failures,
    }
    return len(failures) == 0, report


def _fetch_json_body(client: _CdpSession, request_id: str, timeout: float = 1.0) -> Optional[Dict[str, Any]]:
    try:
        resp = client.call("Network.getResponseBody", {"requestId": request_id}, timeout=timeout)
    except CdpProtocolError:
        return None
    raw = str(resp.get("body") or "")
    if resp.get("base64Encoded"):
        try:
            raw = base64.b64decode(raw).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _consume_client_events(client: _CdpSession, tracker: PageEventTracker) -> None:
    if not client.events:
        return
    now = time.monotonic()
    for ev in client.events:
        tracker.consume(ev, now=now)
    client.events.clear()


def _check_target(
    client: _CdpSession,
    base_url: str,
    target: SmokeTarget,
    *,
    stage: str,
    settle_seconds: float,
    page_timeout: float,
    deadline: Optional[float] = None,
) -> Tuple[bool, Dict[str, Any]]:
    client.events.clear()
    started_at = time.monotonic()
    page_deadline = started_at + page_timeout
    if deadline is not None:
        page_deadline = min(page_deadline, deadline)
    remaining = page_deadline - started_at
    if remaining <= 0:
        return evaluate_page_result(
            stage=stage,
            target=target,
            dom=None,
            tracker=PageEventTracker(started_at=started_at),
            timed_out=True,
        )

    target_url = base_url + target.path
    try:
        nav_result = client.call("Page.navigate", {"url": target_url}, timeout=min(remaining, 10.0))
    except CdpProtocolError:
        if time.monotonic() >= page_deadline:
            return evaluate_page_result(
                stage=stage,
                target=target,
                dom=None,
                tracker=PageEventTracker(started_at=started_at),
                timed_out=True,
            )
        raise
    nav_error = str(nav_result.get("errorText") or "")
    tracker = PageEventTracker(
        frame_id=str(nav_result.get("frameId") or ""),
        loader_id=str(nav_result.get("loaderId") or ""),
        started_at=time.monotonic(),
    )
    _consume_client_events(client, tracker)
    if nav_error:
        return evaluate_page_result(stage=stage, target=target, dom=None, tracker=tracker, navigation_error=nav_error)

    dom_state: Optional[Mapping[str, Any]] = None
    settled = False
    short_circuited = False
    boot_ready_at: Optional[float] = None

    while time.monotonic() < page_deadline:
        remaining = page_deadline - time.monotonic()
        client.drain_events(min(POLL_INTERVAL_SECONDS, max(0.0, remaining)))
        _consume_client_events(client, tracker)

        if tracker.page_errors:
            short_circuited = True
            break
        if not tracker.navigated:
            continue

        remaining = page_deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            probe = client.eval_js(_BOOT_PROBE_JS, timeout=min(remaining, 5.0))
        except CdpProtocolError:
            if time.monotonic() >= page_deadline:
                break
            raise
        client.drain_events(0.0)
        _consume_client_events(client, tracker)

        if tracker.page_errors or probe["bootState"] == "failed" or probe["renderFailures"] > 0:
            short_circuited = True
            break

        dom_ready = probe["readyState"] == "complete" and probe["bootState"] == "ready"
        now = time.monotonic()
        if dom_ready:
            if boot_ready_at is None:
                boot_ready_at = now
        else:
            boot_ready_at = None
        quiet_since = max(tracker.last_activity_at, boot_ready_at) if boot_ready_at is not None else now
        if dom_ready and not tracker.in_flight and (now - quiet_since) >= settle_seconds:
            remaining = page_deadline - time.monotonic()
            if remaining <= 0:
                break
            before_activity = tracker.last_activity_at
            try:
                snapshot = client.eval_js(_DOM_SNAPSHOT_JS, timeout=min(remaining, 5.0))
            except CdpProtocolError:
                if time.monotonic() >= page_deadline:
                    break
                raise
            client.drain_events(0.0)
            _consume_client_events(client, tracker)
            if tracker.in_flight or tracker.last_activity_at != before_activity:
                continue
            dom_state = snapshot
            settled = True
            break

    timed_out = not settled and not short_circuited
    if short_circuited:
        remaining = page_deadline - time.monotonic()
        if remaining > 0:
            try:
                dom_state = client.eval_js(_DOM_SNAPSHOT_JS, timeout=min(1.5, remaining))
                client.drain_events(0.0)
                _consume_client_events(client, tracker)
            except CdpProtocolError:
                dom_state = None

    plans_list_empty: Optional[bool] = None
    if not timed_out:
        for err in list(tracker.http_errors):
            if not err.request_id:
                continue
            remaining = page_deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            body = _fetch_json_body(client, err.request_id, timeout=min(1.0, remaining))
            if body and isinstance(body.get("error"), dict):
                code = str(body["error"].get("code") or "")
                if code:
                    tracker.attach_error_code(err.request_id, code)

    if not timed_out and stage == STAGE_EMPTY and target.view == "fieldgantt":
        plan_req_ids = tracker.request_ids_for_path("/api/workbench/v1/plans", method="GET", status=200)
        if plan_req_ids:
            remaining = page_deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
            else:
                body = _fetch_json_body(client, plan_req_ids[-1], timeout=min(1.0, remaining))
                plans_list_empty = bool(
                    body is not None
                    and isinstance(body.get("data"), dict)
                    and isinstance(body["data"].get("plans"), list)
                    and len(body["data"]["plans"]) == 0
                )

    return evaluate_page_result(
        stage=stage,
        target=target,
        dom=dom_state,
        tracker=tracker,
        timed_out=timed_out,
        plans_list_empty=plans_list_empty,
    )


def _seed_populated_workbench(base_url: str, *, deadline: Optional[float] = None) -> Dict[str, Any]:
    """在同一服务会话内注入 (2, 12) 样板、发布正式计划，并建 1 份试调草稿 + 1 笔真实外协发出登记。"""
    from tools.dynamic_site_e2e.scheduling import adopt_candidate, preflight, recommended, solve
    from web.sample_suite.sample_http import BASE, SampleClient
    from web.sample_suite.sample_injection import inject_sample

    t0 = time.monotonic()
    _remaining_budget(deadline, "注入样板")
    seed = inject_sample(base_url, None, 2, 12)
    client = SampleClient(
        base_url,
        timeout=max(1, int(_bounded_timeout(30.0, deadline, "初始化排产客户端"))),
        request_prefix="ui-cdp-smoke-",
    )
    preflight_input = dict(
        seed["schedule_window"],
        batch_refs=sorted(seed["refs"]["batch"].values()),
        hold_window=None,
        search_depth_tier="fast",
    )
    client.timeout = max(1, int(_bounded_timeout(30.0, deadline, "排产预检")))
    pf = preflight(client, preflight_input)
    client.timeout = max(1, int(_bounded_timeout(30.0, deadline, "排产求解")))
    run = solve(client, pf["input_ref"])
    client.timeout = max(1, int(_bounded_timeout(30.0, deadline, "读取推荐方案")))
    rec = recommended(client, run["run_ref"])
    client.timeout = max(1, int(_bounded_timeout(30.0, deadline, "采用推荐方案")))
    plan = adopt_candidate(client, rec["candidate_ref"], "UI CDP 冒烟验证正式计划")

    client.timeout = max(1, int(_bounded_timeout(30.0, deadline, "创建试调草稿")))
    draft_input = {"base": {"plan_ref": plan["plan_ref"]}}
    draft_preview = client.post(BASE + "/trial/drafts/preview", draft_input)["data"]
    draft_ref = client.command(BASE + "/trial/drafts", draft_preview["write_context"], draft_input)["data"]["draft_ref"]

    client.timeout = max(1, int(_bounded_timeout(30.0, deadline, "登记合并外协")))
    target_rows = client.get(BASE + "/outsourcing/targets?page=1&size=20")["items"]
    first = next((row for row in target_rows if row["can_register"] and row["external_group_ref"] is not None), None)
    if first is None:
        raise RuntimeError("样板注入后未找到可登记的合并外协目标组。")
    members = sorted(
        (
            row
            for row in target_rows
            if row["can_register"]
            and row["batch_ref"] == first["batch_ref"]
            and row["external_group_ref"] == first["external_group_ref"]
        ),
        key=lambda row: row["sequence"],
    )
    if len(members) < 2:
        raise RuntimeError(f"样板注入后合并外协目标组成员不足 2 道：{first['external_group_ref']}")
    sent_date = seed["schedule_window"]["start_date"]
    planned_date = (max(date.fromisoformat(sent_date), date.today()) + timedelta(days=3)).isoformat()
    outsourcing_input = {
        "target": {
            "kind": "merged",
            "batch_ref": first["batch_ref"],
            "supplier_ref": first["supplier_ref"],
            "operation_refs": [row["operation_ref"] for row in members],
        },
        "sent": f"{sent_date}T09:00:00",
        "planned": f"{planned_date}T17:00:00",
        "confirmedState": "in_transit",
        "declared_operator": "UI CDP 冒烟验证",
        "reason": "UI CDP 冒烟验证真实外协发出登记",
    }
    out_preview = client.post(BASE + "/outsourcing/receipts/preview", {"input": outsourcing_input})["data"]
    outsourcing_ref = client.command(
        BASE + "/outsourcing/receipts", out_preview["write_context"], out_preview["input"]
    )["data"]["outsourcing_ref"]
    return {
        "plan_ref": plan["plan_ref"],
        "draft_ref": draft_ref,
        "outsourcing_ref": outsourcing_ref,
        "elapsed_seconds": time.monotonic() - t0,
    }


def _parse_args(argv: Optional[Sequence[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="真浏览器 CDP 双阶段工作台路由冒烟验证（零第三方依赖）。")
    parser.add_argument(
        "--views",
        default=None,
        help="逗号分隔的入口名列表（默认全部 16 视图 + /workbench/trial 共 17 个入口）",
    )
    parser.add_argument(
        "--chrome", default=None, help="显式指定 Chrome/Chromium 可执行文件路径（默认读取 APS_CHROME_PATH 或自动探测）"
    )
    parser.add_argument(
        "--settle-seconds",
        type=float,
        default=DEFAULT_SETTLE_SECONDS,
        help=f"网络归零与 boot=ready 后连续静默收口秒数（默认 {DEFAULT_SETTLE_SECONDS}）",
    )
    parser.add_argument(
        "--page-timeout",
        type=float,
        default=PAGE_TIMEOUT_SECONDS,
        help=f"单页导航+收口硬超时秒数（默认 {PAGE_TIMEOUT_SECONDS}）",
    )
    parser.add_argument(
        "--total-timeout",
        type=float,
        default=DEFAULT_TOTAL_TIMEOUT_SECONDS,
        help=f"全链硬超时秒数，覆盖编译、启动、34 页、样板注入与清理（默认 {DEFAULT_TOTAL_TIMEOUT_SECONDS}）",
    )
    parser.add_argument("--keep-work-dir", action="store_true", help="结束后保留 /tmp 临时工作目录")
    parser.add_argument("--_worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--_work-dir", default=None, help=argparse.SUPPRESS)
    return parser.parse_args(argv)


_BATCH_FEEDBACK_JS = """
(async () => {
  const page = document.querySelector('[data-batch-workspace]');
  const rows = page.querySelectorAll('tbody input[type=checkbox]:enabled');
  const frame = () => new Promise(requestAnimationFrame);
  const click = (scope, label) => [...scope.querySelectorAll('button:enabled')]
    .find(button => button.innerText.trim() === label).click();
  rows[Math.floor(Math.random() * rows.length)].click();
  await frame();
  click(page, '批量修改');
  await frame();
  const dialog = page.querySelector('[role=dialog]');
  click(dialog, '预览变更');
  while (!dialog.querySelector('.wb-error')) await frame();
  const errors = page.querySelectorAll('.wb-error');
  const inside = [...errors].filter(node => dialog.contains(node) && node.innerText.trim()).length;
  click(dialog, '取消');
  await frame();
  return {inside, total: errors.length, closed: !dialog.isConnected, remaining: page.querySelectorAll('.wb-error').length};
})()
"""


def _check_batch_feedback(client: _CdpSession, deadline: Optional[float]) -> None:
    client.events.clear()
    result = client.eval_js(_BATCH_FEEDBACK_JS, timeout=_bounded_timeout(8.0, deadline, "批次错误归属"))
    statuses = [
        event["params"]["response"]["status"]
        for event in client.events
        if event["method"] == "Network.responseReceived"
        and event["params"]["response"]["url"].endswith("/entities/batch/bulk-preview")
    ]
    if statuses != [422] or result != {"inside": 1, "total": 1, "closed": True, "remaining": 0}:
        raise RuntimeError(f"空批量修改应只在窗口报错一次，关窗清除：HTTP {statuses}，界面 {result}")


def _run_stage(
    client: _CdpSession,
    base_url: str,
    targets: Sequence[SmokeTarget],
    *,
    stage: str,
    settle_seconds: float,
    page_timeout: float,
    deadline: Optional[float] = None,
) -> Tuple[bool, bool]:
    stage_ok = True
    for target in targets:
        if deadline is not None and time.monotonic() >= deadline:
            return False, True
        t0 = time.monotonic()
        ok, report = _check_target(
            client,
            base_url,
            target,
            stage=stage,
            settle_seconds=settle_seconds,
            page_timeout=page_timeout,
            deadline=deadline,
        )
        dt_ms = (time.monotonic() - t0) * 1000.0
        status = "PASS" if ok else "FAIL"
        print(
            f"[ui-cdp-smoke] [{stage:<9}] {status} target={target.name:<16} title={report['title']!r} "
            f"reqs={report['requests_seen']} text={report['panel_text_len']} ({dt_ms:.0f}ms)"
        )
        if not ok:
            stage_ok = False
            print(f"  detail: {json.dumps(report, ensure_ascii=False)}")
        elif stage == STAGE_POPULATED and target.view == "batches":
            _check_batch_feedback(client, deadline)
            print("[ui-cdp-smoke] PASS 批次预检拒绝与关窗清理")
        if report["timed_out"] or (deadline is not None and time.monotonic() >= deadline):
            return False, True
    return stage_ok, False


def _run_worker(
    args: argparse.Namespace,
    targets: Sequence[SmokeTarget],
    chrome_path: str,
    work_dir: Path,
) -> int:
    started = time.monotonic()
    total_deadline = started + args.total_timeout
    interrupted_signals: List[int] = []

    def _on_worker_signal(signum: int) -> None:
        if interrupted_signals:
            return
        interrupted_signals.append(signum)
        raise _SmokeInterrupted(f"工作进程收到终止信号 {signum}")

    with _install_signal_handlers(_on_worker_signal):
        try:
            with _running_flask_and_solver(work_dir, deadline=total_deadline) as base_url:
                with _running_headless_chrome(chrome_path, work_dir, deadline=total_deadline) as client:
                    empty_ok, empty_aborted = _run_stage(
                        client,
                        base_url,
                        targets,
                        stage=STAGE_EMPTY,
                        settle_seconds=args.settle_seconds,
                        page_timeout=args.page_timeout,
                        deadline=total_deadline,
                    )
                    if empty_aborted:
                        print("[ui-cdp-smoke] FAILED: 阶段 1 超时，已停止后续页面与阶段 2")
                        return 1
                    seeded = _seed_populated_workbench(base_url, deadline=total_deadline)
                    print(
                        f"[ui-cdp-smoke] seeded (2,12) plan={seeded['plan_ref']} draft={seeded['draft_ref']} "
                        f"outsourcing={seeded['outsourcing_ref']} ({seeded['elapsed_seconds']:.2f}s)"
                    )
                    populated_ok, populated_aborted = _run_stage(
                        client,
                        base_url,
                        targets,
                        stage=STAGE_POPULATED,
                        settle_seconds=args.settle_seconds,
                        page_timeout=args.page_timeout,
                        deadline=total_deadline,
                    )
                    if populated_aborted:
                        print("[ui-cdp-smoke] FAILED: 阶段 2 超时，已停止后续页面")
                        return 1
            elapsed = time.monotonic() - started
            total_pages = len(targets) * 2
            print(f"[ui-cdp-smoke] chrome={chrome_path} pages={total_pages} ({len(targets)}x2) total={elapsed:.2f}s")
            if empty_ok and populated_ok:
                print("[ui-cdp-smoke] PASSED")
                return 0
            print("[ui-cdp-smoke] FAILED")
            return 1
        except (_SmokeInterrupted, Exception) as exc:
            print(f"[ui-cdp-smoke] FAILED: {exc}")
            return 1


def _build_worker_command(
    args: argparse.Namespace, chrome_path: str, work_dir: Path, worker_timeout: float
) -> List[str]:
    cmd = [
        sys.executable,
        "-B",
        "-m",
        "tools.verify_ui_cdp_smoke",
        "--_worker",
        "--_work-dir",
        str(work_dir),
        "--chrome",
        chrome_path,
        "--settle-seconds",
        str(args.settle_seconds),
        "--page-timeout",
        str(args.page_timeout),
        "--total-timeout",
        f"{worker_timeout:.3f}",
    ]
    if args.views is not None:
        cmd.extend(["--views", args.views])
    return cmd


def _build_worker_env() -> Dict[str, str]:
    worker_env = dict(os.environ)
    worker_env["PYTHONUNBUFFERED"] = "1"
    repo_root_str = str(REPO_ROOT)
    existing = worker_env.get("PYTHONPATH", "")
    paths = [item for item in existing.split(os.pathsep) if item] if existing else []
    if repo_root_str not in paths:
        worker_env["PYTHONPATH"] = os.pathsep.join([repo_root_str] + paths)
    return worker_env


def _supervise_worker(args: argparse.Namespace, chrome_path: str, work_dir: Path) -> int:
    total_deadline = time.monotonic() + args.total_timeout
    cleanup_reserve = min(5.0, max(0.1, args.total_timeout * 0.2))
    worker_deadline = total_deadline - cleanup_reserve
    worker_timeout = max(0.05, worker_deadline - time.monotonic())
    worker_cmd = _build_worker_command(args, chrome_path, work_dir, worker_timeout)
    worker_env = _build_worker_env()

    cancelled_signals: List[int] = []
    cancel_event = threading.Event()

    def _on_parent_signal(signum: int) -> None:
        if not cancelled_signals:
            cancelled_signals.append(signum)
        cancel_event.set()

    proc: Optional[subprocess.Popen] = None
    timed_out = False
    rc: Optional[int] = None
    with _install_signal_handlers(_on_parent_signal):
        try:
            if os.name == "nt":
                proc = subprocess.Popen(
                    worker_cmd,
                    env=worker_env,
                    creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
                )
            else:
                proc = subprocess.Popen(worker_cmd, env=worker_env, start_new_session=True)

            while True:
                rc = proc.poll()
                if rc is not None:
                    break
                if cancel_event.is_set():
                    break
                remaining = worker_deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                cancel_event.wait(min(0.05, remaining))
        finally:
            if proc is not None:
                grace = min(cleanup_reserve, max(0.0, total_deadline - time.monotonic()))
                forced = timed_out or bool(cancelled_signals) or proc.poll() is None
                _terminate_worker_tree(proc, grace_seconds=grace, forced=forced)
                rc = proc.returncode
            if args.keep_work_dir:
                print(f"[ui-cdp-smoke] 工作目录已保留：{work_dir}")
            else:
                shutil.rmtree(str(work_dir), ignore_errors=True)

    if cancelled_signals:
        sig_num = cancelled_signals[0]
        try:
            sig_label = signal.Signals(sig_num).name
        except ValueError:
            sig_label = str(sig_num)
        print(f"[ui-cdp-smoke] FAILED: 收到终止信号 {sig_label}，已回收工作进程组")
        return 1
    if timed_out:
        print(f"[ui-cdp-smoke] FAILED: 全链总超时（{args.total_timeout:.2f}s），已回收工作进程组")
        return 1
    return int(rc) if rc is not None else 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    if args.settle_seconds < 0 or args.page_timeout <= 0 or args.total_timeout <= 0:
        print("[ui-cdp-smoke] --settle-seconds 须 >= 0 且 --page-timeout / --total-timeout 须 > 0。")
        return 2
    try:
        targets = resolve_targets(args.views)
    except ValueError as exc:
        print(f"[ui-cdp-smoke] {exc}")
        return 2

    chrome_path = find_chrome_binary(args.chrome)
    if not chrome_path:
        print(
            "[ui-cdp-smoke] 未找到可用的 Chrome/Chromium 可执行文件。"
            "请安装 Chrome/Chromium，或通过 APS_CHROME_PATH=/path/to/chrome / --chrome 指定后重试。"
        )
        return 2

    if args._worker:
        if not args._work_dir:
            print("[ui-cdp-smoke] 内部工作进程缺少 --_work-dir。")
            return 2
        return _run_worker(args, targets, chrome_path, Path(args._work_dir))

    tmp_parent = Path(tempfile.gettempdir()).resolve()
    repo_resolved = REPO_ROOT.resolve()
    if tmp_parent == repo_resolved or repo_resolved in tmp_parent.parents:
        print(f"[ui-cdp-smoke] 系统临时目录位于仓库内，拒绝启动：{tmp_parent}")
        return 2

    work_dir = Path(tempfile.mkdtemp(prefix="aps-ui-cdp-smoke-", dir=str(tmp_parent)))
    return _supervise_worker(args, chrome_path, work_dir)


if __name__ == "__main__":
    raise SystemExit(main())
