"""便携运行使用本地目录，移动目录后业务数据仍可读取。"""

from __future__ import annotations

import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest
from flask import Flask

from core.infrastructure import runtime_paths
from core.services.workbench.facts.system_journal import system_journal_directory
from tests.workbench.wb_web_api_support import SystemTestAPI
from web.bootstrap import factory, launcher_paths
from web.bootstrap import launcher_stop as stop_mod
from web.bootstrap.workbench_system_restore_recovery import (
    RECOVERY,
    check_system_restore_startup,
    prepare_system_restore_startup,
)


@pytest.fixture
def portable_dir(tmp_path, monkeypatch):
    root = tmp_path / "便携 排产系统"
    root.mkdir()
    (root / "aps-portable.txt").write_text("portable\n", encoding="ascii")
    for name in (
        "APS_SHARED_DATA_ROOT",
        "APS_DB_PATH",
        "APS_LOG_DIR",
        "APS_BACKUP_DIR",
        "ProgramData",
        "LOCALAPPDATA",
    ):
        monkeypatch.setenv(name, str(tmp_path / "old installation" / name))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    return root


def test_portable_factory_and_lock_use_local_paths_under_any_account(portable_dir, monkeypatch):
    monkeypatch.setenv("USERNAME", "操作员")
    monkeypatch.setenv("USERDOMAIN", "工厂域")
    app = Flask("portable-path-contract")
    app.config.update(factory._runtime_path_config(base_dir=str(portable_dir)))
    data = portable_dir / "user-data"
    assert runtime_paths.resolve_runtime_paths(str(portable_dir)).data_root == str(data)
    assert app.config["DATABASE_PATH"] == str(data / "db" / "aps.db")
    assert launcher_paths.resolve_runtime_db_path(str(portable_dir)) == app.config["DATABASE_PATH"]
    assert app.config["LOG_DIR"] == str(data / "logs")
    assert launcher_paths.resolve_prelaunch_log_dir(str(portable_dir)) == app.config["LOG_DIR"]
    assert app.config["BACKUP_DIR"] == str(data / "backups")
    assert runtime_paths.resolve_runtime_paths(str(portable_dir)).chrome_profile_dir == str(data / "chrome109_profile")
    assert launcher_paths.default_chrome_profile_dir(str(portable_dir)) == str(data / "chrome109_profile")
    state_dir = launcher_paths.resolve_runtime_state_dir(str(portable_dir), app.config["LOG_DIR"])
    assert launcher_paths.runtime_lock_path(state_dir) == str(data / "logs" / "aps_runtime.lock")
    assert launcher_paths.db_scope_lock_path(app.config["DATABASE_PATH"]) == str(data / "db" / "aps.db.lock")
    assert not (portable_dir.parent / "old installation").exists()


def test_runtime_paths_cli_and_active_data_root_priority(portable_dir, tmp_path):
    explicit_root = tmp_path / "explicit-root"
    active_root = tmp_path / "sample-context" / "user-data"

    assert runtime_paths.extract_cli_data_root([]) == ""
    assert runtime_paths.extract_cli_data_root(["--sample-mode"]) == ""
    assert runtime_paths.extract_cli_data_root(["--data-root", str(explicit_root)]) == str(explicit_root)
    assert runtime_paths.extract_cli_data_root([f"--data-root={explicit_root}"]) == str(explicit_root)

    # 1) 显式 data_root 覆盖便携 aps-portable.txt 且屏蔽宿主脏 env，chrome_profile_dir 跟随 data_root。
    explicit_paths = runtime_paths.resolve_runtime_paths(str(portable_dir), data_root=str(explicit_root))
    assert explicit_paths.data_root == str(explicit_root.resolve())
    assert explicit_paths.database_path == str(explicit_root.resolve() / "db" / "aps.db")
    assert explicit_paths.log_dir == str(explicit_root.resolve() / "logs")
    assert explicit_paths.backup_dir == str(explicit_root.resolve() / "backups")
    assert explicit_paths.chrome_profile_dir == str(explicit_root.resolve() / "chrome109_profile")

    # 2) 进程级 _ACTIVE_DATA_ROOT 同样覆盖便携 aps-portable.txt 与宿主脏 env；显式参数仍高于 _ACTIVE_DATA_ROOT。
    runtime_paths.set_active_data_root(str(active_root))
    try:
        active_paths = runtime_paths.resolve_runtime_paths(str(portable_dir))
        assert active_paths.data_root == str(active_root.resolve())
        assert active_paths.database_path == str(active_root.resolve() / "db" / "aps.db")
        assert active_paths.log_dir == str(active_root.resolve() / "logs")
        assert active_paths.backup_dir == str(active_root.resolve() / "backups")
        assert active_paths.chrome_profile_dir == str(active_root.resolve() / "chrome109_profile")
        assert runtime_paths.resolve_runtime_paths(str(portable_dir), data_root=str(explicit_root)).data_root == str(
            explicit_root.resolve()
        )
    finally:
        runtime_paths.set_active_data_root(None)

    # 3) 复位后回退便携 <base_dir>/user-data，仍屏蔽宿主脏 env。
    portable_paths = runtime_paths.resolve_runtime_paths(str(portable_dir))
    assert portable_paths.data_root == str((portable_dir / "user-data").resolve())
    assert portable_paths.chrome_profile_dir == str((portable_dir / "user-data" / "chrome109_profile").resolve())
    assert not (portable_dir.parent / "old installation").exists()


