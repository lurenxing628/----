"""真浏览器 CDP 冒烟自证探针：仓外 /tmp SQLite + 真 Flask + 真 Go aps-solver + 本机 Chrome/Chromium。

用法：
    python -m tools.verify_ui_cdp_smoke [--views dashboard,batches,...] [--chrome /path/to/chrome] [--keep-work-dir]

退出码：
    0  所有核心工作台路由通过（零 console error、零 pageerror、零 HTTP 5xx、零外网请求、主视图成功挂载）
    1  启动或某条路由校验失败
    2  未找到可用的 Chrome/Chromium（可设 APS_CHROME_PATH 或传 --chrome）
"""

import argparse
import base64
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple
from urllib.error import URLError
from urllib.parse import urlparse
from urllib.request import ProxyHandler, build_opener

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_VIEWS = ("dashboard", "batches", "process", "run", "analysis", "field", "reports", "system")
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_LOCAL_OPENER = build_opener(ProxyHandler({}))


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_get_json(url: str, timeout: float = 5.0) -> Any:
    with _LOCAL_OPENER.open(url, timeout=timeout) as resp:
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
            except socket.timeout:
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
        deadline = time.monotonic() + wait_seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            msg = self._recv_message(min(remaining, 0.1))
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


def _ensure_solver_bin(work_dir: Path) -> Optional[str]:
    """未显式指定 APS_SOLVER_BIN 且宿主缺少 go-legacy-win7 时，用本机 go 编译纯标准库 aps-solver 到仓外临时目录。"""
    if os.environ.get("APS_SOLVER_BIN"):
        return None
    win7_go = os.environ.get("APS_GO_WIN7_BIN") or str(Path.home() / ".local" / "go-legacy-win7" / "bin" / "go")
    if os.path.isfile(win7_go):
        return None
    go_bin = shutil.which("go")
    if not go_bin:
        return None
    suffix = ".exe" if sys.platform == "win32" else ""
    target = work_dir / "bin" / ("aps-solver" + suffix)
    target.parent.mkdir(parents=True, exist_ok=True)
    build_env = dict(os.environ, CGO_ENABLED="0")
    completed = subprocess.run(
        [go_bin, "build", "-o", str(target), "./cmd/aps-solver"],
        cwd=str(REPO_ROOT / "solver_go"),
        env=build_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if completed.returncode != 0:
        raise RuntimeError("编译临时 aps-solver 失败：" + completed.stdout.decode("utf-8", "replace").strip())
    return str(target)


@contextmanager
def _running_flask_and_solver(work_dir: Path) -> Iterator[str]:
    """在仓外 work_dir 启动真 Flask 与真 Go aps-solver，退出时完整停机并释放运行锁。"""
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
    os.environ["APS_ENV"] = "production"
    built_solver = _ensure_solver_bin(work_dir)
    if built_solver:
        os.environ["APS_SOLVER_BIN"] = built_solver
    os.environ["APS_SHARED_DATA_ROOT"] = str(work_dir)
    os.environ["APS_DB_PATH"] = str(db_path)
    os.environ["APS_LOG_DIR"] = str(log_dir)
    os.environ["APS_BACKUP_DIR"] = str(backup_dir)
    os.environ["APS_EXCEL_TEMPLATE_DIR"] = str(excel_dir)

    from werkzeug.serving import ThreadedWSGIServer

    from core.infrastructure.kernel_session import close_default_kernel_session
    from web.bootstrap.factory import create_app_core
    from web.bootstrap.launcher_paths import current_runtime_owner
    from web.bootstrap.launcher_runtime_lock import acquire_runtime_lock, release_runtime_lock
    from web.bootstrap.workbench_run_runtime import install_workbench_run_runtime
    from web.bootstrap.workbench_system_restore import install_workbench_system_restore_host

    app = create_app_core()
    lock: Optional[Dict[str, Any]] = None
    server: Optional[ThreadedWSGIServer] = None
    thread: Optional[threading.Thread] = None
    try:
        lock = acquire_runtime_lock(
            str(launcher_dir),
            owner=current_runtime_owner(),
            exe_path=sys.executable,
            db_path=app.config["DATABASE_PATH"],
        )
        runtime = install_workbench_run_runtime(app, runtime_lock=lock)
        if runtime.status.get("ready") is not True:
            raise RuntimeError(f"Go 求解器排产运行时未就绪：{runtime.status}")
        install_workbench_system_restore_host(app, runtime=runtime)
        server = ThreadedWSGIServer("127.0.0.1", 0, app)
        port = int(server.server_address[1])
        thread = threading.Thread(target=server.serve_forever, name="ui-cdp-smoke-wsgi", daemon=True)
        thread.start()
        yield f"http://127.0.0.1:{port}"
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5.0)
        close_default_kernel_session()
        registered = app.extensions.get("workbench_run_runtime")
        stopped = True
        if registered is not None:
            stopped = bool(registered.shutdown(timeout=30))
        if lock is not None and stopped:
            release_runtime_lock(str(launcher_dir), expected_payload=lock)
        for key, old in saved_env.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


