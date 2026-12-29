"""运行时与便携交付硬核契约：Win7 PE <= 6.1、SQLite JSON1 准入、同库排他锁、WAL 安全快照打包、无代理直连。"""

from __future__ import annotations

import csv
import json
import logging
import os
import sqlite3
import struct
import sys
import threading
import urllib.request
import zipfile
from contextlib import closing
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import List

import pytest
from flask import Flask

import app as app_mod
import validate_dist_exe
import web.bootstrap.entrypoint as entrypoint_mod
import web.bootstrap.launcher_contracts as contracts_mod
import web.bootstrap.launcher_runtime_lock as lock_mod
from core.infrastructure import database as database_mod
from core.infrastructure import sqlite_udf
from core.infrastructure.backup import BackupManager, admit_backup
from core.infrastructure.database import get_connection
from core.infrastructure.kernel_session import PORTABLE_SOLVER_REL_PATH, solver_binary_path
from core.infrastructure.migration_state import CURRENT_SCHEMA_VERSION
from core.infrastructure.sqlite_integrity import BackupIntegrityError
from scripts import portable_delivery, portable_release
from scripts.check_win7_build import REPO_ROOT, sqlite_runtime_errors
from scripts.prepare_win7_offline import SQLITE_PTH_LINE, load_manifest, stage_sqlite
from tests._support.sqlite_connection import ensure_schema, open_readonly_immutable
from tests._support.workbench_web_contract import boot_payload
from web.bootstrap import launcher_cleanup_result as cleanup_mod
from web.bootstrap.entrypoint import EntryPointDeps
from web.bootstrap.factory import create_app_core
from web.bootstrap.launcher_health import probe_runtime_health_result
from web.bootstrap.launcher_lock_result import read_runtime_lock_result_from_state_dir
from web.bootstrap.launcher_paths import db_scope_lock_path, resolve_runtime_db_path, runtime_lock_path
from web.bootstrap.launcher_processes import current_process_executable
from web.bootstrap.launcher_stop import _request_runtime_shutdown
from web.bootstrap.runtime_server import create_runtime_server
from web.bootstrap.workbench_run_runtime import install_workbench_run_runtime
from web.sample_suite.sample_http import SampleClient

_OWNER = "LOCALBOX\\tester"


# ---------------------------------------------------------------------------
# 1. Win7 PE <= 6.1 校验与冻结态内核定位
# ---------------------------------------------------------------------------


def _build_win7_x64_pe(
    *,
    machine: int = 0x8664,
    os_ver: tuple = (6, 1),
    subsystem_ver: tuple = (6, 1),
    subsystem: int = 3,
) -> bytes:
    """构造最小合法 Win7 x64 控制台 PE 头（供 validate_dist_exe PE 校验测试）。"""
    pe_offset = 0x80
    buf = bytearray(pe_offset + 24 + 96)
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, pe_offset)
    buf[pe_offset : pe_offset + 4] = b"PE\0\0"
    struct.pack_into("<H", buf, pe_offset + 4, machine)
    opt = pe_offset + 24
    struct.pack_into("<H", buf, opt, 0x20B)  # PE32+
    struct.pack_into("<HH", buf, opt + 40, os_ver[0], os_ver[1])
    struct.pack_into("<HH", buf, opt + 48, subsystem_ver[0], subsystem_ver[1])
    struct.pack_into("<H", buf, opt + 68, subsystem)
    return bytes(buf)


def _write_valid_static_fixture(root: Path) -> None:
    """写入小体积合法工作台静态闭包（含 manifest、脚本/样式/许可与 CSS 字体引用），不干扰分卷上限夹具。"""
    manifest = {
        "schema_version": 1,
        "target": "chrome109",
        "entry": "wb-fixture",
        "styles": ["workbench/app/workbench.css"],
        "scripts": ["workbench/vendor/react-18.3.1.production.min.js", "workbench/app/main.js"],
        "theme_script": "workbench/app/theme.js",
        "notices": ["workbench/vendor/react.LICENSE"],
    }
    files = {
        "static/workbench/asset-manifest.json": json.dumps(manifest).encode("utf-8"),
        "static/workbench/app/workbench.css": b'@font-face { src: url("assets/font.ttf"); }\nbody { margin: 0; }\n',
        "static/workbench/app/assets/font.ttf": b"ttf-fixture",
        "static/workbench/vendor/react-18.3.1.production.min.js": b"/* react */",
        "static/workbench/app/main.js": b"var v=1;",
        "static/workbench/app/theme.js": b"/* theme */",
        "static/workbench/vendor/react.LICENSE": b"MIT",
    }
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)


