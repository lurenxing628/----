"""真服务流式备份导入准入、重启四重门禁/CSP 与双进程同端口接力闭环测试。"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple, cast

from werkzeug.test import Client
from werkzeug.wrappers import Response

from core.infrastructure.migration_state import CURRENT_SCHEMA_VERSION
from tests._support.schema_template import clone_schema_db
from web.bootstrap import (
    factory,
    launcher_paths,
    launcher_processes,
    launcher_runtime_lock,
    workbench_run_runtime,
    workbench_system_restore,
)
from web.bootstrap import (
    workbench_system_restore_recovery as cold_mod,
)
from web.bootstrap.app_config import BACKUP_IMPORT_PATH, BACKUP_MAX_UPLOAD_BYTES
from web.bootstrap.launcher_shutdown import RuntimeHostStopTransport

REPO_ROOT = Path(__file__).resolve().parents[2]
SYS = "/api/workbench/v1/system"
RESTART_PATH = f"{SYS}/restore-host/restart"
IMPORT_NAME_RE = re.compile(r"^aps_backup_\d{8}_\d{6}_manual_import_[0-9a-f]{8}\.db$")
_DIRTY_ENV = ("APS_SHARED_DATA_ROOT", "APS_DB_PATH", "APS_LOG_DIR", "APS_BACKUP_DIR", "WERKZEUG_RUN_MAIN")
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class _StubServer:
    server_address = ("127.0.0.1", 5705)
    shutdown_count = 0

    def shutdown(self) -> None:
        self.shutdown_count += 1


def _set_env(root: Path, monkeypatch) -> Tuple[Path, Path, Path]:
    for key in _DIRTY_ENV:
        monkeypatch.delenv(key, raising=False)
    db, logs, bks = root / "db" / "aps.db", root / "logs", root / "backups"
    for k, v in (("APS_ENV", "production"), ("APS_DB_PATH", db), ("APS_LOG_DIR", logs), ("APS_BACKUP_DIR", bks)):
        monkeypatch.setenv(k, str(v))
    return db, logs, bks


def _backup_bytes(
    dest: Path, *, keep_days: Optional[int] = None, min_bytes: int = 0, schema_version: Optional[int] = None
) -> bytes:
    clone_schema_db(dest)
    with closing(sqlite3.connect(str(dest))) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
        with conn:
            if keep_days is not None:
                conn.executemany(
                    "INSERT OR REPLACE INTO SystemConfig(config_key, config_value) VALUES (?, ?)",
                    [("auto_backup_keep_days", str(keep_days)), ("auto_backup_enabled", "yes")],
                )
            if min_bytes > 0:
                rows = [("INFO", "backup_test", "pad", "x" * 16384) for _ in range((min_bytes // 16384) + 12)]
                conn.executemany("INSERT INTO OperationLogs(log_level, module, action, detail) VALUES (?,?,?,?)", rows)
            if schema_version is not None:
                conn.execute("UPDATE SchemaVersion SET version = ? WHERE id = 1", (schema_version,))
    raw = dest.read_bytes()
    assert len(raw) >= min_bytes
    return raw


def _http(
    base: str,
    method: str,
    path: str,
    *,
    json_body: Optional[Any] = None,
    raw_body: Optional[bytes] = None,
    headers: Optional[Mapping[str, str]] = None,
) -> Tuple[int, Dict[str, str], Any]:
    hdrs: Dict[str, str] = {"Accept": "application/json", **(headers or {})}
    data = json.dumps(json_body, ensure_ascii=False).encode("utf-8") if json_body is not None else raw_body
    if json_body is not None:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
    try:
        with _OPENER.open(req, timeout=15.0) as resp:
            st, rh, raw = int(resp.status), {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as err:
        st, rh, raw = int(err.code), {k.lower(): v for k, v in err.headers.items()}, err.read()
    try:
        return st, rh, json.loads(raw.decode("utf-8"))
    except ValueError:
        return st, rh, raw.decode("utf-8", "replace")


def _wait_health(
    base: str, *, proc: Optional[subprocess.Popen] = None, exclude: Optional[str] = None
) -> Dict[str, Any]:
    deadline, last = time.monotonic() + 25.0, None
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None and exclude is None:
            raise AssertionError(f"app.py 启动进程提前退出: rc={proc.returncode}")
        try:
            st, _, body = _http(base, "GET", "/system/health")
            if (
                st == 200
                and isinstance(body, dict)
                and body.get("status") == "ok"
                and body.get("instance_id") not in (None, "", exclude)
            ):
                return body
            last = (st, body)
        except (urllib.error.URLError, OSError) as exc:
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(0.15)
    raise AssertionError(f"等待 {base}/system/health 就绪超时，末次状态={last!r}")


def _pid_alive(pid: int) -> bool:
    if sys.platform == "linux":
        # 同端口接力的子进程由系统回收，已退出但未回收时信号 0 仍会成功。
        try:
            state = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b") ", 1)[1].split()[0]
        except FileNotFoundError:
            return False
        return state != b"Z"
    return launcher_processes.query_pid_state(pid, state_dir=None) is not False


class _ButtonParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.buttons: List[Dict[str, Optional[str]]] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag == "button":
            self.buttons.append(dict(attrs))


def _buttons(html: str) -> List[Dict[str, Optional[str]]]:
    parser = _ButtonParser()
    parser.feed(html)
    parser.close()
    return parser.buttons


def _stop_runtime(app_script: Path, log_dir: Path, env: Mapping[str, str], *, cwd: Path, timeout: float = 10.0) -> int:
    cmd = [sys.executable, "-B", str(app_script), "--runtime-stop", str(log_dir)]
    res = subprocess.run(
        cmd,
        cwd=str(cwd),
        env=dict(env),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
        check=False,
    )
    return res.returncode


def _kill_pid(pid: int) -> None:
    if pid <= 0 or pid == os.getpid() or not _pid_alive(pid):
        return
    steps = ((signal.SIGTERM, 2.0),) if sys.platform == "win32" else ((signal.SIGTERM, 2.0), (signal.SIGKILL, 1.0))
    for sig, wait_s in steps:
        try:
            os.kill(pid, sig)
        except OSError:
            return
        end = time.monotonic() + wait_s
        while time.monotonic() < end and _pid_alive(pid):
            time.sleep(0.05)


def test_backup_stream_import_admission_and_zero_temp_residue(tmp_path, monkeypatch):
    db_path, _, backup_dir = _set_env(tmp_path / "import_app", monkeypatch)
    app = factory.create_app_core()
    gate = app.extensions["workbench_request_lifecycle"]
    try:
        cli = app.test_client()
        limit = int(app.config["MAX_CONTENT_LENGTH"])
        assert limit < BACKUP_MAX_UPLOAD_BYTES
        valid = _backup_bytes(tmp_path / "valid.db", min_bytes=limit + 65536)
        old_ver = _backup_bytes(tmp_path / "old_ver.db", schema_version=CURRENT_SCHEMA_VERSION - 1)
        empty_db = tmp_path / "empty.db"
        with closing(sqlite3.connect(str(empty_db))) as conn:
            conn.execute("PRAGMA user_version = 1")
        empty_bytes = empty_db.read_bytes()
        wal_db = tmp_path / "non_aps_wal.db"
        with closing(sqlite3.connect(str(wal_db))) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            with conn:
                conn.execute("CREATE TABLE Notes(note TEXT)")
        wal_bytes = wal_db.read_bytes()
        with closing(sqlite3.connect(str(db_path))) as conn:
            logs_before = conn.execute("SELECT COUNT(*) FROM OperationLogs").fetchone()[0]

        hdr, oct_ct = {"X-APS-Import": "1"}, "application/octet-stream"
        ok = cli.post(BACKUP_IMPORT_PATH, data=valid, content_type=oct_ct, headers=hdr, buffered=True)
        assert ok.status_code == 200, ok.get_json()
        body = ok.get_json()
        assert set(body) == {"ok", "data", "meta"} and body["ok"] is True
        assert set(body["meta"]) == {"as_of"} and isinstance(body["meta"]["as_of"], str)
        assert set(body["data"]) == {"filename", "size_bytes"}
        fname = body["data"]["filename"]
        assert IMPORT_NAME_RE.match(fname) and body["data"]["size_bytes"] == len(valid)
        assert (backup_dir / fname).is_file() and (backup_dir / fname).stat().st_size == len(valid)
        assert [p.name for p in backup_dir.iterdir() if ".tmp" in p.name] == []

        listed = cli.get(f"{SYS}/backups?record_kind=backup_file", buffered=True)
        matched = [r for r in listed.get_json()["data"]["rows"] if r.get("filename") == fname]
        assert listed.status_code == 200 and len(matched) == 1
        assert matched[0]["record_kind"] == "backup_file" and matched[0]["type"] == "manual"
        with closing(sqlite3.connect(str(db_path))) as conn:
            assert conn.execute("SELECT COUNT(*) FROM OperationLogs").fetchone()[0] == logs_before + 1

        files_before = sorted(p.name for p in backup_dir.iterdir())
        for path, raw, ctype, headers, code in (
            (BACKUP_IMPORT_PATH, valid, oct_ct, {}, 403),
            (BACKUP_IMPORT_PATH + "?extra=1", valid, oct_ct, hdr, 400),
            (BACKUP_IMPORT_PATH, valid, "application/json", hdr, 400),
            (BACKUP_IMPORT_PATH, b"NOT_SQLITE_HEADER" * 20, oct_ct, hdr, 422),
            (BACKUP_IMPORT_PATH, b"SQLite format 3\x00" + b"\xff" * 4096, oct_ct, hdr, 422),
            (BACKUP_IMPORT_PATH, empty_bytes, oct_ct, hdr, 422),
            (BACKUP_IMPORT_PATH, wal_bytes, oct_ct, hdr, 422),
            (BACKUP_IMPORT_PATH, old_ver, oct_ct, hdr, 409),
        ):
            r = cli.post(path, data=raw, content_type=ctype, headers=headers, buffered=True)
            assert r.status_code == code, (path, ctype, r.status_code, r.get_json())

        ov_big = {"CONTENT_LENGTH": str(BACKUP_MAX_UPLOAD_BYTES + 1)}
        too_big = cli.post(
            BACKUP_IMPORT_PATH, data=b"", content_type=oct_ct, headers=hdr, buffered=True, environ_overrides=ov_big
        )
        assert too_big.status_code == 413 and too_big.get_json()["error"]["code"] == "file_too_large"
        ov_norm = {"CONTENT_LENGTH": str(limit + 1)}
        assert (
            cli.post(
                f"{SYS}/config/save",
                data=b"{}",
                content_type="application/json",
                buffered=True,
                environ_overrides=ov_norm,
            ).status_code
            == 413
        )
        assert sorted(p.name for p in backup_dir.iterdir()) == files_before
        assert [p.name for p in backup_dir.iterdir() if ".tmp" in p.name] == []
    finally:
        assert gate.shutdown(timeout=10)


def test_restore_host_restart_four_guards_csp_and_same_port_process_relay(tmp_path, monkeypatch):
    def _wrap(target_app, *, supported: bool) -> Tuple[Client, RuntimeHostStopTransport, _StubServer]:
        tr, stub = RuntimeHostStopTransport(target_app, restart_supported=supported), _StubServer()
        tr.server = cast(Any, stub)
        return Client(tr, Response), tr, stub

    def _restart(cli: Client, path=RESTART_PATH, method="POST", ctype="application/json", hdrs=None, peer="127.0.0.1"):
        headers = {"X-APS-Restart": "1"} if hdrs is None else hdrs
        body = b"{}" if method == "POST" else None
        return cli.open(
            path,
            method=method,
            data=body,
            content_type=ctype,
            headers=headers,
            buffered=True,
            environ_overrides={"REMOTE_ADDR": peer},
        )

    # Part A: 真 WSGI 四重门禁、冷恢复与 recovery.html CSP
    db_path, log_dir, backup_dir = _set_env(tmp_path / "guard_app", monkeypatch)
    lock_scope = str(tmp_path / "guard_lock")
    lock_payload = launcher_runtime_lock.acquire_runtime_lock(
        lock_scope,
        owner=launcher_paths.current_runtime_owner(),
        exe_path=launcher_processes.current_process_executable(),
        db_path=str(db_path),
    )
    runtime = gate = None
    try:
        app = factory.create_app_core()
        app.config["APS_RUNTIME_RESTART_SUPPORTED"] = True
        gate = app.extensions["workbench_request_lifecycle"]
        runtime = workbench_run_runtime.install_workbench_run_runtime(app, runtime_lock=lock_payload)
        workbench_system_restore.install_workbench_system_restore_host(app, runtime=runtime)

        wcli, tr, stub = _wrap(app, supported=True)
        assert _restart(wcli).status_code == 409 and stub.shutdown_count == 0
        assert wcli.post(f"{SYS}/backups/create", json={"input": {}}, buffered=True).status_code == 200
        ref = wcli.get(f"{SYS}/backups?record_kind=backup_file", buffered=True).get_json()["data"]["rows"][0][
            "backup_ref"
        ]
        rst = wcli.post(f"{SYS}/backups/restore", json={"input": {"backup_ref": ref}}, buffered=True)
        assert rst.status_code == 200 and rst.get_json()["data"]["host"]["state"] == "restart_required"

        h503 = wcli.get("/system/health", buffered=True)
        assert h503.status_code == 503 and h503.get_json()["host_state"] == "restart_required"
        rec = wcli.get("/workbench?view=dashboard", buffered=True)
        assert rec.status_code == 503 and "connect-src 'self'" in rec.headers.get("Content-Security-Policy", "")
        rec_btns = [b for b in _buttons(rec.get_data(as_text=True)) if b.get("id") == "restart-host-btn"]
        assert len(rec_btns) == 1 and "disabled" not in rec_btns[0]

        for kw, code in (
            ({"peer": "192.0.2.9"}, 403),
            ({"hdrs": {}}, 403),
            ({"method": "GET"}, 400),
            ({"path": RESTART_PATH + "?x=1"}, 400),
            ({"ctype": "text/plain"}, 400),
        ):
            assert _restart(wcli, **kw).status_code == code
        assert stub.shutdown_count == 0 and tr.restart_requested is False

        app.config["APS_RUNTIME_RESTART_SUPPORTED"] = False
        off_cli, _, _ = _wrap(app, supported=False)
        assert (
            off_cli.get(f"{SYS}/restore-host", buffered=True).get_json()["data"]["host"]["restart_supported"] is False
        )
        off_rec = off_cli.get("/workbench?view=dashboard", buffered=True)
        assert off_rec.status_code == 503
        assert not [b for b in _buttons(off_rec.get_data(as_text=True)) if b.get("id") == "restart-host-btn"]
        assert _restart(off_cli).status_code == 503

        cold_cfg = {"DATABASE_PATH": str(db_path), "BACKUP_DIR": str(backup_dir), "LOG_DIR": str(log_dir)}
        cold_check = cold_mod.StartupRestoreCheck(str(db_path), app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"], True, None)
        cold_cli, _, _ = _wrap(
            cold_mod.make_cold_system_restore_recovery_host(cold_cfg, logging.getLogger("cold"), check=cold_check),
            supported=True,
        )
        assert (
            cold_cli.get(f"{SYS}/restore-host", buffered=True).get_json()["data"]["host"]["restart_supported"] is False
        )
        cold_rec = cold_cli.get("/workbench?view=dashboard", buffered=True)
        assert cold_rec.status_code == 503
        assert not [b for b in _buttons(cold_rec.get_data(as_text=True)) if b.get("id") == "restart-host-btn"]
        assert _restart(cold_cli).status_code in (409, 503)
    finally:
        if runtime is not None:
            assert runtime.shutdown(timeout=15)
        if gate is not None:
            assert gate.shutdown(timeout=15)
        launcher_runtime_lock.release_runtime_lock(lock_scope, expected_payload=lock_payload)

    # Part B: 跨目录相对 --data-root + --sample-mode 真双进程同端口重启接力与停机零污染
    prog_dir = (tmp_path / "prog").resolve()
    caller_dir = (tmp_path / "caller").resolve()
    prog_dir.mkdir()
    caller_dir.mkdir()
    prog_app = prog_dir / "app.py"
    shutil.copy2(REPO_ROOT / "app.py", prog_app)
    shutil.copy2(REPO_ROOT / "schema.sql", prog_dir / "schema.sql")

    relay_root = caller_dir / "rel-data"
    relay_logs = relay_root / "logs"
    relay_db = relay_root / "db" / "aps.db"
    relay_db_lock = relay_root / "db" / "aps.db.lock"
    expected_db_path = os.path.normcase(str(relay_db.resolve()))
    marked = _backup_bytes(tmp_path / "marked_15.db", keep_days=15)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    base = f"http://127.0.0.1:{port}"
    env = {k: v for k, v in os.environ.items() if k not in _DIRTY_ENV}
    env.update(
        APS_ENV="production",
        APS_HOST="127.0.0.1",
        APS_PORT=str(port),
        PYTHONPATH=os.pathsep.join(part for part in (str(REPO_ROOT), env.get("PYTHONPATH", "")) if part),
        PYTHONUNBUFFERED="1",
        PYTHONDONTWRITEBYTECODE="1",
    )
    kw: Dict[str, Any] = {
        "cwd": str(caller_dir),
        "env": env,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    kw["creationflags" if os.name == "nt" else "start_new_session"] = (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else True
    )
    assert not (prog_dir / "logs").exists()
    proc1 = subprocess.Popen(
        [sys.executable, "-B", str(prog_app), "--data-root", "rel-data", "--sample-mode"],
        **kw,
    )
    pids: List[int] = [proc1.pid]
    try:
        h1 = _wait_health(base, proc=proc1)
        pid1, inst1 = int(h1["pid"]), str(h1["instance_id"])
        pids.append(pid1)
        assert h1["db_path"] == expected_db_path
        assert relay_db_lock.exists() and not (prog_dir / "rel-data").exists() and not (prog_dir / "logs").exists()
        st, _, cfg1 = _http(base, "GET", f"{SYS}/config")
        assert st == 200 and cfg1["data"]["values"]["auto_backup_keep_days"] != 15

        st, _, imp = _http(
            base,
            "POST",
            BACKUP_IMPORT_PATH,
            raw_body=marked,
            headers={"Content-Type": "application/octet-stream", "X-APS-Import": "1"},
        )
        assert st == 200, imp
        _, _, lst = _http(base, "GET", f"{SYS}/backups?record_kind=backup_file")
        imp_ref = next(r["backup_ref"] for r in lst["data"]["rows"] if r.get("filename") == imp["data"]["filename"])
        st, _, rst = _http(base, "POST", f"{SYS}/backups/restore", json_body={"input": {"backup_ref": imp_ref}})
        assert st == 200 and rst["data"]["host"]["state"] == "restart_required", rst

        st, rh, rel = _http(base, "POST", RESTART_PATH, json_body={}, headers={"X-APS-Restart": "1"})
        assert st == 202 and rh.get("connection", "").lower() == "close", (st, rh, rel)
        assert rel["ok"] is True and rel["data"]["restarting"] is True and rel["data"]["previous_instance_id"] == inst1

        h2 = _wait_health(base, exclude=inst1)
        pid2, inst2 = int(h2["pid"]), str(h2["instance_id"])
        pids.append(pid2)
        assert pid2 != pid1 and inst2 != inst1 and proc1.wait(timeout=10) == 0
        assert h2["db_path"] == expected_db_path and not (prog_dir / "rel-data").exists()

        st, _, cfg2 = _http(base, "GET", f"{SYS}/config")
        assert st == 200 and cfg2["data"]["values"]["auto_backup_keep_days"] == 15
        runtime_contract = json.loads((relay_logs / "aps_runtime.json").read_text(encoding="utf-8"))
        assert runtime_contract["sample_mode"] is True and runtime_contract["instance_id"] == inst2
        assert list((relay_root / "backups").glob("*_exit.db")) == []

        assert _stop_runtime(prog_app, relay_logs, env, cwd=caller_dir) == 0
        end = time.monotonic() + 10.0
        while time.monotonic() < end and _pid_alive(pid2):
            time.sleep(0.05)
        assert not _pid_alive(pid2) and not relay_db_lock.exists() and list(relay_logs.glob("*.lock")) == []
        assert not (prog_dir / "logs").exists()
    finally:
        if relay_logs.is_dir():
            try:
                _stop_runtime(prog_app, relay_logs, env, cwd=caller_dir, timeout=8.0)
            except subprocess.TimeoutExpired:
                pass
        for pid in pids:
            _kill_pid(pid)