@contextmanager
def _running_headless_chrome(chrome_path: str, work_dir: Path) -> Iterator[CdpClient]:
    """启动无头 Chrome/Chromium 并连接到首个页面目标的 CDP WebSocket。"""
    debug_port = _pick_free_port()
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
        ws_url = _wait_for_cdp_target(debug_port, proc, timeout=15.0)
        client = CdpClient(ws_url, timeout=15.0)
        client.call("Page.enable")
        client.call("Runtime.enable")
        client.call("Network.enable")
        yield client
    finally:
        if client is not None:
            client.close()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5.0)
        if proc.stderr is not None:
            proc.stderr.close()


def _wait_for_cdp_target(debug_port: int, proc: subprocess.Popen, timeout: float) -> str:
    deadline = time.monotonic() + timeout
    list_url = f"http://127.0.0.1:{debug_port}/json/list"
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            stderr_text = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
            raise RuntimeError(f"Chrome 启动后立即退出（code={proc.returncode}）：{stderr_text.strip()}")
        try:
            targets = _http_get_json(list_url, timeout=1.0)
            for item in targets:
                if item.get("type") == "page" and item.get("webSocketDebuggerUrl"):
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


def _format_console_args(args: Sequence[Dict[str, Any]]) -> str:
    parts = []
    for arg in args:
        if "value" in arg:
            parts.append(str(arg["value"]))
        elif "description" in arg:
            parts.append(str(arg["description"]))
        else:
            parts.append(str(arg.get("type", "")))
    return " ".join(parts)


def _check_view(client: CdpClient, base_url: str, view: str, settle_seconds: float) -> Tuple[bool, Dict[str, Any]]:
    client.events.clear()
    url = f"{base_url}/workbench?view={view}"
    client.call("Page.navigate", {"url": url})

    deadline = time.monotonic() + 15.0
    dom_state: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        client.drain_events(0.15)
        dom_state = (
            client.eval_js(
                """(() => {
              const root = document.getElementById('root');
              const main = document.querySelector('main, .page-content, .wb-main, [role="main"]');
              const nav = document.querySelector('nav, aside, .wb-sidebar');
              const text = (root && root.innerText ? root.innerText : '').trim();
              const boundaryFatal = text.includes('页面渲染出现异常') || text.includes('页面地址里的定位信息无效');
              return {
                readyState: document.readyState,
                rootChildren: root ? root.childElementCount : 0,
                hasMain: Boolean(main),
                hasNav: Boolean(nav),
                textLen: text.length,
                title: document.title,
                boundaryFatal,
              };
            })()"""
            )
            or {}
        )
        if (
            dom_state.get("readyState") == "complete"
            and dom_state.get("rootChildren", 0) > 0
            and dom_state.get("textLen", 0) > 0
        ):
            break
    client.drain_events(settle_seconds)

    console_errors: List[str] = []
    page_errors: List[str] = []
    http_5xx: List[str] = []
    failed_requests: List[str] = []
    external_urls: List[str] = []
    request_urls: Dict[str, str] = {}

    for ev in client.events:
        method = ev.get("method", "")
        params = ev.get("params") or {}
        if method == "Runtime.consoleAPICalled" and params.get("type") == "error":
            console_errors.append(_format_console_args(params.get("args") or []))
        elif method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            exc_obj = details.get("exception") or {}
            page_errors.append(str(exc_obj.get("description") or details.get("text") or "uncaught exception"))
        elif method == "Network.requestWillBeSent":
            req = params.get("request") or {}
            req_url = str(req.get("url") or "")
            if params.get("requestId"):
                request_urls[str(params["requestId"])] = req_url
            if _is_external_url(req_url):
                external_urls.append(req_url)
        elif method == "Network.responseReceived":
            resp = params.get("response") or {}
            status = int(resp.get("status") or 0)
            if status >= 500:
                http_5xx.append(f"{status} {resp.get('url', '')}")
        elif method == "Network.loadingFailed":
            if params.get("canceled"):
                continue
            err_text = str(params.get("errorText") or "")
            if err_text == "net::ERR_ABORTED":
                continue
            req_url = request_urls.get(str(params.get("requestId") or ""), "")
            failed_requests.append(f"{err_text} {req_url}".strip())

    mounted = bool(
        dom_state.get("rootChildren", 0) > 0
        and dom_state.get("textLen", 0) > 0
        and (dom_state.get("hasMain") or dom_state.get("hasNav"))
    )
    boundary_fatal = bool(dom_state.get("boundaryFatal"))
    ok = (
        mounted
        and not boundary_fatal
        and not console_errors
        and not page_errors
        and not http_5xx
        and not failed_requests
        and not external_urls
    )
    return ok, {
        "view": view,
        "title": dom_state.get("title", ""),
        "mounted": mounted,
        "text_len": dom_state.get("textLen", 0),
        "boundary_fatal": boundary_fatal,
        "console_errors": console_errors,
        "page_errors": page_errors,
        "http_5xx": http_5xx,
        "failed_requests": failed_requests,
        "external_urls": external_urls,
        "requests_seen": len(request_urls),
    }