def test_win7_pe_header_validation_and_frozen_solver_location(tmp_path: Path, monkeypatch) -> None:
    _write_valid_static_fixture(tmp_path)

    solver = tmp_path.joinpath(*PORTABLE_SOLVER_REL_PATH.split("/"))
    solver.parent.mkdir(parents=True, exist_ok=True)
    solver.write_bytes(_build_win7_x64_pe())
    closure = validate_dist_exe._assert_static_bundled(str(tmp_path))
    assert "workbench/app/assets/font.ttf" in closure.css_assets
    assert closure.expected_page_assets == (
        ("script", "/static/workbench/app/theme.js"),
        ("style", "/static/workbench/app/workbench.css"),
        ("script", "/static/workbench/vendor/react-18.3.1.production.min.js"),
        ("script", "/static/workbench/app/main.js"),
    )

    # 静态闭包任一文件为空（包括 React 脚本或 CSS 引用的字体）必须被验收与打包双双拒绝。
    for rel in ("static/workbench/vendor/react-18.3.1.production.min.js", "static/workbench/app/assets/font.ttf"):
        target = tmp_path / rel
        original = target.read_bytes()
        target.write_bytes(b"")
        try:
            with pytest.raises(RuntimeError, match="static 静态闭包校验失败"):
                validate_dist_exe._assert_static_bundled(str(tmp_path))
            with pytest.raises(ValueError, match="Empty|empty"):
                portable_release.admit_workbench_static_assets(tmp_path)
        finally:
            target.write_bytes(original)

    prefix = "计算内核不能在 Win7 x64 上运行：" + PORTABLE_SOLVER_REL_PATH + "："
    suffix = "。请用 Win7 兼容 Go 1.27 工具链按 GOOS=windows GOARCH=amd64 重新运行 build_win7_onedir.bat。"
    for binary, problem in (
        (_build_win7_x64_pe(machine=0xAA64), "Machine=0xaa64，应为 0x8664（x64）"),
        (_build_win7_x64_pe(os_ver=(6, 2)), "操作系统版本 6.2 高于 6.1（Win7）"),
        (_build_win7_x64_pe(subsystem_ver=(10, 0)), "子系统版本 10.0 高于 6.1（Win7）"),
        (_build_win7_x64_pe(subsystem=2), "Subsystem=2，应为 3（控制台）"),
    ):
        solver.write_bytes(binary)
        with pytest.raises(RuntimeError) as excinfo:
            validate_dist_exe._assert_solver_bundled(str(tmp_path))
        assert str(excinfo.value) == prefix + problem + suffix

    solver.write_bytes(b"NOT_A_PE_FILE" * 16)
    with pytest.raises(RuntimeError, match="不是 PE 可执行文件"):
        validate_dist_exe._assert_solver_bundled(str(tmp_path))

    for remove in (False, True):
        solver.write_bytes(b"")
        if remove:
            solver.unlink()
        with pytest.raises(RuntimeError, match="离线包缺少计算内核或为空文件"):
            validate_dist_exe._assert_static_bundled(str(tmp_path))

    # 冻结态运行时定位内核路径，且缺内核时 prepare_portable_directory 必须拒包。
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "排产系统.exe"))
    assert Path(solver_binary_path()) == tmp_path.resolve().joinpath(*PORTABLE_SOLVER_REL_PATH.split("/"))

    pkg = tmp_path / "pkg"
    _write_valid_static_fixture(pkg)
    schema_bytes = (REPO_ROOT / "schema.sql").read_bytes()
    for name in portable_release.ONEDIR_REQUIRED_FILES:
        if name == PORTABLE_SOLVER_REL_PATH:
            continue
        target = pkg / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(schema_bytes if name == "schema.sql" else b"payload")
    with pytest.raises(ValueError, match="Missing or empty portable payload: " + PORTABLE_SOLVER_REL_PATH):
        portable_release.prepare_portable_directory(pkg)

    # 运行时身份契约强核：PID、非空 instance_id、db_path 与 owner 任一不匹配均拒绝。
    db_abs = validate_dist_exe._normalize_db_path(str(tmp_path / "db" / "aps.db"))
    contract = validate_dist_exe.RuntimeContractSnapshot(
        host="127.0.0.1",
        port=6322,
        db_path=db_abs,
        pid=4321,
        instance_id="inst-a",
        owner=_OWNER,
        shutdown_token="tok",
        shutdown_path="/system/runtime/shutdown",
    )
    good_health = {
        "app": "aps",
        "status": "ok",
        "contract_version": 1,
        "pid": 4321,
        "instance_id": "inst-a",
        "db_path": db_abs,
        "owner": _OWNER,
    }
    validate_dist_exe._assert_runtime_identity(
        contract, good_health, expected_pid=4321, expected_db_path=db_abs, expected_owner=_OWNER
    )
    with pytest.raises(RuntimeError, match="instance_id 不一致"):
        validate_dist_exe._assert_runtime_identity(
            contract,
            {**good_health, "instance_id": "inst-b"},
            expected_pid=4321,
            expected_db_path=db_abs,
            expected_owner=_OWNER,
        )
    with pytest.raises(RuntimeError, match="PID 身份不一致"):
        validate_dist_exe._assert_runtime_identity(
            contract,
            {**good_health, "pid": 9999},
            expected_pid=4321,
            expected_db_path=db_abs,
            expected_owner=_OWNER,
        )


