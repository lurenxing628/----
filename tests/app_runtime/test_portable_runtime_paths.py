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
        "APS_EXCEL_TEMPLATE_DIR",
        "ProgramData",
        "LOCALAPPDATA",
    ):
        monkeypatch.setenv(name, str(tmp_path / "old installation" / name))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    return root


@pytest.mark.parametrize("domain", ["工厂域"])
def test_portable_factory_and_lock_use_local_paths_under_any_account(portable_dir, monkeypatch, domain):
    monkeypatch.setenv("USERNAME", "操作员")
    monkeypatch.setenv("USERDOMAIN", domain)
    app = Flask("portable-path-contract")
    app.config.update(factory._runtime_path_config(base_dir=str(portable_dir)))
    data = portable_dir / "user-data"
    assert runtime_paths.resolve_runtime_paths(str(portable_dir)).data_root == str(data)
    assert app.config["DATABASE_PATH"] == str(data / "db" / "aps.db")
    assert launcher_paths.resolve_runtime_db_path(str(portable_dir)) == app.config["DATABASE_PATH"]
    assert app.config["LOG_DIR"] == str(data / "logs")
    assert launcher_paths.resolve_prelaunch_log_dir(str(portable_dir)) == app.config["LOG_DIR"]
    assert app.config["BACKUP_DIR"] == str(data / "backups")
    assert app.config["EXCEL_TEMPLATE_DIR"] == str(data / "templates_excel")
    assert launcher_paths.default_chrome_profile_dir(str(portable_dir)) == str(data / "chrome109_profile")
    assert launcher_paths.runtime_log_mirror_dir(str(portable_dir), app.config["LOG_DIR"]) == ""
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
    job_ref = created.get_json()["data"]["operation"]["job_ref"]
    assert moved_journal.lookup_job(job_ref)["state"] == "succeeded"
    after_move = api.file_action("create")
    assert after_move.status_code == 200, after_move.get_json()
    assert after_move.get_json()["data"]["operation"]["state"] == "succeeded"
    assert all(record["database_scope"] == scope for record in api.journal().collection())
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