def _parse_args(argv: Optional[Sequence[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="真浏览器 CDP 核心工作台路由冒烟验证（零第三方依赖）。")
    parser.add_argument("--views", default=",".join(DEFAULT_VIEWS), help="逗号分隔的 workbench view 列表")
    parser.add_argument(
        "--chrome", default=None, help="显式指定 Chrome/Chromium 可执行文件路径（默认读取 APS_CHROME_PATH 或自动探测）"
    )
    parser.add_argument("--settle-seconds", type=float, default=0.6, help="每页挂载后等待异步请求收口秒数")
    parser.add_argument("--keep-work-dir", action="store_true", help="结束后保留 /tmp 临时工作目录")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    chrome_path = find_chrome_binary(args.chrome)
    if not chrome_path:
        print(
            "[ui-cdp-smoke] 未找到可用的 Chrome/Chromium 可执行文件。"
            "请安装 Chrome/Chromium，或通过 APS_CHROME_PATH=/path/to/chrome / --chrome 指定后重试。"
        )
        return 2

    views = [item.strip() for item in args.views.split(",") if item.strip()]
    if not views:
        print("[ui-cdp-smoke] --views 不能为空。")
        return 2

    tmp_parent = Path(tempfile.gettempdir()).resolve()
    repo_resolved = REPO_ROOT.resolve()
    if tmp_parent == repo_resolved or repo_resolved in tmp_parent.parents:
        print(f"[ui-cdp-smoke] 系统临时目录位于仓库内，拒绝启动：{tmp_parent}")
        return 2

    work_dir = Path(tempfile.mkdtemp(prefix="aps-ui-cdp-smoke-", dir=str(tmp_parent)))
    if not args.keep_work_dir:
        import atexit

        atexit.register(shutil.rmtree, str(work_dir), True)
    started = time.monotonic()
    all_ok = True
    try:
        with _running_flask_and_solver(work_dir) as base_url:
            with _running_headless_chrome(chrome_path, work_dir) as client:
                for view in views:
                    t0 = time.monotonic()
                    ok, report = _check_view(client, base_url, view, settle_seconds=args.settle_seconds)
                    dt_ms = (time.monotonic() - t0) * 1000.0
                    status = "PASS" if ok else "FAIL"
                    print(
                        f"[ui-cdp-smoke] {status} view={view:<10} title={report['title']!r} "
                        f"reqs={report['requests_seen']} text={report['text_len']} ({dt_ms:.0f}ms)"
                    )
                    if not ok:
                        all_ok = False
                        print(f"  detail: {json.dumps(report, ensure_ascii=False)}")
        elapsed = time.monotonic() - started
        print(f"[ui-cdp-smoke] chrome={chrome_path} views={len(views)} total={elapsed:.2f}s")
        if all_ok:
            print("[ui-cdp-smoke] PASSED")
            return 0
        print("[ui-cdp-smoke] FAILED")
        return 1
    except Exception as exc:
        print(f"[ui-cdp-smoke] FAILED: {exc}")
        return 1
    finally:
        if args.keep_work_dir:
            print(f"[ui-cdp-smoke] 工作目录已保留：{work_dir}")


if __name__ == "__main__":
    raise SystemExit(main())