# ---------------------------------------------------------------------------
# 2. SQLite JSON1 准入与离线构建 DLL 装配
# ---------------------------------------------------------------------------


class _MissingJson1Connection:
    def execute(self, _sql):
        raise sqlite3.OperationalError("no such table: json_each")

    def close(self) -> None:
        pass


def test_sqlite_json1_runtime_admission_and_offline_staging(tmp_path: Path, monkeypatch) -> None:
    sqlite_udf.ensure_sqlite_runtime.cache_clear()
    try:
        # 1) 正常连接仅探测一次 JSON1 并缓存。
        real_connect = sqlite3.connect
        probes: List[str] = []

        def _counting_connect(target, *args, **kwargs):
            if target == ":memory:":
                probes.append(target)
            return real_connect(target, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(sqlite3, "connect", _counting_connect)
            for _ in range(2):
                get_connection(str(tmp_path / "probed-once.db")).close()
        assert probes == [":memory:"]

        # 2) 缺 JSON1 时：ensure_sqlite_runtime / get_connection / open_readonly_immutable / preflight 均拒绝，
        # 且建库前阻断（不创建空库）、失败不缓存。
        sqlite_udf.ensure_sqlite_runtime.cache_clear()
        with monkeypatch.context() as mp:
            mp.setattr(sqlite3, "connect", lambda *_a, **_k: _MissingJson1Connection())
            db_file = tmp_path / "no-json1" / "aps.db"
            db_file.parent.mkdir()
            for _ in range(2):
                with pytest.raises(RuntimeError, match="JSON1"):
                    get_connection(str(db_file))
            assert not db_file.exists()

            archive = tmp_path / "archive.db"
            archive.write_bytes(b"")
            with pytest.raises(RuntimeError, match="JSON1"):
                with open_readonly_immutable(str(archive)):
                    pass
            errors = sqlite_runtime_errors(REPO_ROOT)
            assert len(errors) == 1 and "JSON1" in errors[0]
    finally:
        sqlite_udf.ensure_sqlite_runtime.cache_clear()

    # 3) 离线 JSON1 SQLite DLL 装配进隔离构建 venv，且拒绝大小不匹配或指向基础解释器。
    entries = [e for e in load_manifest() if e["name"] == "SQLite DLL"]
    assert len(entries) == 1 and entries[0]["version"] == "3.35.5"
    offline = tmp_path / "offline"
    zip_path = offline / "tools" / "sqlite-dll-win64-x64-3350500.zip"
    zip_path.parent.mkdir(parents=True)
    with zipfile.ZipFile(str(zip_path), "w") as zf:
        zf.writestr("sqlite3.dll", b"MZ-json1-sqlite")
    base = tmp_path / "base-py38"
    (base / "DLLs").mkdir(parents=True)
    (base / "DLLs" / "_sqlite3.pyd").write_bytes(b"MZ-base-pyd")
    venv = tmp_path / "build-venv"
    (venv / "Lib" / "site-packages").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text(f"home = {base}\ninclude-system-site-packages = false\n", encoding="utf-8")
    entry = dict(entries[0], size=zip_path.stat().st_size)

    with pytest.raises(ValueError, match="Size mismatch"):
        stage_sqlite(offline, venv, [dict(entry, size=entry["size"] + 1)])
    assert not (venv / "DLLs").exists()

    stage_sqlite(offline, venv, [entry])
    assert (venv / "DLLs" / "sqlite3.dll").read_bytes() == b"MZ-json1-sqlite"
    assert (venv / "DLLs" / "_sqlite3.pyd").read_bytes() == b"MZ-base-pyd"
    assert (venv / "Lib" / "site-packages" / "_win7_sqlite.pth").read_bytes() == SQLITE_PTH_LINE.encode("ascii")


# ---------------------------------------------------------------------------
# 3. 同库排他锁与启动版本准入
# ---------------------------------------------------------------------------


def _acquire(runtime_dir: Path, log_dir: Path, db: Path) -> dict:
    return lock_mod.acquire_runtime_lock(
        str(runtime_dir),
        str(log_dir),
        owner=_OWNER,
        exe_path=current_process_executable(),
        db_path=str(db),
    )


def _make_lock_deps(tmp_path: Path, events: List[str], *, prelaunch_log_dir: Path) -> EntryPointDeps:
    def _create_host(_base_dir: str, *, sample_mode: bool = False) -> Flask:
        events.append("create_app")
        app = Flask("db-scope-lock-test")
        app.config["LOG_DIR"] = str(prelaunch_log_dir)
        return app

    class _StubServer:
        server_address = ("127.0.0.1", 6322)
        host_stop_transport = SimpleNamespace(restart_requested=False)

        def shutdown(self) -> None:
            pass

        def server_close(self) -> None:
            pass

    return EntryPointDeps(
        create_host=_create_host,
        clear_launch_error=contracts_mod.clear_launch_error,
        current_runtime_owner=lambda: _OWNER,
        resolve_prelaunch_log_dir=lambda _rd: str(prelaunch_log_dir),
        acquire_runtime_lock=lock_mod.acquire_runtime_lock,
        release_runtime_lock=lock_mod.release_runtime_lock,
        delete_runtime_contract_files=cleanup_mod.delete_runtime_contract_files_result,
        write_runtime_contract_file=lambda *a, **k: {"path": "", "payload": {}},
        pick_bind_host=lambda raw_host, logger=None: "127.0.0.1",
        stop_runtime_from_dir=lambda _rd, stop_aps_chrome=False: 0,
        serve_runtime_app=lambda *, server: events.append("serve"),
        should_use_runtime_reloader=lambda _debug: False,
        should_own_runtime_resources=lambda _debug: True,
        install_run_runtime=install_workbench_run_runtime,
        resolve_startup_debug_flag=lambda: False,
        resolve_runtime_db_path=resolve_runtime_db_path,
        prepare_runtime_server=lambda _app, _host, _port, *, restart_supported=False: _StubServer(),
    )


def test_same_db_exclusive_lock_blocks_second_instance_and_invalid_pid_fails_closed(
    tmp_path: Path, monkeypatch
) -> None:
    db = tmp_path / "shared" / "db" / "aps.db"
    logs1 = tmp_path / "inst1-logs"
    logs2 = tmp_path / "inst2-logs"
    db_lock = Path(db_scope_lock_path(str(db)))

    # 1) 分叉锁目录 + 同 DB：第二实例被 db-scope 锁拒启并回滚自身壳锁。
    first = _acquire(tmp_path / "inst1", logs1, db)
    assert (logs1 / "aps_runtime.lock").exists() and db_lock.exists()
    with pytest.raises(lock_mod.RuntimeLockError, match="数据库"):
        _acquire(tmp_path / "inst2", logs2, db)
    assert not (logs2 / "aps_runtime.lock").exists()
    assert f"pid={os.getpid()}" in db_lock.read_text(encoding="utf-8")

    # 2) app_main 入口级拒启：在 create_app 前返回 12，且不污染同目录胜者错误文件。
    monkeypatch.setenv("APS_DB_PATH", str(db))
    inst2_dir = tmp_path / "inst2"
    inst2_dir.mkdir(exist_ok=True)
    events: List[str] = []
    deps = _make_lock_deps(tmp_path, events, prelaunch_log_dir=tmp_path / "inst2-prelaunch")
    assert entrypoint_mod.app_main(anchor_file=str(inst2_dir / "app.py"), argv=[], deps=deps) == 12
    assert "create_app" not in events and not (inst2_dir / "logs" / "aps_runtime.lock").exists()

    # 同壳同实例冲突返回 13；不同账户返回 12；均不覆盖胜者错误诊断。
    inst1_dir = tmp_path / "inst1"
    inst1_logs = inst1_dir / "logs"
    lock_mod.release_runtime_lock(str(logs1), expected_payload=first)
    assert not (logs1 / "aps_runtime.lock").exists() and not db_lock.exists()

    winner = _acquire(inst1_dir, inst1_logs, db)
    err_file = inst1_logs / "aps_launch_error.txt"
    err_file.write_text("winner diagnostic", encoding="utf-8")
    try:
        deps_same = _make_lock_deps(tmp_path, events, prelaunch_log_dir=inst1_logs)
        assert entrypoint_mod.app_main(anchor_file=str(inst1_dir / "app.py"), argv=[], deps=deps_same) == 13
        deps_other = replace(deps_same, current_runtime_owner=lambda: "other-account")
        assert entrypoint_mod.app_main(anchor_file=str(inst1_dir / "app.py"), argv=[], deps=deps_other) == 12
        assert err_file.read_text(encoding="utf-8") == "winner diagnostic"
        assert "create_app" not in events
    finally:
        lock_mod.release_runtime_lock(str(inst1_logs), expected_payload=winner)

    # 3) 畸形或超 DWORD 的锁 PID 必须 fail-closed 且绝不删除原锁文件。
    bad_logs = tmp_path / "bad-logs"
    bad_logs.mkdir()
    shell_lock = bad_logs / "aps_runtime.lock"
    for bad_pid in ("4294967296", "１２３４", "0"):
        raw = f"pid={bad_pid}\nowner={_OWNER}\nexe_path={sys.executable}\nstarted_at=2026-01-01T00:00:00Z\ndb_path={db}\n".encode()
        shell_lock.write_bytes(raw)
        parsed = read_runtime_lock_result_from_state_dir(str(bad_logs))
        assert parsed.status == "invalid" and parsed.reason == "invalid_pid"
        with pytest.raises(lock_mod.RuntimeLockError):
            _acquire(tmp_path / "bad-inst", bad_logs, db)
        assert shell_lock.read_bytes() == raw and not db_lock.exists()


@pytest.mark.parametrize("delta,keyword", [(-1, "低于当前程序支持版本"), (1, "高于当前程序支持版本")])
def test_app_main_rejects_incompatible_schema_version_and_releases_locks(
    tmp_path: Path, monkeypatch, delta: int, keyword: str
) -> None:
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    anchor = runtime_dir / "app.py"
    anchor.write_text("# anchor\n", encoding="utf-8")
    db_path = runtime_dir / "aps.db"
    log_dir = runtime_dir / "logs"
    ensure_schema(str(db_path), logging.getLogger(__name__))
    with closing(database_mod.get_connection(str(db_path))) as conn, conn:
        conn.execute("UPDATE SchemaVersion SET version = ? WHERE id = 1", (CURRENT_SCHEMA_VERSION + delta,))
        conn.execute("DROP TABLE WorkCalendar")

    monkeypatch.setenv("APS_ENV", "production")
    monkeypatch.setenv("SECRET_KEY", "launcher-version-check-key")
    monkeypatch.setenv("APS_DB_PATH", str(db_path))
    monkeypatch.setenv("APS_LOG_DIR", str(log_dir))
    monkeypatch.setenv("APS_BACKUP_DIR", str(runtime_dir / "backups"))

    assert entrypoint_mod.app_main(anchor_file=str(anchor), argv=[]) == 14
    assert keyword in (log_dir / "aps_launch_error.txt").read_text(encoding="utf-8")
    assert not Path(runtime_lock_path(str(log_dir))).exists()
    assert not Path(db_scope_lock_path(str(db_path))).exists()


# ---------------------------------------------------------------------------
# 4. WAL 安全快照打包与交付准入
# ---------------------------------------------------------------------------


def _fixture_portable_payload(tmp_path: Path) -> Path:
    payload = tmp_path / "APS_Portable"
    _write_valid_static_fixture(payload)
    schema_bytes = (REPO_ROOT / "schema.sql").read_bytes()
    for name in portable_release.REQUIRED_FILES:
        target = payload / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(schema_bytes if name == "schema.sql" else b"offline delivery fixture")
    (payload / portable_release.LAUNCHER).write_bytes(b"@echo off\r\nexit /b 0\r\n")
    (payload / portable_release.MARKER).write_bytes(b"APS portable directory\n")
    (payload / portable_release.README).write_bytes(b"\xef\xbb\xbfportable readme\r\n")
    (payload / portable_release.ACCEPTANCE).write_bytes(b"\xef\xbb\xbfwin7 acceptance\r\n")
    return payload


def _fixture_sevenzip_dir(tmp_path: Path) -> Path:
    sevenzip = tmp_path / "7zip"
    (sevenzip / "x64").mkdir(parents=True)
    (sevenzip / "x64" / "7za.exe").write_bytes(b"MZ" + b"\x00" * 126)
    (sevenzip / "License.txt").write_bytes(b"LGPL 7-Zip fixture license\n")
    (sevenzip / "readme.txt").write_bytes(b"7-Zip fixture readme\n")
    return sevenzip


def test_portable_delivery_streaming_split_exact_framing_and_admission(tmp_path: Path) -> None:
    payload = _fixture_portable_payload(tmp_path)
    (payload / "empty-placeholder.txt").write_bytes(b"")
    for idx in range(3):
        (payload / f"blob-{idx}.bin").write_bytes(os.urandom(8192))
    archive_zip = tmp_path / "APS_Portable_Win7_x64.zip"
    portable_release.write_portable_archive(payload, archive_zip)
    archive_bytes = archive_zip.read_bytes()
    sevenzip_dir = _fixture_sevenzip_dir(tmp_path)

    # 1) 验证非 ZIP64 ZIP_STORED 帧长公式 0 字节误差。
    framing_entries = [
        ("README.txt", b"hello\r\n"),
        ("tools/7za.exe", b"MZ" + b"x" * 64),
        ("payload/APS_Portable.zip.001", b"chunk-bytes"),
    ]
    framing_zip = tmp_path / "framing-check.zip"
    with zipfile.ZipFile(str(framing_zip), "x", compression=zipfile.ZIP_STORED, allowZip64=False) as zf:
        for arcname, raw in framing_entries:
            zf.writestr(arcname, raw)
    expected_framing = portable_delivery.zip_stored_framing_bytes([name for name, _ in framing_entries])
    assert framing_zip.stat().st_size == sum(len(raw) for _, raw in framing_entries) + expected_framing

    # 2) 小上限流式切出 >= 2 卷：每卷严格小于上限、testzip() 通过、首卷含引导件与 .001、
    # 按 parts.csv 拼接的全部 payload/APS_Portable.zip.00k 与原单源 archive_zip 逐字节完全一致。
    max_bytes = 60_000
    out_dir = tmp_path / "streaming-delivery"
    checks = portable_delivery.write_portable_delivery(archive_zip, sevenzip_dir, out_dir, maximum_bytes=max_bytes)
    assert len(checks) >= 2
    part_paths = [out_dir / item["Path"] for item in checks]
    for part_path in part_paths:
        assert part_path.is_file()
        assert part_path.stat().st_size < max_bytes
        with zipfile.ZipFile(str(part_path)) as zf:
            assert zf.testzip() is None

    with zipfile.ZipFile(str(part_paths[0])) as first_zip:
        first_names = set(first_zip.namelist())
        assert {
            "Install.cmd",
            "Install.ps1",
            "Start.cmd",
            "Start.ps1",
            "SampleOn.cmd",
            "SampleOff.cmd",
            "files.csv",
            "parts.csv",
            "support.csv",
            "README.txt",
            "tools/7za.exe",
            "payload/APS_Portable.zip.001",
        }.issubset(first_names)
        parts_rows = list(csv.DictReader(first_zip.read("parts.csv").decode("utf-8-sig").splitlines()))
    assert len(parts_rows) == len(part_paths) >= 2

    reassembled = bytearray()
    for index, row in enumerate(parts_rows):
        rel = row["Path"]
        expected_part_bytes = int(row["Bytes"])
        zip_path = part_paths[0] if index == 0 else out_dir / row["Zip"]
        with zipfile.ZipFile(str(zip_path)) as zf:
            chunk = zf.read(rel)
        assert len(chunk) == expected_part_bytes
        reassembled.extend(chunk)
    assert bytes(reassembled) == archive_bytes

    # 3) 准入拦截：非法 Win32 包名 CON.v1、含 user-data 脏目录载荷与脏归档均拒绝且不留输出目录。
    bad_name_out = tmp_path / "bad-name"
    with pytest.raises(ValueError, match="single ASCII Win32 filename prefix"):
        portable_delivery.write_portable_delivery(archive_zip, sevenzip_dir, bad_name_out, name="CON.v1")
    assert not bad_name_out.exists()

    (payload / "user-data").mkdir()
    try:
        with pytest.raises(ValueError, match="runtime/user data"):
            portable_release.write_portable_archive(payload, tmp_path / "dirty-payload.zip")
    finally:
        (payload / "user-data").rmdir()
    assert not (tmp_path / "dirty-payload.zip").exists()

    dirty_archive = tmp_path / "dirty-archive.zip"
    with zipfile.ZipFile(str(archive_zip)) as src_zf, zipfile.ZipFile(
        str(dirty_archive), "w", compression=zipfile.ZIP_DEFLATED
    ) as dst_zf:
        for info in src_zf.infolist():
            dst_zf.writestr(info, src_zf.read(info.filename))
        dst_zf.writestr("APS_Portable/user-data/db/aps.db", b"dirty")
    bad_userdata_out = tmp_path / "bad-userdata"
    with pytest.raises(ValueError, match="runtime/user data"):
        portable_delivery.write_portable_delivery(dirty_archive, sevenzip_dir, bad_userdata_out)
    assert not bad_userdata_out.exists()


def test_backup_manager_captures_consistent_wal_snapshot_and_admit_backup_rejects_empty(tmp_path: Path) -> None:
    db = tmp_path / "business" / "aps.db"
    db.parent.mkdir()
    ensure_schema(str(db), logging.getLogger(__name__))

    # 活跃 WAL 连接写入未 checkpoint 记录：BackupManager.backup 产出必须是无 WAL 头的完整快照且可读出该记录。
    writer = get_connection(str(db))
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("INSERT INTO SystemConfig(config_key, config_value) VALUES ('wal_snapshot_marker', 'in_wal')")
        writer.commit()
        assert db.read_bytes()[18:20] == b"\x02\x02"
        assert (db.parent / "aps.db-wal").stat().st_size > 0
        manager = BackupManager(str(db), str(tmp_path / "backups"), logger=logging.getLogger(__name__))
        backup_path = Path(manager.backup("manual"))
    finally:
        writer.close()

    assert backup_path.is_file()
    assert backup_path.read_bytes()[18:20] == b"\x01\x01"
    with closing(admit_backup(str(backup_path)).connection) as conn:
        assert conn.execute("SELECT version FROM SchemaVersion").fetchall() == [(CURRENT_SCHEMA_VERSION,)]
        assert conn.execute(
            "SELECT config_value FROM SystemConfig WHERE config_key = 'wal_snapshot_marker'"
        ).fetchone() == ("in_wal",)

    empty_db = tmp_path / "empty.db"
    empty_db.write_bytes(b"")
    with pytest.raises(BackupIntegrityError, match="SchemaVersion=0"):
        admit_backup(str(empty_db))


# ---------------------------------------------------------------------------
# 5. 本机回环无代理直连与冷启冒烟
# ---------------------------------------------------------------------------


def test_local_http_clients_bypass_system_proxy_for_loopback(tmp_path: Path, monkeypatch) -> None:
    proxy_hits: List[tuple] = []
    app_hits: List[tuple] = []

    class _ProxyTrap(BaseHTTPRequestHandler):
        def do_GET(self):
            proxy_hits.append(("GET", self.path))
            self.send_response(502)
            self.end_headers()

        def do_POST(self):
            proxy_hits.append(("POST", self.path))
            self.send_response(502)
            self.end_headers()

        def log_message(self, *args):
            pass

    class _LocalApp(BaseHTTPRequestHandler):
        def _send(self, status: int, body: bytes, content_type: str = "application/json"):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            app_hits.append(("GET", self.path))
            if self.path == "/system/health":
                self._send(200, b'{"app":"aps","status":"ok","contract_version":1}')
            elif self.path == "/api/workbench/v1/ping":
                self._send(200, b'{"ok":true,"data":{"pong":true}}')
            elif self.path == "/static/workbench/app/main.js":
                self._send(200, b"console.log('ok');", "application/javascript")
            elif self.path == "/static/workbench/app/redirect.js":
                self.send_response(302)
                self.send_header("Location", "/static/workbench/app/main.js")
                self.end_headers()
            elif self.path == "/static/workbench/app/html-ct.js":
                self._send(200, b"/* disguised */", "text/html; charset=utf-8")
            elif self.path == "/static/workbench/app/html-body.js":
                self._send(200, b"<!doctype html><html><body>fallback</body></html>", "application/javascript")
            elif self.path == "/static/workbench/app/assets/good.ttf":
                self._send(200, b"\x00\x01\x00\x00ttf-ok", "font/ttf")
            elif self.path == "/static/workbench/app/assets/bad.ttf":
                self._send(200, b"not-a-ttf", "font/ttf")
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self):
            app_hits.append(("POST", self.path))
            if self.path == "/system/runtime/shutdown" and self.headers.get("X-APS-Shutdown-Token") == "tok-123":
                self._send(202, b'{"ok":true}')
            else:
                self._send(403, b'{"ok":false}')

        def log_message(self, *args):
            pass

    proxy_srv = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyTrap)
    app_srv = ThreadingHTTPServer(("127.0.0.1", 0), _LocalApp)
    t_proxy = threading.Thread(target=proxy_srv.serve_forever, daemon=True)
    t_app = threading.Thread(target=app_srv.serve_forever, daemon=True)
    t_proxy.start()
    t_app.start()
    try:
        trap = f"http://127.0.0.1:{proxy_srv.server_port}"
        for key in ("HTTP_PROXY", "http_proxy", "ALL_PROXY"):
            monkeypatch.setenv(key, trap)
        for key in ("NO_PROXY", "no_proxy"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setattr(urllib.request, "getproxies", lambda: {"http": trap, "all": trap})

        base = f"http://127.0.0.1:{app_srv.server_port}"
        assert probe_runtime_health_result(base, timeout_s=2.0).ok
        assert (
            _request_runtime_shutdown(
                {
                    "host": "127.0.0.1",
                    "port": app_srv.server_port,
                    "shutdown_token": "tok-123",
                    "runtime_dir": str(tmp_path),
                }
            )
            is True
        )
        assert SampleClient(base, timeout=2).get("/api/workbench/v1/ping") == {"pong": True}
        assert json.loads(validate_dist_exe._http_get_text(base + "/system/health", timeout=2.0))["status"] == "ok"
        assert (
            validate_dist_exe._http_get_bytes(base + "/static/workbench/app/main.js", timeout=2.0)
            == b"console.log('ok');"
        )
        assert (
            validate_dist_exe._http_get_bytes(base + "/static/workbench/app/assets/good.ttf", timeout=2.0)
            == b"\x00\x01\x00\x00ttf-ok"
        )
        with pytest.raises(RuntimeError, match="重定向"):
            validate_dist_exe._http_get_bytes(base + "/static/workbench/app/redirect.js", timeout=2.0)
        with pytest.raises(RuntimeError, match="HTML"):
            validate_dist_exe._http_get_bytes(base + "/static/workbench/app/html-ct.js", timeout=2.0)
        with pytest.raises(RuntimeError, match="HTML"):
            validate_dist_exe._http_get_bytes(base + "/static/workbench/app/html-body.js", timeout=2.0)
        with pytest.raises(RuntimeError, match="字体"):
            validate_dist_exe._http_get_bytes(base + "/static/workbench/app/assets/bad.ttf", timeout=2.0)
        assert validate_dist_exe._http_get_page(base + "/retired", timeout=2.0)[:2] == (404, "not found")
        assert proxy_hits == []
        assert {
            ("GET", "/system/health"),
            ("POST", "/system/runtime/shutdown"),
            ("GET", "/api/workbench/v1/ping"),
            ("GET", "/static/workbench/app/main.js"),
            ("GET", "/static/workbench/app/redirect.js"),
            ("GET", "/static/workbench/app/html-ct.js"),
            ("GET", "/static/workbench/app/html-body.js"),
            ("GET", "/static/workbench/app/assets/good.ttf"),
            ("GET", "/static/workbench/app/assets/bad.ttf"),
            ("GET", "/retired"),
        }.issubset(set(app_hits))
    finally:
        proxy_srv.shutdown()
        app_srv.shutdown()
        t_proxy.join(timeout=5)
        t_app.join(timeout=5)
        proxy_srv.server_close()
        app_srv.server_close()


def test_delivery_validator_reads_real_dashboard(app_client):
    with create_runtime_server(app_client.application, "127.0.0.1", 0) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            validate_dist_exe._assert_workbench_dashboard_api(f"http://127.0.0.1:{server.server_port}")
        finally:
            server.shutdown()
            thread.join()


def test_app_create_app_smoke(db_env, monkeypatch) -> None:
    monkeypatch.setenv("SECRET_KEY", "aps-smoke-app-key")
    assert not hasattr(app_mod, "app")
    assert callable(app_mod._entrypoint_module().app_main)
    client = create_app_core().test_client()
    root = client.get("/")
    assert root.status_code == 302 and root.headers["Location"] == "/workbench"
    boot = boot_payload(client.get(root.headers["Location"]))
    assert boot["view"] == "dashboard" and "dashboard" in boot["enabled_views"]
    assert client.get("/excel-demo/").status_code == 404