def _portable_system_api(portable_dir):
    data = portable_dir / "user-data"
    data.mkdir()
    api = SystemTestAPI(data)
    database = data / "db" / "aps.db"
    database.parent.mkdir()
    api.database.rename(database)
    api.database = database
    api.journal_dir = Path(system_journal_directory(str(database)))
    api.journal_dir.mkdir()
    api.app.config.update(DATABASE_PATH=str(database), WORKBENCH_SYSTEM_JOURNAL_DIR=str(api.journal_dir))
    return api


@pytest.mark.parametrize("relocation", ["move", "upgrade"])
def test_moving_portable_directory_preserves_data_and_resolves_new_paths(portable_dir, relocation):
    api = _portable_system_api(portable_dir)
    original_db = api.database
    with closing(sqlite3.connect(str(original_db))) as conn, conn:
        conn.execute("CREATE TABLE preserved (value TEXT)")
        conn.execute("INSERT INTO preserved VALUES (?)", ("原有数据",))
    created = api.file_action("create")
    assert created.status_code == 200, created.get_json()
    assert created.get_json()["data"]["operation"]["state"] == "succeeded"
    scope = api.journal().readiness().database_scope
    saved_history = {path.name: path.read_bytes() for path in api.journal_dir.glob("*.json")}
    moved = portable_dir.with_name("移动后 排产系统")
    if relocation == "move":
        portable_dir.rename(moved)
    else:
        moved.mkdir()
        (moved / "aps-portable.txt").write_text("portable\n", encoding="ascii")
        shutil.copytree(portable_dir / "user-data", moved / "user-data")
    moved_db = launcher_paths.resolve_runtime_db_path(str(moved))
    assert moved_db == str(moved / "user-data" / "db" / "aps.db")
    app = Flask("moved-portable-startup")
    app.config.update(factory._runtime_path_config(base_dir=str(moved)))
    startup_check = check_system_restore_startup(app.config["DATABASE_PATH"], app.logger)
    assert prepare_system_restore_startup(app, startup_check=startup_check) is False
    assert RECOVERY not in app.extensions
    with closing(sqlite3.connect(moved_db)) as conn:
        assert conn.execute("SELECT value FROM preserved").fetchone() == ("原有数据",)
    api.database, api.backups = Path(moved_db), moved / "user-data" / "backups"
    api.journal_dir = Path(app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"])
    api.app.config.update(
        DATABASE_PATH=moved_db, BACKUP_DIR=str(api.backups), WORKBENCH_SYSTEM_JOURNAL_DIR=str(api.journal_dir)
    )
    moved_journal = api.journal()
    assert moved_journal.readiness().database_scope == scope
    assert {path.name: path.read_bytes() for path in api.journal_dir.glob("*.json")} == saved_history
    before_ref = created.get_json()["data"]["operation"]["job_ref"]
    after_move = api.file_action("create")
    assert after_move.status_code == 200, after_move.get_json()
    after_ref = after_move.get_json()["data"]["operation"]["job_ref"]
    seen = {}
    readiness = moved_journal.scan(on_record=lambda row: seen.__setitem__(row["job_ref"], row))
    assert readiness.database_scope == scope
    assert readiness.unfinished is None
    assert set(seen) == {before_ref, after_ref}
    assert all(row["state"] == "succeeded" and row["database_scope"] == scope for row in seen.values())
    assert portable_dir.exists() is (relocation == "upgrade")


def test_portable_directory_named_logs_resolves_stop_context_to_user_data_logs(tmp_path):
    portable_root = tmp_path / "logs"
    portable_root.mkdir()
    (portable_root / runtime_paths.PORTABLE_MARKER_FILE).write_text("portable\n", encoding="ascii")
    expected_state_dir = portable_root / "user-data" / "logs"

    assert launcher_paths.resolve_runtime_stop_context(str(portable_root)) == (
        str(portable_root),
        str(expected_state_dir),
    )
    assert launcher_paths.runtime_dir_from_state_dir(str(expected_state_dir)) == str(portable_root)

    plain_root = tmp_path / "plain"
    plain_user_data_logs = plain_root / "user-data" / "logs"
    assert launcher_paths.runtime_dir_from_state_dir(str(plain_user_data_logs)) == str(plain_root / "user-data")


def test_non_portable_stop_context_matches_entrypoint_lock_namespace(tmp_path, monkeypatch):
    app_dir = tmp_path / "non-portable"
    app_dir.mkdir()
    shared_root = tmp_path / "shared-data"
    custom_logs = tmp_path / "custom-logs"

    # 源码运行态（非 frozen）：壳锁固定落在 <base>/logs，与 entrypoint.py:185 同源，不随 APS_LOG_DIR 偏移。
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setenv("APS_SHARED_DATA_ROOT", str(shared_root))
    monkeypatch.setenv("APS_LOG_DIR", str(custom_logs))
    assert launcher_paths.resolve_runtime_stop_context(str(app_dir)) == (
        str(app_dir),
        str(app_dir / "logs"),
    )
    assert launcher_paths.resolve_runtime_stop_context(str(app_dir))[1] == launcher_paths.resolve_runtime_state_dir(
        str(app_dir), None
    )

    # 冻结运行态（frozen 裸 onedir）：与 resolve_prelaunch_log_dir 保持一致。
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delenv("APS_LOG_DIR", raising=False)
    assert launcher_paths.resolve_runtime_stop_context(str(app_dir)) == (
        str(app_dir),
        launcher_paths.resolve_prelaunch_log_dir(str(app_dir)),
    )
    assert launcher_paths.resolve_runtime_stop_context(str(app_dir))[1] == str(shared_root / "logs")

    monkeypatch.setenv("APS_LOG_DIR", str(custom_logs))
    assert launcher_paths.resolve_runtime_stop_context(str(app_dir)) == (
        str(app_dir),
        launcher_paths.resolve_prelaunch_log_dir(str(app_dir)),
    )
    assert launcher_paths.resolve_runtime_stop_context(str(app_dir))[1] == str(custom_logs)


def test_idle_portable_stop_returns_zero_and_preserves_diagnostic_files(portable_dir):
    logs = portable_dir / "user-data" / "logs"
    logs.mkdir(parents=True)
    launcher_log = logs / "launcher.log"
    launch_error = logs / "aps_launch_error.txt"
    launcher_log.write_text("[INFO] previous launch diagnostic\n", encoding="utf-8")
    launch_error.write_text("previous launch failed\n", encoding="utf-8")

    assert stop_mod.stop_runtime_from_dir(str(portable_dir)) == 0
    assert launcher_log.is_file()
    assert launcher_log.read_text(encoding="utf-8") == "[INFO] previous launch diagnostic\n"
    assert launch_error.is_file()
    assert launch_error.read_text(encoding="utf-8") == "previous launch failed\n"


def test_launcher_log_dual_anchor_ps_failure_level_and_same_second_stable_order(tmp_path):
    """真实 CRLF + 总长 5*65536+1 跨巡锚块边界的 PS 失败条目：核对级别、截断、精确偏移、无 \\r 残留与同秒倒排。"""
    import csv
    import io

    from core.models.workbench_system import filter_records, query_input
    from core.services.system.runtime_log_reader import (
        NO_ANCHOR_HEAD,
        TAIL_BLOCK_SIZE,
        TRUNCATION_MARKER,
        read_log_entries_tail,
    )
    from core.services.workbench.facts.system_reads import _runtime_rows
    from core.services.workbench.system.exports import logs_csv

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    launcher_log = log_dir / "launcher.log"

    head_lines = [
        "[2026-12-26 14:20:10.010] elapsed_ms=10 app_start_required=1",
        "2026-12-26 14:20:10 [INFO] APS: schema_begin pid=100",
        "2026-12-26 14:20:10 [WARNING] APS: slow startup",
        "[2026-12-26 14:20:10.900] elapsed_ms=900 launcher_complete",
    ]
    oversize_head = "[2026-12-26 14:20:10.999] elapsed_ms=999 app_spawn_failed=access denied"
    oversize_prefix = (oversize_head + "\r\n").encode()
    oversize_tail = b"ps-tail-end\r\n"
    oversize_target_len = 5 * TAIL_BLOCK_SIZE + 1
    filler_len = oversize_target_len - len(oversize_prefix) - len(oversize_tail)
    filler_unit = b"detail-line-0123456789abcdef\r\n"
    full_units, rem = divmod(filler_len, len(filler_unit))
    if rem >= 2:
        rem_bytes = (b"x" * (rem - 2)) + b"\r\n"
    elif rem == 1:
        full_units -= 1
        rem_bytes = b"x" * (len(filler_unit) - 1) + b"\r\n"
    else:
        rem_bytes = b""
    oversize_entry = oversize_prefix + (filler_unit * full_units) + rem_bytes + oversize_tail
    assert len(oversize_entry) == oversize_target_len

    raw_entries = [*(f"{line}\r\n".encode() for line in head_lines), oversize_entry]
    expected_offsets = []
    cursor = 0
    for chunk in raw_entries:
        expected_offsets.append(cursor)
        cursor += len(chunk)
    launcher_log.write_bytes(b"".join(raw_entries))

    entries = read_log_entries_tail(str(launcher_log), max_entries=10)
    assert [e["level"] for e in entries] == ["ERROR", "INFO", "WARNING", "INFO", "INFO"]
    assert [e["_origin"]["offset"] for e in entries] == list(reversed(expected_offsets))
    assert entries[0]["head"] == oversize_head
    assert TRUNCATION_MARKER in entries[0]["body"]
    assert entries[0]["body"].endswith("ps-tail-end")
    assert all("\r" not in e["head"] and "\r" not in e["body"] for e in entries)

    rows, state = _runtime_rows(str(log_dir), "launcher.log")
    assert state["state"] == "available" and state["boundary_unknown"] is False
    assert rows[0]["content_truncated"] is True
    assert all(row["time"] == "2026-12-26T14:20:10" for row in rows)
    filtered = filter_records(rows, query_input({}, "logs"))
    assert [row["summary"] for row in filtered] == [oversize_head, *reversed(head_lines)]
    assert all(not any(k.startswith("_") for k in row) for row in filtered)

    csv_text = logs_csv(filtered).decode("utf-8-sig")
    parsed_csv = list(csv.reader(io.StringIO(csv_text, newline="")))
    assert len(parsed_csv) == 1 + len(filtered)
    assert all("\r" not in cell for row in parsed_csv for cell in row)

    # 无锚点 CRLF 路径同样剥离 \r，不残留尾部回车。
    unanchored_log = log_dir / "unanchored.log"
    unanchored_log.write_bytes(b"plain line 1\r\nplain line 2\r\n")
    unanchored = read_log_entries_tail(str(unanchored_log), max_entries=5)
    assert len(unanchored) == 1
    assert unanchored[0]["head"] == NO_ANCHOR_HEAD
    assert unanchored[0]["body"] == "plain line 1\nplain line 2"
