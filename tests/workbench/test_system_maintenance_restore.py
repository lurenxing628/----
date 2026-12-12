"""Fault injection only in our fresh disposable test DB and backup directory."""


import errno
import json
import logging
import os
import sqlite3
import stat
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from werkzeug.test import EnvironBuilder

from core.infrastructure.backup import BackupManager
from core.infrastructure.migration_state import CURRENT_SCHEMA_VERSION
from core.models.content import same
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench import messages
from core.services.workbench.facts.system_journal import (
    JOURNAL_UNREADABLE_ADMISSION,
    JOURNAL_UNREADABLE_READ,
    JOURNAL_UNREADABLE_RESULT,
    MAINTENANCE_UNFINISHED,
    SystemMaintenanceJournal,
    assert_system_maintenance_ready,
)
from core.services.workbench.facts.system_reads import backup_signature
from core.services.workbench.system.files import SystemFileWorkspace
from core.shared.strict_json import canonical_json
from tests.workbench.run_jobs_support import job_case as _job_case_fixture  # noqa: F401
from tests.workbench.system_maintenance_support import SystemTestAPI
from tests.workbench.system_restore_entrypoint_legacy_support import (
    system_api as _system_api_fixture,  # noqa: F401
)
from web.routes.workbench import system_actions, system_context
from web.runtime_host import restore_host


def _restore_workspace(tmp_path, db_path):
    backup_dir, journal_dir = tmp_path / "backups", tmp_path / "journal"
    journal_dir.mkdir()
    logger = logging.getLogger("system-source-content-tests")
    selected = Path(BackupManager(db_path, str(backup_dir), logger=logger).backup(suffix="selected"))
    workspace = SystemFileWorkspace(database_path=db_path, backup_dir=str(backup_dir), journal_dir=str(journal_dir),
                                    logger=logger, clock=datetime.now)
    return workspace, selected


def _accept_selected_restore(workspace, selected):
    signature = backup_signature(str(selected))
    return workspace.accept_restore(
        guard=lambda _scope: {"filename": selected.name, "signature": signature},
        check_ready=lambda: None,
        publish_accepted=lambda replace_record, _updated: replace_record(),
        publish_checking=lambda replace_record, _updated: replace_record(),
    )


def enable_restore(api):
    from web.bootstrap.workbench_system_restore import WorkbenchSystemRestoreHost
    host = api.app.extensions["workbench_system_restore_host"]
    assert isinstance(host, WorkbenchSystemRestoreHost) and restore_host(api.app) is host
    assert host.runtime.ready and host.status["operations_available"]
    host.verify()


def test_static_files_observe_stop_state_without_rereading_database_locks(system_api, monkeypatch):
    from web.bootstrap import workbench_run_runtime_lock
    from web.bootstrap.workbench_system_restore import WorkbenchSystemRestoreHost

    host_verify_calls, original_verify = [], WorkbenchSystemRestoreHost.verify
    lock_reads, original_read = [], workbench_run_runtime_lock.read_runtime_lock_result_from_path

    def verify(host):
        host_verify_calls.append(host)
        return original_verify(host)

    def read_lock(path):
        lock_reads.append(path)
        return original_read(path)

    monkeypatch.setattr(WorkbenchSystemRestoreHost, "verify", verify)
    monkeypatch.setattr(workbench_run_runtime_lock, "read_runtime_lock_result_from_path", read_lock)
    response = system_api.client.get("/static/workbench/app/theme.js", buffered=True)
    assert response.status_code == 200 and not host_verify_calls and not lock_reads
    response.close()
    assert system_api.get("/restore-host").status_code == 200 and host_verify_calls and not lock_reads
    host = system_api.app.extensions["workbench_system_restore_host"]
    host.stop_unconfirmed()
    host_verify_calls.clear()
    lock_reads.clear()
    assert system_api.client.get("/static/workbench/app/theme.js", buffered=True).status_code == 503
    assert not host_verify_calls and not lock_reads


def test_utc_operation_logs_use_one_local_time_for_lists_details_filters_and_export(tmp_path):
    import csv
    import io

    api = SystemTestAPI(tmp_path)
    with closing(api.connect()) as conn:
        conn.executemany("INSERT INTO OperationLogs(id,log_time,log_level,module,action,detail) VALUES (?,?,?,'system','logs_cleanup',?)", [
            (1, "2026-10-15 15:59:59", "INFO", '{"deleted_count":1}'),
            (2, "2026-10-15 16:00:01", "INFO", '{"deleted_count":2}'),
        ])
        conn.execute("INSERT INTO SystemJobState(job_key,last_run_time,last_run_detail) VALUES (?,?,?)",
                     ("auto_backup_cleanup", "2026-10-16 00:00:02", '{"removed_count":0}'))
        conn.commit()
    (api.logs / "aps.log").write_text("2026-10-16 00:00:00 [INFO] fixture: local runtime log\n", encoding="utf-8")

    window = {"start": "2026-10-16", "end": "2026-10-16"}
    page = api.read("/logs", **window)
    rows = page["data"]["rows"]
    assert [(row["file"], row["time"]) for row in rows] == [
        ("OperationLogs", "2026-10-16T00:00:01"), ("aps.log", "2026-10-16T00:00:00")]
    assert json.loads(rows[0]["body"].strip()) == {"deleted_count": 2}
    previous = api.read("/logs", file="OperationLogs", start="2026-10-15", end="2026-10-15")
    assert [row["time"] for row in previous["data"]["rows"]] == ["2026-10-15T23:59:59"]
    # The detail pane keeps this same captured row; paging and export reuse it.
    query = {**window, "snapshot_ref": page["meta"]["snapshot_ref"]}
    assert api.read("/logs", **query)["data"]["rows"] == rows
    exported = api.get("/logs/export/csv", **query)
    assert exported.status_code == 200
    csv_rows = list(csv.DictReader(io.StringIO(exported.data.decode("utf-8-sig"))))
    assert [row["时间"] for row in csv_rows] == [row["time"] for row in rows]
    assert csv_rows[0]["详情"] == rows[0]["body"]

    events = api.read("/backups", type="cleanup", **window)["data"]["rows"]
    assert [(row["event_source"], row["time"]) for row in events] == [
        ("latest_job_state_only", "2026-10-16T00:00:02"), ("operation_audit", "2026-10-16T00:00:01")]
    with closing(api.connect()) as conn:
        assert [row[0] for row in conn.execute("SELECT log_time FROM OperationLogs ORDER BY id")] == [
            "2026-10-15 15:59:59", "2026-10-15 16:00:01"]
        conn.executemany("INSERT INTO OperationLogs(id,log_time,log_level,module,action,detail) VALUES (?,?,?,'system','cleanup',?)", [
            (3, "2026-10-15 16:00:03", "WARNING", '{"removed_count":1,"delete_error_count":1}'),
            (4, "2026-10-15 16:00:04", "INFO", '{"skipped":true,"reason":"backup_dir_not_exists"}'),
        ])
        conn.commit()
    partial_rows = api.read("/backups", status="partial")["data"]["rows"]
    skipped_rows = api.read("/backups", status="skipped")["data"]["rows"]
    assert [(row["status"], row["event_ref"]) for row in partial_rows] == [("partial", "3")]
    assert [(row["status"], row["event_ref"]) for row in skipped_rows] == [("skipped", "4")]


def test_maintenance_page_opens_with_unreadable_or_invalid_cleanup_records(tmp_path):
    api = SystemTestAPI(tmp_path)
    unreadable, invalid = '{"removed_count":1,', '{"removed_count":"1"}'
    with closing(api.connect()) as conn:
        conn.executemany("INSERT INTO OperationLogs(id,log_time,log_level,module,action,detail) "
                         "VALUES (?,'2026-10-16 00:00:01','INFO','system','cleanup',?)", [(1, unreadable), (2, invalid)])
        conn.executemany("INSERT INTO SystemJobState(job_key,last_run_time,last_run_detail) VALUES (?,?,?)", [
            ("auto_backup_cleanup", "2026-10-16 00:00:02", unreadable),
            ("auto_log_cleanup", "2026-10-16 00:00:03", '{"deleted_count":-1}'),
        ])
        conn.commit()
    data = api.read("/backups", type="cleanup")["data"]
    audits = {row["event_ref"]: row for row in data["rows"] if row["event_source"] == "operation_audit"}
    assert {ref: row["status"] for ref, row in audits.items()} == {"1": "unknown", "2": "unknown"}
    assert json.loads(audits["1"]["body"])["detail"] == {"unparsed_detail": unreadable}
    assert json.loads(audits["2"]["body"])["detail"] == {"unparsed_detail": invalid}
    latest = [row for row in data["rows"] if row["event_source"] == "latest_job_state_only"]
    assert [(row["event_ref"], json.loads(row["body"])["detail"]) for row in latest] == [
        ("auto_log_cleanup", {"record_error": "上次结果记录异常，详细内容请让维护人员查看日志。"})]
    flagged = {item["job_key"] for item in data["sources"] if item["code"] == "maintenance_last_detail_invalid"}
    assert flagged == {"auto_backup_cleanup", "auto_log_cleanup"}


def test_evicted_log_windows_release_their_registered_read_digest(tmp_path, monkeypatch):
    from flask import g

    from web.routes.workbench import system_log_snapshots as snapshots

    api = SystemTestAPI(tmp_path)
    clock = [1000.0]
    monkeypatch.setattr(snapshots, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(snapshots, "_MAX_WINDOWS", 3)
    monkeypatch.setattr(snapshots, "_MAX_BYTES", 4096)

    def retain(body):
        clock[0] += 1
        return snapshots.retain_log_snapshot({"kind": "system.logs"}, [{"body": body}], ["aps.log"],
                                             as_of=datetime(2026, 10, 31, 8, 0))["snapshot_ref"]

    def retained():
        windows = api.app.extensions["workbench_system_log_snapshots_v1"]
        state = api.app.extensions["aps_public_opaque_tokens"]["workbench-read-v1"]
        assert set(state["tokens"]) == set(windows)
        # The registry keeps one 16-byte digest per window; the byte budget counts the retained rows.
        assert set(state["by_value"]) == {window.facts for window in windows.values()}
        assert all(len(digest) == 16 for _kind, digest in state["by_value"])
        assert sum(window.size_bytes for window in windows.values()) <= snapshots._MAX_BYTES
        return list(windows)

    with closing(api.connect()) as conn, api.app.app_context():
        g.db = conn
        first, second, third = [retain(char * 1000) for char in "abc"]
        assert retained() == [first, second, third]
        # The window count evicts the first window; the byte budget then evicts the second one.
        large = retain("d" * 2500)
        assert retained() == [third, large]
        clock[0] += snapshots._TTL_SECONDS
        fresh = retain("e")
        assert retained() == [fresh]


def test_maintenance_record_times_come_from_the_app_clock(tmp_path):
    from web.runtime_host import install_wall_clock

    api = SystemTestAPI(tmp_path)
    install_wall_clock(api.app, lambda: datetime(2026, 10, 31, 8, 0, 5, 700000))
    created = api.file_action("create").get_json()["data"]["operation"]
    row = api.journal().lookup_job(created["job_ref"])
    assert created["updated_at"] == row["updated_at"] == "2026-10-31T08:00:05"
    assert [item["state"] for item in row["history"]] == ["accepted", "checking", "succeeded"]
    assert {item["time"] for item in row["history"]} == {"2026-10-31T08:00:05"}
    # 维护列表里的恢复记录直接显示维护记录写下的时刻。
    journal = api.journal()
    scope = journal.admission()
    restore = journal.begin("restore", database_scope=scope, now=datetime(2026, 10, 31, 8, 0, 9))
    journal.record(restore, "failed", now=datetime(2026, 10, 31, 8, 0, 9), code="busy")
    events = [item for item in api.read("/backups")["data"]["rows"] if item["record_kind"] == "restore_event"]
    assert [(item["event_ref"], item["time"]) for item in events] == [(restore["job_ref"], "2026-10-31T08:00:09")]


def test_maintenance_receipt_as_of_is_not_earlier_than_the_finished_operation(tmp_path):
    from itertools import count

    from web.runtime_host import install_wall_clock

    api = SystemTestAPI(tmp_path)
    ticks = count()
    # 步进钟：每读一次前进一秒，回执元数据若在命令入口取时就会早于维护操作的各步时刻。
    install_wall_clock(api.app, lambda: datetime(2026, 10, 31, 8, 0) + timedelta(seconds=next(ticks)))
    response = api.file_action("create")
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    operation = body["data"]["operation"]
    row = api.journal().lookup_job(operation["job_ref"])
    assert operation["updated_at"] == row["updated_at"]
    assert row["history"][-1]["state"] == "succeeded"
    finished = max(datetime.fromisoformat(text) for text in [row["updated_at"], *(item["time"] for item in row["history"])])
    assert datetime.fromisoformat(body["meta"]["as_of"]) >= finished


def test_log_windows_with_the_same_text_share_one_registered_digest(tmp_path):
    from flask import g

    from web.routes.workbench import system_log_snapshots as snapshots

    api = SystemTestAPI(tmp_path)
    # The same query repeated in a later second gets a new token in the same content group.
    with closing(api.connect()) as conn, api.app.app_context():
        g.db = conn
        first, second = [snapshots.retain_log_snapshot({"kind": "system.logs"}, [{"body": "same"}], ["aps.log"],
                                                       as_of=datetime(2026, 10, 31, 8, 0, offset))["snapshot_ref"]
                         for offset in range(2)]
        windows = api.app.extensions["workbench_system_log_snapshots_v1"]
        (group,) = api.app.extensions["aps_public_opaque_tokens"]["workbench-read-v1"]["by_value"]
        assert first != second
        assert windows[first].facts == windows[second].facts == group and len(group[1]) == 16


def test_due_backup_runs_after_response_on_owned_worker_and_shutdown_joins_it(system_api, monkeypatch):
    from core.services.system.system_maintenance_service import SystemMaintenanceService
    from data.repositories.system_config_repo import SystemConfigRepository
    from web.bootstrap.workbench_run_lifecycle import stop_run_runtime

    conn = system_api.connect()
    try:
        with conn:
            repo = SystemConfigRepository(conn)
            for key, value in (("auto_backup_enabled", "yes"), ("auto_backup_interval_minutes", "60"),
                               ("auto_backup_cleanup_enabled", "no"), ("auto_backup_keep_days", "7"),
                               ("auto_backup_cleanup_interval_minutes", "1440")):
                repo.set(key, value)
    finally:
        conn.close()
    # Advance the deferred check interval in this controlled test, without waiting ten seconds.
    monkeypatch.setattr(SystemMaintenanceService, "CHECK_THROTTLE_SECONDS", 0)
    entered, release = threading.Event(), threading.Event()
    threads, original = [], BackupManager.backup

    def backup(manager, *args, **kwargs):
        threads.append(threading.get_ident())
        entered.set()
        assert release.wait(5)
        return original(manager, *args, **kwargs)

    monkeypatch.setattr(BackupManager, "backup", backup)
    runtime = system_api.app.extensions["workbench_run_runtime"]
    try:
        response = system_api.client.get("/", buffered=True)
        assert response.status_code == 302
        response.close()
        assert entered.wait(3)
        assert threads == [runtime._thread.ident] and threads[0] != threading.get_ident()
        with ThreadPoolExecutor(max_workers=1) as pool:
            from web.bootstrap.launcher_paths import db_scope_lock_path

            stopped = pool.submit(stop_run_runtime, runtime)
            assert not stopped.done()
            assert Path(db_scope_lock_path(runtime.db_path)).exists()
            release.set()
            stopped.result(5)
        assert runtime.status["closed"]
        assert list(system_api.backups.glob("*_auto.db"))
    finally:
        release.set()


def test_download_requests_schedule_maintenance_after_wsgi_lifecycle_finishes(system_api, monkeypatch):
    app = system_api.app
    runtime = app.extensions["workbench_run_runtime"]
    gate = app.extensions["workbench_request_lifecycle"]
    calls = []
    monkeypatch.setattr(runtime, "request_maintenance_check", lambda: calls.append(gate.status["active"]))
    statuses = []
    environ = EnvironBuilder(path="/api/workbench/v1/entities/batch/template").get_environ()
    response = app.wsgi_app(environ, lambda status, headers: statuses.append(status))
    try:
        assert statuses == ["200 OK"]
        first_chunk = next(iter(response))
        assert not calls and gate.status["active"] == 1
        assert (first_chunk + b"".join(response)).startswith(b"PK")
        assert calls == [0]
    finally:
        response.close()
    assert calls == [0]


def test_verified_restore_uses_protection_external_result_and_new_connection(system_api):
    conn = system_api.connect()
    conn.execute("INSERT INTO SystemConfig(config_key,config_value) VALUES('marker','before')")
    conn.commit()
    conn.close()
    with closing(system_api.connect()) as wal_holder:
        wal_holder.execute("PRAGMA journal_mode=WAL")
        assert system_api.database.read_bytes()[18:20] == b"\x02\x02"
        backup_file = Path(system_api.backup())
    assert backup_file.read_bytes()[18:20] == b"\x01\x01"
    row = system_api.selected()
    conn = system_api.connect()
    conn.execute("UPDATE SystemConfig SET config_value='after' WHERE config_key='marker'")
    conn.commit()
    conn.close()
    enable_restore(system_api)
    response = system_api.file_action("restore", row)
    assert response.status_code == 200, response.get_json()
    result = response.get_json()["data"]["operation"]
    assert result["code"] == "verified" and result["state"] == "succeeded"
    assert result["source_verification"] == {"basis": "file_signature_and_sqlite", "target": "verified",
                                            "protection": "captured", "sqlite_integrity": "passed"}
    assert not {"target_sha256", "protection_sha256", "database_after_sha256"}.intersection(result)
    assert result["protection_filename"].endswith("before_restore.db")
    # The backup is admitted before acceptance; after the copy only the result is recorded.
    assert [item["state"] for item in result["history"]] == [
        "accepted", "checking", "protecting", "protecting", "restoring", "succeeded"]
    conn = system_api.connect()
    assert conn.execute("SELECT config_value FROM SystemConfig WHERE config_key='marker'").fetchone()[0] == "before"
    assert conn.execute("SELECT COUNT(*) FROM WorkbenchCommandReceipts").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM OperationLogs WHERE action='workbench_restore'").fetchone()[0] == 1
    conn.close()
    replay = system_api.file_action("restore", row)
    assert replay.status_code == 503
    maintenance = system_api.app.test_client().get("/workbench?view=dashboard")
    assert maintenance.status_code == 503
    html = maintenance.get_data(as_text=True)
    assert 'href="/workbench?view=dashboard">重新检查启动状态</a>' in html
    assert "返回工作台" not in html
    looked_up = system_api.read("/jobs/" + result["job_ref"])["data"]["operation"]
    assert looked_up["job_ref"] == result["job_ref"]
    assert looked_up["state"] == "succeeded"
    assert_system_maintenance_ready(str(system_api.database), str(system_api.journal_dir))


def _database_dump(system_api):
    with closing(sqlite3.connect(str(system_api.database))) as conn:
        return tuple(conn.iterdump())


def _assert_rejected_before_any_record(
    system_api, response, original, backups_before, caplog, *, expected_code="backup_integrity_failed"
):
    """A backup that fails admission: 409, no maintenance record, no draining, the host stays ready.

    The refusal logs one ERROR naming the selected file; the integrity check itself only raises."""
    errors = [item.getMessage() for item in caplog.records if item.levelno >= logging.ERROR]
    assert len(errors) == 1 and errors[0].startswith("所选备份没有通过恢复准入"), errors
    assert response.status_code == 409, response.get_json()
    assert response.get_json()["error"]["code"] == expected_code
    assert system_api.journal().collection() == []
    host = system_api.read("/restore-host")["data"]["host"]
    assert (host["state"], host["operations_available"], host["restart_required"]) == ("ready", True, False)
    assert sorted(path.name for path in system_api.backups.iterdir()) == backups_before
    assert _database_dump(system_api) == original
    assert_system_maintenance_ready(str(system_api.database), str(system_api.journal_dir))


@pytest.mark.parametrize("backup_kind", ["zero-bytes", "empty-sqlite", "schema-version-only", "previous-version",
                                         "newer-version", "damaged-schema-text"])
def test_a_backup_that_fails_admission_is_rejected_before_any_record_and_keeps_the_host_ready(system_api, caplog,
                                                                                                backup_kind):
    with closing(system_api.connect()) as conn, conn:
        conn.execute("INSERT INTO SystemConfig(config_key,config_value) VALUES('admission_marker','original')")
    original = _database_dump(system_api)
    if backup_kind == "previous-version":
        # 上一版程序做的备份：SchemaVersion 停在上一版且表结构已与当前版不同（版本优先于结构判定）。
        with closing(sqlite3.connect(system_api.backup())) as conn, conn:
            conn.execute("UPDATE SchemaVersion SET version = ? WHERE id = 1", (CURRENT_SCHEMA_VERSION - 1,))
            conn.execute("DROP TABLE WorkCalendar")
    elif backup_kind == "newer-version":
        # 更高版本程序做的备份：SchemaVersion 高一版且表结构已与当前版不同（版本优先于结构判定）。
        with closing(sqlite3.connect(system_api.backup())) as conn, conn:
            conn.execute("UPDATE SchemaVersion SET version = ? WHERE id = 1", (CURRENT_SCHEMA_VERSION + 1,))
            conn.execute("DROP TABLE WorkCalendar")
    elif backup_kind == "damaged-schema-text":
        # 备份里一段结构注释含非 UTF-8 字节：integrity_check 照样报 ok，读结构时才出错（不依赖 writable_schema）。
        backup_file = Path(system_api.backup())
        raw = bytearray(backup_file.read_bytes())
        target = b"CREATE TABLE Parts (\n    part_no     "
        replaced = b"CREATE TABLE Parts (\n    part_no/*\xff*/"
        idx = raw.index(target)
        raw[idx : idx + len(target)] = replaced
        backup_file.write_bytes(raw)
    elif backup_kind == "zero-bytes":
        (system_api.backups / "aps_backup_empty.db").write_bytes(b"")
    else:
        with closing(sqlite3.connect(str(system_api.backups / "aps_backup_empty.db"))) as conn:
            conn.executescript({"empty-sqlite": "PRAGMA user_version = 1",
                                "schema-version-only": "CREATE TABLE SchemaVersion (version INTEGER)"}[backup_kind])
    selected = system_api.selected()
    enable_restore(system_api)
    backups_before = sorted(path.name for path in system_api.backups.iterdir())
    caplog.clear()
    response = system_api.file_action("restore", selected)
    expected_code = (
        "backup_version_incompatible"
        if backup_kind in ("previous-version", "newer-version")
        else "backup_integrity_failed"
    )
    _assert_rejected_before_any_record(
        system_api, response, original, backups_before, caplog, expected_code=expected_code
    )
    message = response.get_json()["error"]["message"]
    if backup_kind == "previous-version":
        assert f"v{CURRENT_SCHEMA_VERSION - 1} 旧版数据" in message and f"v{CURRENT_SCHEMA_VERSION}" in message
        assert "不支持旧版升级迁移" in message
        assert "_" not in message and "Error" not in message and "Exception" not in message
    elif backup_kind == "newer-version":
        assert f"v{CURRENT_SCHEMA_VERSION + 1} 新版数据" in message and f"v{CURRENT_SCHEMA_VERSION}" in message
        assert "不支持降级恢复" in message
        assert "_" not in message and "Error" not in message and "Exception" not in message
    else:
        assert "所选备份无法读取、文件损坏或结构不完整" in message


def test_an_unreadable_backup_is_rejected_before_any_record_and_keeps_the_host_ready(system_api, monkeypatch, caplog):
    from core.infrastructure import backup as backup_module

    original = _database_dump(system_api)
    backup_path = os.path.abspath(system_api.backup())
    selected = system_api.selected()
    enable_restore(system_api)
    backups_before = sorted(path.name for path in system_api.backups.iterdir())
    real_open = backup_module._open_database_file

    def fail_open(path, mode, **kwargs):
        if os.path.abspath(path) == backup_path and mode == "ro":
            raise sqlite3.OperationalError("unable to open database file")
        return real_open(path, mode, **kwargs)

    monkeypatch.setattr(backup_module, "_open_database_file", fail_open)
    caplog.clear()
    response = system_api.file_action("restore", selected)
    _assert_rejected_before_any_record(system_api, response, original, backups_before, caplog)
    assert "所选备份无法读取、文件损坏或结构不完整" in response.get_json()["error"]["message"]


_UNREADABLE_ANSWERS = {
    "job_result": (False, JOURNAL_UNREADABLE_RESULT),
    "config_save": (False, JOURNAL_UNREADABLE_ADMISSION),
    "backups": (False, JOURNAL_UNREADABLE_READ), "backup_download": (False, JOURNAL_UNREADABLE_READ),
    "config_read": (False, JOURNAL_UNREADABLE_READ),
}


@pytest.mark.parametrize("entry", sorted(_UNREADABLE_ANSWERS))
def test_an_unreadable_journal_record_stops_the_host_and_runtime_entries_answer_unconfirmed(
    system_api, monkeypatch, caplog, entry
):
    """备份已留下维护记录后记录文件读不了：运行态每个读维护记录的入口都回答 503 maintenance_unconfirmed 并保留人工处置指引；
    宿主随即停下，之后的结果查询由停机传输层用同一句话回答。"""
    from core.services.workbench.facts import system_journal as journal_module

    created = system_api.file_action("create").get_json()["data"]["operation"]
    config = system_api.read("/config")["data"]
    page = system_api.read("/backups")
    selected, = [row for row in page["data"]["rows"] if row["record_kind"] == "backup_file"]
    host = system_api.app.extensions["workbench_system_restore_host"]
    record = os.path.abspath(str(system_api.journal_dir / (created["job_ref"] + ".json")))
    requests = {
        "job_result": lambda: system_api.get("/jobs/" + created["job_ref"]),
        "config_save": lambda: system_api.post("/config/save", config["values"], config["write_context"]["write_token"],
                                               key="system-unreadable-config-1"),
        "backups": lambda: system_api.get("/backups"),
        "backup_download": lambda: system_api.get("/backups/" + selected["backup_ref"] + "/download",
                                                  snapshot_ref=page["meta"]["snapshot_ref"]),
        "config_read": lambda: system_api.get("/config"),
    }
    real_open = journal_module.open_fixed_file_for_read_binary

    def deny_record_open(path):
        if os.path.abspath(os.fspath(path)) == record:
            raise PermissionError(errno.EACCES, "Permission denied", record)
        return real_open(path)

    monkeypatch.setattr(journal_module, "open_fixed_file_for_read_binary", deny_record_open)
    with caplog.at_level(logging.ERROR):
        response = requests[entry]()
    stopped = host.static_status()["state"]
    transported = system_api.get("/jobs/" + created["job_ref"])
    payload = response.get_json()
    assert response.status_code == 503 and payload["error"]["code"] == "maintenance_unconfirmed", payload
    assert (payload["committed"], payload["error"]["message"]) == _UNREADABLE_ANSWERS[entry]
    # The response boundary logs the reference shown to the user with the unreadable record as its cause.
    logged, = [item for item in caplog.records
               if item.getMessage().endswith("request_ref=" + payload["error"]["request_ref"])]
    cause = logged.exc_info[1] if entry == "job_result" else logged.exc_info[1].__cause__
    assert isinstance(cause, PermissionError)
    assert stopped == "recovery_required"
    answered = transported.get_json()
    assert transported.status_code == 503 and answered["committed"] is False
    assert (answered["error"]["code"], answered["error"]["message"]) == ("maintenance_unconfirmed", JOURNAL_UNREADABLE_RESULT)


def test_without_a_restore_host_an_unreadable_journal_record_stops_the_maintenance_list(tmp_path, monkeypatch):
    """没装恢复宿主时，维护列表读不了维护记录也停在同一句普通读取的回答，而不是存储失败。"""
    from core.services.workbench.facts import system_journal as journal_module

    api = SystemTestAPI(tmp_path)
    created = api.file_action("create").get_json()["data"]["operation"]
    record = os.path.abspath(str(api.journal_dir / (created["job_ref"] + ".json")))
    real_open = journal_module.open_fixed_file_for_read_binary

    def deny_record_open(path):
        if os.path.abspath(os.fspath(path)) == record:
            raise PermissionError(errno.EACCES, "Permission denied", record)
        return real_open(path)

    monkeypatch.setattr(journal_module, "open_fixed_file_for_read_binary", deny_record_open)
    response = api.get("/backups")
    payload = response.get_json()
    assert response.status_code == 503, payload
    assert (payload["error"]["code"], payload["committed"], payload["error"]["message"]) == (
        "maintenance_unconfirmed", False, JOURNAL_UNREADABLE_READ)


def test_without_a_restore_host_an_unfinished_record_still_lists_and_names_why_file_maintenance_is_closed(tmp_path):
    """没装恢复宿主时，崩溃留下的未确认维护不拦列表：列表照常列出，文件维护全部关闭并说明是哪件事拦着。"""
    api = SystemTestAPI(tmp_path)
    journal = api.journal()
    journal.begin("create", database_scope=journal.readiness().database_scope, now=datetime.now())
    page = api.read("/backups")
    assert [row["record_kind"] for row in page["data"]["rows"]] == ["backup_create_event"]
    assert page["data"]["capabilities"] == {
        "create": False, "delete": False, "restore": False,
        "blocked_reason": MAINTENANCE_UNFINISHED, "restore_reason": MAINTENANCE_UNFINISHED}


def test_a_corrupt_journal_record_is_unconfirmed_and_stops_the_host(system_api):
    """磁盘上的维护记录文件截断损坏：读盘准入直接判它损坏，运行态结果查询回答 503 maintenance_unconfirmed
    （不能确认结果），宿主随即停下，恢复页也回答读不出来。"""
    job_ref = "a" * 32
    system_api.journal_dir.mkdir(exist_ok=True)
    (system_api.journal_dir / (job_ref + ".json")).write_bytes(b'{"version":2,"job_ref"')
    response = system_api.get("/jobs/" + job_ref)
    payload = response.get_json()
    assert response.status_code == 503, payload
    assert (payload["error"]["code"], payload["committed"], payload["error"]["message"]) == (
        "maintenance_unconfirmed", False, JOURNAL_UNREADABLE_RESULT)
    assert system_api.app.extensions["workbench_system_restore_host"].static_status()["state"] == "recovery_required"
    page = system_api.client.get("/workbench", query_string={"reference": job_ref})
    assert page.status_code == 503 and "维护记录损坏或读不出来" in page.get_data(as_text=True)


@pytest.mark.parametrize("entry", ["backups", "automatic_maintenance"])
def test_a_corrupt_journal_record_stops_the_host_at_the_list_and_at_due_automatic_maintenance(system_api, entry):
    """维护记录内容损坏（文件读得到）与读盘失败同样处置：维护列表与到期的自动维护都判它读不出来，宿主随即停下。"""
    system_api.journal_dir.mkdir(exist_ok=True)
    (system_api.journal_dir / ("a" * 32 + ".json")).write_bytes(b'{"version":2,"job_ref"')
    host = system_api.app.extensions["workbench_system_restore_host"]
    if entry == "backups":
        response = system_api.get("/backups")
        payload = response.get_json()
        assert response.status_code == 503, payload
        assert (payload["error"]["code"], payload["error"]["message"]) == ("maintenance_unconfirmed", JOURNAL_UNREADABLE_READ)
    else:
        with pytest.raises(WorkbenchCommandRejected) as rejected:
            with host.automatic_maintenance():
                pytest.fail("损坏的维护记录不能放行自动维护")
        assert (rejected.value.code, str(rejected.value)) == ("maintenance_unconfirmed", JOURNAL_UNREADABLE_ADMISSION)
    assert host.static_status()["state"] == "recovery_required"


def test_a_host_that_stops_during_admission_rejects_the_restore_as_busy_without_a_record(system_api, monkeypatch):
    from core.services.workbench.system import files

    system_api.backup()
    enable_restore(system_api)
    runtime, admit = system_api.app.extensions["workbench_run_runtime"], files.admit_backup

    def admit_while_the_worker_stops(path):
        admitted = admit(path)
        runtime.shutdown(wait=False)
        return admitted

    monkeypatch.setattr(files, "admit_backup", admit_while_the_worker_stops)
    response = system_api.file_action("restore")
    assert response.status_code == 503 and response.get_json()["error"]["code"] == "busy"
    assert system_api.journal().collection() == []
    assert system_api.app.extensions["workbench_system_restore_host"].static_status()["state"] == "ready"


def test_journal_admission_and_new_intent_replay_preserve_saved_files(tmp_path, monkeypatch):
    scans, json_paths = [], SystemMaintenanceJournal._json_paths
    def capture(journal):
        scans.append(journal.directory)
        return json_paths(journal)
    monkeypatch.setattr(SystemMaintenanceJournal, "_json_paths", capture)
    empty_directory = tmp_path / "empty.db.system-journal"
    empty_directory.mkdir()
    empty = SystemMaintenanceJournal(str(empty_directory), str(tmp_path / "empty.db"))
    empty_scope = empty.admission()
    assert empty_scope == os.path.normcase(os.path.realpath(str(tmp_path / "empty.db"))) and scans == [str(empty_directory)]
    created = empty.begin("create", database_scope=empty_scope, now=datetime.now())
    assert created["database_scope"] == empty_scope
    assert scans == [str(empty_directory)]
    scans.clear()
    with pytest.raises(WorkbenchCommandRejected) as error:
        empty.admission()
    assert error.value.code == "maintenance_active" and scans == [str(empty_directory)]
    # The scan reads on past the unfinished record: a damaged record after it answers as unconfirmed, not active.
    (empty_directory / ("f" * 32 + ".json")).write_bytes(b'{"version":2,"job_ref"')
    scans.clear()
    with pytest.raises(WorkbenchCommandRejected) as error:
        empty.admission()
    assert (error.value.code, error.value.status) == ("maintenance_unconfirmed", 503) and scans == [str(empty_directory)]
    with pytest.raises(RuntimeError, match="维护记录不是严格的 UTF-8 JSON"):
        assert_system_maintenance_ready(str(tmp_path / "empty.db"), str(empty_directory))

    database = tmp_path / "portable.db"
    directory = tmp_path / "portable.db.system-journal"
    directory.mkdir()
    journal = SystemMaintenanceJournal(str(directory), str(database))
    scans.clear()
    assert journal.readiness_of([]).database_scope == os.path.normcase(os.path.realpath(str(database))) and scans == []
    scope = journal.admission()
    row = journal.begin("create", database_scope=scope, now=datetime.now())
    assert scans == [str(directory)]
    assert row["version"] == 2 and "intent" not in row and "request_key" not in row
    assert row["database_scope"] == str(database)
    journal.record(row, "succeeded", now=datetime.now(), code="backup_verified")
    new_path = directory / (row["job_ref"] + ".json")
    assert len(list(directory.glob("*.json"))) == 1
    from core.services.workbench.facts import system_journal as journal_module
    opened, binary_open = [], journal_module.open_fixed_file_for_read_binary
    def open_once(path):
        opened.append(os.fspath(path))
        return binary_open(path)
    monkeypatch.setattr(journal_module, "open_fixed_file_for_read_binary", open_once)
    bounded = {**row, "message": "已登记"}
    limit = 256 * 1024
    bounded["message"] += "x" * (limit - len(canonical_json(bounded).encode("utf-8")))
    payload = canonical_json(bounded).encode("utf-8")
    assert len(payload) == limit
    new_path.write_bytes(payload)
    assert journal._read(str(new_path))["message"] == bounded["message"]
    assert opened == [str(new_path)]
    opened.clear()
    new_path.write_bytes(payload + b" ")
    with pytest.raises(RuntimeError) as error:
        journal._read(str(new_path))
    assert str(error.value) == "维护记录超过允许大小，须人工核查。"
    assert opened == [str(new_path)]


def test_exit_backup_scans_the_journal_before_and_after_the_drain(db_path, tmp_path, monkeypatch, caplog):
    """退出备份在排空 HTTP 与工人前后各扫一次维护记录：排空期间结束的请求留下未确认的维护时，排空后那次扫描拦下备份。"""
    from flask import Flask

    from core.services.workbench.facts.system_journal import system_journal_directory
    from web.bootstrap import workbench_request_lifecycle
    from web.bootstrap.launcher_shutdown import RuntimeExitBackupManager, run_exit_backup

    app = Flask(__name__)
    app.config.update(DATABASE_PATH=db_path, BACKUP_DIR=str(tmp_path / "backups"),
                      WORKBENCH_SYSTEM_JOURNAL_DIR=system_journal_directory(db_path))
    os.makedirs(app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"])
    manager = RuntimeExitBackupManager(app)
    backups = []
    monkeypatch.setattr(manager, "backup", lambda **kwargs: backups.append(kwargs))
    journal = SystemMaintenanceJournal(app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"], db_path)
    scope = journal.readiness().database_scope
    leave_unconfirmed = []

    def http_drain(wait):
        assert wait is True
        if leave_unconfirmed:
            row = journal.begin("create", database_scope=scope, now=datetime.now())
            journal.record(row, "recovery_required", now=datetime.now(), code="storage_failure",
                           message="维护过程中磁盘出错，这次结果还不能确认。请不要再操作，联系维护人员。")
        return True

    monkeypatch.setattr(workbench_request_lifecycle, "lookup_workbench_request_lifecycle",
                        lambda _path: SimpleNamespace(shutdown=http_drain))
    scans, json_paths = [], SystemMaintenanceJournal._json_paths
    def capture(current):
        scans.append(current.directory)
        return json_paths(current)
    monkeypatch.setattr(SystemMaintenanceJournal, "_json_paths", capture)

    assert run_exit_backup(manager, lambda _manager: True) is True
    assert backups == [{"suffix": "exit"}] and scans == [journal.directory] * 2
    leave_unconfirmed.append(True)
    scans.clear()
    with caplog.at_level(logging.ERROR):
        assert run_exit_backup(manager, lambda _manager: True) is False
    assert backups == [{"suffix": "exit"}] and scans == [journal.directory] * 2
    assert "退出自动备份已跳过：维护状态或停止屏障未核实：上一次维护还没有确认结果" in caplog.text


def test_system_captures_once_and_tokens_keep_relocated_journal_scope(tmp_path, monkeypatch):
    from web.public_token_registry import resolve_public_token
    from web.routes.workbench.system_context import SCOPE

    initial = tmp_path / "original"
    initial.mkdir()
    api = SystemTestAPI(initial)
    api.journal_dir = Path(str(api.database) + ".system-journal")
    api.journal_dir.mkdir()
    api.app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"] = str(api.journal_dir)
    # Each request's actual journal scan: directory enumerations and record files read.
    counts = {"enumerations": 0, "json_reads": 0}
    original_read, original_scandir = SystemMaintenanceJournal._read, os.scandir
    def read(journal, path):
        counts["json_reads"] += 1
        return original_read(journal, path)
    def scandir(path="."):
        if os.fspath(path) == str(api.journal_dir):
            counts["enumerations"] += 1
        return original_scandir(path)
    monkeypatch.setattr(SystemMaintenanceJournal, "_read", read)
    monkeypatch.setattr(os, "scandir", scandir)
    observed = {}
    def counted(name, action, json_count, *, enumerations=1):
        counts.update(enumerations=0, json_reads=0)
        value = action()
        observed[name] = dict(counts)
        assert counts == {"enumerations": enumerations, "json_reads": json_count}
        return value

    blank = counted("empty_backup_list", lambda: api.read("/backups"), 0)
    assert blank["data"]["rows"] == [] and blank["data"]["capabilities"]["create"]
    counted("empty_log_snapshot", lambda: api.read("/logs"), 0, enumerations=0)
    for index in range(3):
        response = api.file_action("create")
        assert response.status_code == 200 and response.get_json()["data"]["operation"]["state"] == "succeeded"
    for index in range(7):
        BackupManager(str(api.database), str(api.backups), logger=logging.getLogger(__name__)).backup(suffix="captured_" + str(index))
    assert len(list(api.backups.glob("aps_backup_*.db"))) == 10
    history = {path.name: path.read_bytes() for path in api.journal_dir.glob("*.json")}
    original_scope = str(api.database)
    (api.logs / "aps.log").write_text("2026-10-14 12:00:00 [INFO] fixture: captured log\n", encoding="utf-8")
    relocated = tmp_path / "relocated"
    initial.rename(relocated)
    api.database = relocated / "test.db"
    api.journal_dir = Path(str(api.database) + ".system-journal")
    api.backups, api.logs = relocated / "backups", relocated / "logs"
    api.app.config.update(DATABASE_PATH=str(api.database), WORKBENCH_SYSTEM_JOURNAL_DIR=str(api.journal_dir),
                          BACKUP_DIR=str(api.backups), LOG_DIR=str(api.logs))

    page = counted("relocated_ten_backup_tokens", lambda: api.read("/backups", page_size=25), 3)
    rows = page["data"]["rows"]
    file_rows = [row for row in rows if row["record_kind"] == "backup_file"]
    create_events = [row for row in rows if row["record_kind"] == "backup_create_event"]
    assert len(file_rows) == 10 and len(create_events) == 3
    tokens = [page["data"]["create_context"]["write_token"]]
    for row in file_rows:
        tokens.extend((row["backup_ref"], row["write_context"]["write_token"]))
    with api.app.app_context():
        assert len(tokens) == 21
        assert all(resolve_public_token(SCOPE, token, message="stale fixture token", field="write_token")["database"] == original_scope
                   for token in tokens)
    config = counted("relocated_config_token", lambda: api.read("/config"), 3)
    with api.app.app_context():
        assert resolve_public_token(SCOPE, config["data"]["write_context"]["write_token"], message="stale fixture token",
                                    field="write_token")["database"] == original_scope
    admitted = counted("recorded_admission", lambda: api.journal().admission(), 3)
    assert admitted == os.path.normcase(os.path.realpath(original_scope))
    captured = counted("recorded_log_snapshot", lambda: api.read("/logs", file="aps.log"), 0, enumerations=0)
    assert captured["data"]["rows"]
    with (api.logs / "aps.log").open("a", encoding="utf-8") as stream:
        stream.write("2026-10-14 12:01:00 [INFO] fixture: newer log\n")
    reused = counted("recorded_log_snapshot_reuse", lambda: api.read(
        "/logs", file="aps.log", snapshot_ref=captured["meta"]["snapshot_ref"]), 0, enumerations=0)
    assert reused["data"]["rows"] == captured["data"]["rows"]
    assert {path.name: path.read_bytes() for path in api.journal_dir.glob("*.json")} == history
    selected = file_rows[0]
    downloaded = counted("backup_export", lambda: api.get(
        "/backups/" + selected["backup_ref"] + "/download", snapshot_ref=page["meta"]["snapshot_ref"]), 3)
    assert downloaded.status_code == 200 and downloaded.data.startswith(b"SQLite format 3\x00")
    deleted = counted("delete_admission_and_guard", lambda: api.post_file(
        "/backups/delete", {"backup_ref": selected["backup_ref"]}, selected["write_context"]["write_token"]), 3)
    assert deleted.status_code == 200 and deleted.get_json()["data"]["operation"]["state"] == "succeeded"
    print("R02 capture counts: " + json.dumps(observed, sort_keys=True))


def test_job_lookup_and_recovery_view_share_capture_and_observe_new_requests(tmp_path):
    from werkzeug.test import Client
    from werkzeug.wrappers import Response

    from web.bootstrap.workbench_system_restore import make_workbench_system_restore_recovery_app

    database, directory = tmp_path / "test.db", tmp_path / "journal"
    directory.mkdir()
    journal = SystemMaintenanceJournal(str(directory), str(database))
    scope = journal.admission()
    row = journal.begin("create", database_scope=scope, now=datetime.now())
    journal.record(row, "succeeded", now=datetime.now(), code="backup_verified")
    assert journal.lookup_job(row["job_ref"])["state"] == "succeeded"
    app = make_workbench_system_restore_recovery_app(str(database), str(directory), logging.getLogger(__name__), job_ref=None)
    client = Client(app, Response)
    response = client.get("/", query_string={"reference": row["job_ref"], "download": "diagnostic"})
    assert response.status_code == 200
    payload = response.json
    assert payload is not None
    assert payload["result"]["operation"]["job_ref"] == row["job_ref"]
    other = SystemMaintenanceJournal(str(directory), str(database))
    other_scope = other.admission()
    added = other.begin("create", database_scope=other_scope, now=datetime.now())
    other.record(added, "succeeded", now=datetime.now(), code="backup_verified")
    assert len(SystemMaintenanceJournal(str(directory), str(database)).collection()) == 2
    response = client.get("/", query_string={"reference": added["job_ref"], "download": "diagnostic"})
    payload = response.json
    assert payload is not None
    assert payload["result"]["operation"]["job_ref"] == added["job_ref"]
    assert len(payload["recent_records"]) == 2


def test_recovery_host_logs_corrupt_journal_to_files_without_stderr_or_database(tmp_path, monkeypatch):
    """打包宿主没有 stderr：维护记录损坏时，真实工厂起恢复宿主，恢复页与结果查询照常回答“读不出来”，
    原因写进日志文件，全程不碰数据库。"""
    from web.bootstrap import factory
    from web.bootstrap.app_config import ProductionConfig
    from web.bootstrap.workbench_system_restore_recovery import RECOVERY

    database, logs, job_ref = tmp_path / "test.db", tmp_path / "logs", "a" * 32
    journal = tmp_path / "test.db.system-journal"
    journal.mkdir()
    (journal / (job_ref + ".json")).write_bytes(b'{"version":2,"job_ref"')
    monkeypatch.setenv("APS_ENV", "production")
    monkeypatch.setenv("APS_DB_PATH", str(database))
    monkeypatch.setenv("APS_LOG_DIR", str(logs))
    connects = []
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: connects.append(args))
    monkeypatch.setattr(sys, "stderr", None)
    # 应用日志器和 Flask 日志器是进程级对象：换成空列表，工厂就不会关掉别的用例留下的处理器；收尾换回。
    saved = [(logger, logger.handlers, logger.level)
             for logger in map(logging.getLogger, (ProductionConfig.APP_NAME, factory.__name__))]
    for logger, _, _ in saved:
        logger.handlers = []
    result_path = "/api/workbench/v1/system/jobs/" + job_ref
    try:
        app = factory.create_app_core()
        client = app.test_client()
        page = client.get("/")
        result = client.get(result_path)
    finally:
        for handler in saved[0][0].handlers:
            handler.close()
        for logger, handlers, level in saved:
            logger.handlers = handlers
            logger.setLevel(level)
    assert app.extensions[RECOVERY] is True
    assert page.status_code == 503 and "维护记录损坏或读不出来，这里无法列出记录" in page.get_data(as_text=True)
    assert result.status_code == 503 and result.json["error"]["code"] == "maintenance_unconfirmed"
    heads = ["System maintenance unconfirmed; starting journal-only recovery host",
             "恢复页读取维护记录列表失败", "维护结果查询读取维护记录失败：path=" + result_path]
    name = ProductionConfig.APP_NAME.lower()
    for log_file in (logs / (name + ".log"), logs / (name + "_error.log")):
        text = log_file.read_text(encoding="utf-8")
        assert all(head in text for head in heads), text
        assert text.count("RuntimeError: 维护记录不是严格的 UTF-8 JSON，须人工核查。") == len(heads), text
    assert connects == [] and not database.exists()


def test_job_result_reads_v2_file_over_collection_capacity_and_checks_database(system_api, monkeypatch):
    from werkzeug.test import Client
    from werkzeug.wrappers import Response

    from web.bootstrap.workbench_system_restore import make_workbench_system_restore_recovery_app

    api = system_api
    created = api.file_action("create").get_json()["data"]["operation"]
    original = api.journal().lookup_job(created["job_ref"])
    assert original is not None
    for index in range(2000):
        job_ref = format(index, "032x")
        row = {**original, "job_ref": job_ref}
        (api.journal_dir / (job_ref + ".json")).write_text(canonical_json(row), encoding="utf-8")
    # The readiness scan reads all 2001 records; the list's 2000-record capacity does not apply to it.
    assert len(list(api.journal_dir.glob("*.json"))) == 2001
    assert assert_system_maintenance_ready(str(api.database), str(api.journal_dir)) is None
    assert api.journal().admission() == os.path.normcase(os.path.realpath(str(api.database)))
    opened, enumerated = [], []
    read_bytes, scandir = SystemMaintenanceJournal._read_bytes, os.scandir
    def captured_read_bytes(current, path):
        opened.append(path)
        return read_bytes(current, path)
    def captured_scandir(path):
        if os.fspath(path) == str(api.journal_dir):
            enumerated.append(path)
        return scandir(path)
    monkeypatch.setattr(SystemMaintenanceJournal, "_read_bytes", captured_read_bytes)
    monkeypatch.setattr(os, "scandir", captured_scandir)
    # 温态按号查询走外层 RestoreStatusTransport 单文件直读，绝不进 Flask 开库门禁（即使持维护锁也返 200）。
    from core.infrastructure.maintenance_lock import maintenance_window
    with maintenance_window(str(api.database), logger=logging.getLogger(__name__), action="test_lock"):
        response = api.get("/jobs/" + created["job_ref"])
    assert response.status_code == 200 and response.get_json()["data"]["operation"]["state"] == "succeeded"
    assert opened == [str(api.journal_dir / (created["job_ref"] + ".json"))] and not enumerated
    response = api.get("/backups")
    assert response.status_code == 413 and response.get_json()["error"]["code"] == "maintenance_record_capacity"
    opened.clear()
    enumerated.clear()
    recovery = Client(make_workbench_system_restore_recovery_app(str(api.database), str(api.journal_dir),
                                                              logging.getLogger(__name__), job_ref=None), Response)
    result = recovery.get("/api/workbench/v1/system/jobs/" + created["job_ref"])
    payload = result.json
    assert result.status_code == 200 and payload is not None
    assert payload["data"]["operation"]["job_ref"] == created["job_ref"]
    assert opened == [str(api.journal_dir / (created["job_ref"] + ".json"))] and not enumerated
    opened.clear()
    diagnostic = recovery.get("/", query_string={"reference": created["job_ref"], "download": "diagnostic"})
    payload = diagnostic.json
    assert payload is not None
    # Over the capacity the records are intact: the page says the list is partial and one record can still be read.
    assert payload["history_error"] == "维护记录条数超过一次能列出的上限，这里不是完整清单。可以用维护记录编号单独查一条记录。"
    assert payload["result"]["operation"]["job_ref"] == created["job_ref"]
    assert opened == [str(api.journal_dir / (created["job_ref"] + ".json"))] and enumerated == [str(api.journal_dir)]
    invalid = recovery.get("/", query_string={"reference": "not-a-maintenance-reference"})
    assert invalid.status_code == 400
    # A job reference with no record file is answered as not_recorded on BOTH warm and cold transport.
    missing = format(2000, "032x")
    response = api.get("/jobs/" + missing)
    assert response.status_code == 200 and response.get_json()["data"]["kind"] == "not_recorded"
    result = recovery.get("/api/workbench/v1/system/jobs/" + missing)
    assert result.status_code == 200 and result.json["data"]["kind"] == "not_recorded"


def test_a_corrupt_journal_file_on_disk_is_unconfirmed_while_a_mistyped_query_stays_an_input_error(tmp_path):
    """磁盘上的维护记录文件截断损坏时回答 503（不能确认结果），不是用户输错（400）；用户查错编号仍是 400。"""
    from werkzeug.test import Client
    from werkzeug.wrappers import Response

    from web.bootstrap.workbench_system_restore import make_workbench_system_restore_recovery_app

    api = SystemTestAPI(tmp_path)
    corrupt_job = "c" * 32
    (api.journal_dir / (corrupt_job + ".json")).write_bytes(b'{"version":2,"request_key"')
    with pytest.raises(WorkbenchCommandRejected) as admission:
        api.journal().admission()
    assert (admission.value.code, admission.value.status) == ("maintenance_unconfirmed", 503)
    with pytest.raises(RuntimeError, match="维护记录不是严格的 UTF-8 JSON"):
        assert_system_maintenance_ready(str(api.database), str(api.journal_dir))
    recovery = Client(make_workbench_system_restore_recovery_app(str(api.database), str(api.journal_dir),
                                                              logging.getLogger(__name__), job_ref=None), Response)
    result = recovery.get("/api/workbench/v1/system/jobs/" + corrupt_job)
    assert result.status_code == 503 and result.json["error"]["code"] == "maintenance_unconfirmed"
    page = recovery.get("/", query_string={"reference": corrupt_job})
    assert page.status_code == 503 and "维护记录损坏或读不出来，不能确认这次恢复的结果" in page.get_data(as_text=True)
    mistyped = recovery.get("/api/workbench/v1/system/jobs/short")
    assert mistyped.status_code == 400 and mistyped.json["error"]["code"] == "invalid_input"
    assert recovery.get("/", query_string={"reference": "short"}).status_code == 400


def _fail_directory_close(monkeypatch, directory, when):
    """Closing the journal directory's descriptor reports EIO once ``when()`` holds; the descriptor is still released."""
    real_open, real_close, opened = os.open, os.close, set()
    target = os.path.realpath(str(directory))

    def tracking_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if os.path.realpath(os.fspath(path)) == target:
            opened.add(fd)
        return fd

    def failing_close(fd):
        real_close(fd)
        if fd in opened:
            opened.discard(fd)
            if when():
                raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "close", failing_close)


def _warnings(caplog):
    return [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]


@pytest.mark.parametrize("cleanup", ["removed", "removal_fails"])
def test_a_journal_write_that_fails_before_publishing_keeps_the_previous_record_and_no_temporary_file(
        tmp_path, monkeypatch, caplog, cleanup):
    from core.services.workbench.facts import system_journal as journal_module

    directory = tmp_path / "write.db.system-journal"
    directory.mkdir()
    journal = SystemMaintenanceJournal(str(directory), str(tmp_path / "write.db"))
    scope = journal.admission()
    row = journal.begin("create", database_scope=scope, now=datetime.now())
    saved_path = directory / (row["job_ref"] + ".json")
    saved, before = saved_path.read_bytes(), dict(row)

    def full_disk(_fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    def failing_remove(_path, **_kwargs):
        raise OSError(errno.EIO, "Input/output error")

    with monkeypatch.context() as patch, caplog.at_level(logging.WARNING), pytest.raises(OSError) as error:
        patch.setattr(os, "fsync", full_disk)
        if cleanup == "removal_fails":
            patch.setattr(journal_module, "remove_fixed_file", failing_remove)
        journal.record(row, "succeeded", now=datetime.now(), code="backup_verified")
    # The write's own error surfaces, never one from cleaning up after it.
    assert error.value.errno == errno.ENOSPC
    assert saved_path.read_bytes() == saved and row == before and journal.lookup_job(row["job_ref"]) == before
    leftovers = sorted(path.name for path in directory.iterdir() if path.name.endswith(".tmp"))
    if cleanup == "removed":
        assert leftovers == [] and _warnings(caplog) == []
    else:
        assert len(leftovers) == 1 and _warnings(caplog) == ["维护记录临时文件没有删掉：" + str(directory / leftovers[0])]


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot open a directory for fsync")
def test_a_published_journal_record_is_kept_when_the_directory_sync_fails(tmp_path, monkeypatch, caplog):
    database = str(tmp_path / "sync.db")
    directory = tmp_path / "sync.db.system-journal"
    directory.mkdir()
    journal = SystemMaintenanceJournal(str(directory), database)
    scope = journal.admission()
    row = journal.begin("create", database_scope=scope, now=datetime.now())
    _fail_directory_close(monkeypatch, directory, lambda: True)
    with caplog.at_level(logging.WARNING):
        assert journal.record(row, "succeeded", now=datetime.now(), code="backup_verified") is row
    # Published by the replace: memory and a new reader see the same record.
    assert row["state"] == "succeeded" and row["history"][-1]["state"] == "succeeded"
    assert same(journal.lookup_job(row["job_ref"]), row)
    assert same(SystemMaintenanceJournal(str(directory), database).lookup_job(row["job_ref"]), row)
    assert _warnings(caplog) == ["维护记录已写入，但维护目录没有同步到磁盘：" + str(directory)]


def test_restoring_phase_write_failure_reports_failed_unchanged_and_persistent_failure_escalates_to_host(
    tmp_path, db_path, monkeypatch
):
    # 1) 偶发失败（仅 restoring 阶段写失败，终态 failed 可写）：原库未动，直接返 failed / before_restore_backup_failed / unchanged，保留已登记保护副本。
    workspace, selected = _restore_workspace(tmp_path, db_path)
    row, admitted = _accept_selected_restore(workspace, selected)
    record = SystemMaintenanceJournal.record

    def transient_full_disk(journal, target_row, state, **values):
        if state == "restoring":
            raise OSError(errno.ENOSPC, "No space left on device")
        return record(journal, target_row, state, **values)

    monkeypatch.setattr(SystemMaintenanceJournal, "record", transient_full_disk)
    with closing(admitted.connection):
        result = workspace.finish_restore(
            row,
            admitted,
            audit=lambda **_values: False,
            confirm_host=lambda: None,
            publish_terminal=lambda replace_record, _updated: replace_record(),
        )
    assert (result["state"], result["terminal"], result["code"], result["database_origin"]) == (
        "failed", True, "before_restore_backup_failed", "unchanged"
    )
    # 保护副本保持登记并留在备份目录，不与回执脱节。
    assert (selected.parent / result["protection_filename"]).is_file()
    assert_system_maintenance_ready(str(db_path), workspace.journal.directory)

    # 2) 持续不可写（restoring 与 _finish 写终态 failed 均失败）：自然抛给外层宿主，由宿主写入 recovery_required / host_restore_unconfirmed。
    monkeypatch.setattr(SystemMaintenanceJournal, "record", record)
    persistent_root = tmp_path / "persistent"
    persistent_root.mkdir()
    second_workspace, second_selected = _restore_workspace(persistent_root, db_path)
    second_row, second_admitted = _accept_selected_restore(second_workspace, second_selected)

    def persistent_full_disk(journal, target_row, state, **values):
        if state in ("restoring", "failed"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return record(journal, target_row, state, **values)

    monkeypatch.setattr(SystemMaintenanceJournal, "record", persistent_full_disk)
    with closing(second_admitted.connection), pytest.raises(OSError) as err:
        second_workspace.finish_restore(
            second_row,
            second_admitted,
            audit=lambda **_values: False,
            confirm_host=lambda: None,
            publish_terminal=lambda replace_record, _updated: replace_record(),
        )
    assert err.value.errno == errno.ENOSPC
    assert (second_selected.parent / second_row["protection"]["filename"]).is_file()


def test_journal_io_lock_serializes_read_handle_with_replace_while_keeping_tmp_write_outside_lock(
    tmp_path, monkeypatch
):
    import core.services.workbench.facts.system_journal as journal_module

    database = str(tmp_path / "io_lock.db")
    directory = tmp_path / "io_lock.db.system-journal"
    directory.mkdir()
    writer = SystemMaintenanceJournal(str(directory), database)
    reader = SystemMaintenanceJournal(str(directory), database)

    pause_reads = threading.Event()
    read_entered = threading.Event()
    release_read = threading.Event()
    fsync_done = threading.Event()
    replace_started = threading.Event()
    fsync_saw_lock_held = []
    original_open_read = journal_module.open_fixed_file_for_read_binary
    original_replace = os.replace
    original_fsync = os.fsync

    class PausedReaderStream:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            read_entered.set()
            assert release_read.wait(timeout=5)
            return self._inner.__enter__()

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

    def observed_open_read(path):
        stream = original_open_read(path)
        return PausedReaderStream(stream) if pause_reads.is_set() else stream

    def observed_fsync(fd):
        # 写临时文件与 fsync 必须留在 _JOURNAL_IO_LOCK 锁外；跳过 POSIX 目录 _sync_directory 的目录 fsync。
        is_file = stat.S_ISREG(os.fstat(fd).st_mode)
        if is_file:
            fsync_saw_lock_held.append(journal_module._JOURNAL_IO_LOCK.locked())
        result = original_fsync(fd)
        if is_file:
            fsync_done.set()
        return result

    def observed_replace(src, dst):
        replace_started.set()
        return original_replace(src, dst)

    monkeypatch.setattr(journal_module, "open_fixed_file_for_read_binary", observed_open_read)
    monkeypatch.setattr(os, "fsync", observed_fsync)
    monkeypatch.setattr(os, "replace", observed_replace)

    # 1) 单独写入时，写端自身在 os.fsync 期间绝不持有 _JOURNAL_IO_LOCK。
    writer_scope = writer.admission()
    row = writer.begin("create", database_scope=writer_scope, now=datetime.now())
    assert fsync_done.is_set()
    assert fsync_saw_lock_held == [False]

    # 2) 读线程持锁停在读句柄期间，写线程仍能完成临时文件写入与 os.fsync，但 os.replace 必须等待 _JOURNAL_IO_LOCK。
    fsync_done.clear()
    replace_started.clear()
    pause_reads.set()

    read_result = {}

    def run_read():
        read_result["row"] = reader.lookup_job(row["job_ref"])

    write_error = []

    def run_write():
        try:
            writer.record(row, "succeeded", now=datetime.now(), code="backup_verified")
        except BaseException as exc:
            write_error.append(exc)

    read_thread = threading.Thread(target=run_read)
    write_thread = threading.Thread(target=run_write)
    read_thread.start()
    assert read_entered.wait(timeout=5)
    write_thread.start()
    assert fsync_done.wait(timeout=5)
    assert fsync_saw_lock_held == [False, True]
    assert not replace_started.wait(timeout=0.05)
    pause_reads.clear()
    release_read.set()
    read_thread.join(timeout=5)
    write_thread.join(timeout=5)
    assert not read_thread.is_alive() and not write_thread.is_alive()
    assert write_error == []
    assert replace_started.is_set()
    assert read_result["row"]["state"] == "accepted"
    assert SystemMaintenanceJournal(str(directory), database).lookup_job(row["job_ref"])["state"] == "succeeded"


@pytest.mark.parametrize("exit_point", ["drain_timeout", "host_identity_changed", "scheduler_lock_held"])
def test_every_host_exit_after_acceptance_records_its_result(system_api, monkeypatch, exit_point):
    from core.services.scheduler.schedule_lock import RUN_SCHEDULE_LOCK
    from web.bootstrap.workbench_run_runtime_lock import RunRuntimeOwnershipError
    from web.bootstrap.workbench_system_restore import WorkbenchSystemRestoreHost

    system_api.backup()
    enable_restore(system_api)
    if exit_point == "drain_timeout":
        def fail_drain(self, lease, deadline):
            raise RuntimeError("Timed out draining active work before database restore.")

        monkeypatch.setattr(WorkbenchSystemRestoreHost, "_drain", fail_drain)
    elif exit_point == "host_identity_changed":
        def changed_host(self, lease):
            raise RunRuntimeOwnershipError("Restore host ownership/configuration is missing or changed")

        monkeypatch.setattr(WorkbenchSystemRestoreHost, "_confirm_host", changed_host)
    else:
        assert RUN_SCHEDULE_LOCK.acquire(blocking=False)
    try:
        response = system_api.file_action("restore")
    finally:
        if exit_point == "scheduler_lock_held":
            RUN_SCHEDULE_LOCK.release()
    assert response.status_code == 200, response.get_json()
    result = response.get_json()["data"]["operation"]
    expected = ("failed", "busy") if exit_point == "drain_timeout" else ("recovery_required", "host_restore_unconfirmed")
    assert (result["state"], result["code"]) == expected
    host_state = "restart_required" if exit_point == "drain_timeout" else "recovery_required"
    assert response.get_json()["data"]["host"]["state"] == host_state


def test_a_protection_copy_the_journal_cannot_register_is_withdrawn(system_api, monkeypatch):
    with closing(system_api.connect()) as conn, conn:
        conn.execute("INSERT INTO SystemConfig(config_key,config_value) VALUES('protection_marker','backed_up')")
    system_api.backup()
    with closing(system_api.connect()) as conn, conn:
        conn.execute("UPDATE SystemConfig SET config_value='current' WHERE config_key='protection_marker'")
    enable_restore(system_api)
    record = SystemMaintenanceJournal.record

    def full_disk(journal, row, state, **values):
        # The protection copy is already published when its registration reaches the full disk.
        if "protection" in values:
            raise OSError(errno.ENOSPC, "No space left on device")
        return record(journal, row, state, **values)

    monkeypatch.setattr(SystemMaintenanceJournal, "record", full_disk)
    backups_before = sorted(path.name for path in system_api.backups.iterdir())
    response = system_api.file_action("restore")
    assert response.status_code == 200, response.get_json()
    result = response.get_json()["data"]["operation"]
    assert (result["state"], result["code"], result["database_origin"], result["protection_filename"]) == (
        "failed", "before_restore_backup_failed", "unchanged", None)
    assert "restoring" not in [item["state"] for item in result["history"]]
    # The backup directory keeps no protection copy that the receipt does not name.
    assert sorted(path.name for path in system_api.backups.iterdir()) == backups_before
    with closing(system_api.connect()) as conn:
        assert conn.execute("SELECT config_value FROM SystemConfig WHERE config_key='protection_marker'").fetchone()[0] == "current"


def test_directory_sync_failure_after_the_recorded_result_never_overturns_a_verified_restore(system_api, monkeypatch):
    from core.models.workbench_system import TERMINAL_STATES

    if os.name == "nt":
        pytest.skip("Windows cannot open a directory for fsync")
    system_api.backup()
    enable_restore(system_api)

    def recorded():
        rows = system_api.journal().collection()
        return bool(rows) and rows[0]["state"] in TERMINAL_STATES

    # The disk fails only once the restore's result is on disk.
    _fail_directory_close(monkeypatch, system_api.journal_dir, recorded)
    response = system_api.file_action("restore")
    assert response.status_code == 200, response.get_json()
    result = response.get_json()["data"]["operation"]
    saved = system_api.journal().lookup_job(result["job_ref"])
    assert (result["state"], result["code"]) == (saved["state"], saved["code"]) == ("succeeded", "verified")
    assert [item["state"] for item in saved["history"]].count("recovery_required") == 0
    assert saved["database_origin"] == "selected_backup"
    assert response.get_json()["data"]["host"]["state"] == "restart_required"
    assert_system_maintenance_ready(str(system_api.database), str(system_api.journal_dir))


def test_runtime_identity_is_independent_of_shutdown_and_application_secrets(tmp_path, monkeypatch):
    from flask import Flask

    from web.runtime_host import runtime_identity

    app = Flask("system-runtime-identity")
    app.config.update(DATABASE_PATH=str(tmp_path / "runtime.db"), APS_RUNTIME_OWNER="source-content-test")
    first = runtime_identity(app)
    monkeypatch.setitem(app.config, "APS_RUNTIME_SHUTDOWN_TOKEN", "shutdown-secret-for-contract")
    monkeypatch.setitem(app.config, "SECRET_KEY", "application-secret-for-contract")
    assert runtime_identity(app) == first
    assert first["db_path"] == os.path.normcase(os.path.abspath(str(tmp_path / "runtime.db")))
    assert first["owner"] == "source-content-test" and len(first["instance_id"]) == 32 and first["started_at"]
    assert not {"db_path_hash", "shutdown_token", "SECRET_KEY"}.intersection(first)
    other = Flask("another-system-runtime-identity")
    other.config.update(app.config)
    assert runtime_identity(other)["instance_id"] != first["instance_id"]
    if os.name != "nt":
        alias = tmp_path / "runtime-alias"
        alias.symlink_to(tmp_path, target_is_directory=True)
        app.config["DATABASE_PATH"] = str(alias / "runtime.db")
        assert runtime_identity(app)["db_path"] == str(alias / "runtime.db")
        assert runtime_identity(app)["instance_id"] == first["instance_id"]


def test_a_failed_copy_onto_the_database_rolls_back_to_the_protection_copy(system_api, monkeypatch):
    from core.infrastructure import backup as backup_module

    with closing(system_api.connect()) as conn, conn:
        conn.execute("INSERT INTO SystemConfig(config_key,config_value) VALUES('rollback_marker','backed_up')")
    system_api.backup()
    with closing(system_api.connect()) as conn, conn:
        conn.execute("UPDATE SystemConfig SET config_value='original' WHERE config_key='rollback_marker'")
    enable_restore(system_api)
    database, read_only, open_database = os.path.abspath(str(system_api.database)), [], backup_module._open_database_file

    def read_only_first_overwrite(path, mode, **kwargs):
        # Once the protection copy exists, the first write connection onto the database opens read-only: that copy
        # fails with SQLite's own READONLY error, and the rollback writes through a normal connection.
        protected = any(item.name.endswith("_before_restore.db") for item in system_api.backups.iterdir())
        if os.path.abspath(path) == database and mode == "rw" and protected and not read_only:
            read_only.append(path)
            mode = "ro"
        return open_database(path, mode, **kwargs)

    monkeypatch.setattr(backup_module, "_open_database_file", read_only_first_overwrite)
    response = system_api.file_action("restore")
    assert response.status_code == 200, response.get_json()
    result = response.get_json()["data"]["operation"]
    assert read_only
    assert (result["state"], result["code"], result["database_origin"]) == (
        "rolled_back", "restore_failed_rolled_back", "protection_backup")
    assert [item["state"] for item in result["history"]] == [
        "accepted", "checking", "protecting", "protecting", "restoring", "rolling_back", "rolled_back"]
    assert response.get_json()["data"]["host"]["state"] == "restart_required"
    with closing(system_api.connect()) as conn:
        assert conn.execute("SELECT config_value FROM SystemConfig WHERE config_key='rollback_marker'").fetchone()[0] == "original"
    assert_system_maintenance_ready(str(system_api.database), str(system_api.journal_dir))


def test_a_database_held_by_another_connection_stops_the_copy_after_the_lock_wait_limit(tmp_path, db_path, monkeypatch):
    from core.infrastructure import backup as backup_module

    monkeypatch.setattr(backup_module, "COPY_LOCK_WAIT_SECONDS", 0.2)
    manager = BackupManager(db_path, str(tmp_path / "backups"), logger=logging.getLogger("system-copy-tests"))
    source_path = manager.backup(suffix="source")
    holder = sqlite3.connect(db_path, isolation_level=None)
    holder.execute("BEGIN")
    holder.execute("SELECT COUNT(*) FROM SchemaVersion").fetchone()
    try:
        # A reader keeps the database locked: without the limit SQLite's backup would retry every 250ms forever.
        with closing(sqlite3.connect(source_path)) as source, pytest.raises(sqlite3.OperationalError, match="被其他连接占用"):
            manager.overwrite(source)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    with closing(sqlite3.connect(source_path)) as source:
        manager.overwrite(source)


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="Windows 与 root 下 chmod 收不回文件写权限")
def test_a_database_that_stays_unwritable_records_a_failed_rollback_and_locks_maintenance(system_api, monkeypatch):
    system_api.backup()
    enable_restore(system_api)
    original = _database_dump(system_api)
    record = SystemMaintenanceJournal.record

    def unwritable_after_protection(journal, row, state, **values):
        saved = record(journal, row, state, **values)
        if "protection" in values:
            # The protection copy is registered; from here on the database file stays read-only.
            os.chmod(system_api.database, 0o444)
        return saved

    monkeypatch.setattr(SystemMaintenanceJournal, "record", unwritable_after_protection)
    try:
        result = system_api.file_action("restore").get_json()["data"]["operation"]
    finally:
        os.chmod(system_api.database, 0o644)
    assert (result["state"], result["code"], result["database_origin"]) == (
        "rollback_failed", "restore_failed_rollback_failed", "unconfirmed")
    assert result["protection_filename"]
    assert _database_dump(system_api) == original
    with pytest.raises(WorkbenchCommandRejected, match="还没有确认结果"):
        assert_system_maintenance_ready(str(system_api.database), str(system_api.journal_dir))
    assert system_api.get("/backups").status_code == 503
    assert system_api.read("/restore-host")["data"]["host"]["operations_available"] is False


def test_drain_timeout_before_restore_records_terminal_unchanged_and_does_not_lock_recovery(system_api, monkeypatch):
    from web.bootstrap.workbench_system_restore import WorkbenchSystemRestoreHost

    system_api.backup()
    enable_restore(system_api)

    def fail_drain(self, lease, deadline):
        raise RuntimeError("Timed out draining active work before database restore.")

    monkeypatch.setattr(WorkbenchSystemRestoreHost, "_drain", fail_drain)
    response = system_api.file_action("restore")
    assert response.status_code == 200, response.get_json()
    result = response.get_json()["data"]["operation"]
    assert result["state"] == "failed"
    assert result["code"] == "busy"
    assert result["database_origin"] == "unchanged"
    assert result["terminal"] is True
    assert result["restart_required"] is True
    assert_system_maintenance_ready(str(system_api.database), str(system_api.journal_dir))


def test_restore_drain_budget_includes_the_worker_claim_barrier(system_api, monkeypatch):
    """The drain budget starts before the worker's claim barrier: ``execute`` publishes shutdown once (``wait=False``),
    and ``_drain`` joins the worker directly with the remaining budget."""
    from web.bootstrap.workbench_request_lifecycle_state import MaintenanceOwner
    from web.bootstrap.workbench_run_runtime import WorkbenchRunRuntime

    system_api.backup()
    enable_restore(system_api)
    host = system_api.app.extensions["workbench_system_restore_host"]
    barrier, shutdown_waits, budgets = 0.2, [], []
    shutdown, join, drain = WorkbenchRunRuntime.shutdown, WorkbenchRunRuntime.join, MaintenanceOwner.drain

    def claim_held_shutdown(runtime, wait=True, timeout=None):
        shutdown_waits.append(wait)
        time.sleep(barrier)  # a claim transaction already running holds the barrier this long
        return shutdown(runtime, wait=wait, timeout=timeout)

    def recorded_join(runtime, timeout=None):
        if timeout is None or timeout > 0:
            budgets.append(timeout)
        return join(runtime, timeout=timeout)

    def recorded_drain(lease, wait=False, timeout=None):
        if wait:
            budgets.append(timeout)
        return drain(lease, wait=wait, timeout=timeout)

    monkeypatch.setattr(WorkbenchRunRuntime, "shutdown", claim_held_shutdown)
    monkeypatch.setattr(WorkbenchRunRuntime, "join", recorded_join)
    monkeypatch.setattr(MaintenanceOwner, "drain", recorded_drain)
    response = system_api.file_action("restore")
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["data"]["operation"]["state"] == "succeeded"
    assert shutdown_waits == [False]
    assert len(budgets) == 2 and all(budget <= host.timeout - barrier for budget in budgets), budgets


def test_restore_claim_barrier_timeout_and_exhausted_deadline_record_busy_without_hanging(system_api, monkeypatch):
    from web.bootstrap.workbench_request_lifecycle_state import MaintenanceOwner, WorkbenchRequestLifecycle

    gate = WorkbenchRequestLifecycle("/tmp/deadline-check.db")
    assert gate.shutdown(wait=True, timeout=0) is True
    assert gate.shutdown(wait=True, timeout=-0.01) is False

    with closing(system_api.connect()) as conn, conn:
        conn.execute("INSERT INTO SystemConfig(config_key,config_value) VALUES('claim_timeout_marker','backed_up')")
    system_api.backup()
    with closing(system_api.connect()) as conn, conn:
        conn.execute("UPDATE SystemConfig SET config_value='live' WHERE config_key='claim_timeout_marker'")
    enable_restore(system_api)
    host = system_api.app.extensions["workbench_system_restore_host"]
    runtime = system_api.app.extensions["workbench_run_runtime"]
    monkeypatch.setattr(host, "timeout", 0.08)

    drain_calls = []
    original_drain = MaintenanceOwner.drain

    def tracked_drain(lease, wait=False, timeout=None):
        drain_calls.append((wait, timeout))
        return original_drain(lease, wait=wait, timeout=timeout)

    monkeypatch.setattr(MaintenanceOwner, "drain", tracked_drain)

    # A slow claim transaction holds _claim_lock past host.timeout; execute and _stop_unconfirmed must not hang.
    assert runtime._claim_lock.acquire(timeout=1.0)
    try:
        started = time.monotonic()
        response = system_api.file_action("restore")
        elapsed = time.monotonic() - started
    finally:
        runtime._claim_lock.release()

    assert elapsed < 2.0
    assert response.status_code == 200, response.get_json()
    operation = response.get_json()["data"]["operation"]
    assert (operation["state"], operation["code"], operation["database_origin"]) == ("failed", "busy", "unchanged")
    assert response.get_json()["data"]["host"]["state"] == "restart_required"
    assert drain_calls == []
    with closing(system_api.connect()) as conn:
        assert conn.execute("SELECT config_value FROM SystemConfig WHERE config_key='claim_timeout_marker'").fetchone()[0] == "live"
    assert_system_maintenance_ready(str(system_api.database), str(system_api.journal_dir))


def test_restore_drain_overrun_past_deadline_refuses_overwrite(system_api, monkeypatch):
    from web.bootstrap.workbench_run_runtime import WorkbenchRunRuntime

    with closing(system_api.connect()) as conn, conn:
        conn.execute("INSERT INTO SystemConfig(config_key,config_value) VALUES('overrun_marker','backed_up')")
    system_api.backup()
    with closing(system_api.connect()) as conn, conn:
        conn.execute("UPDATE SystemConfig SET config_value='live' WHERE config_key='overrun_marker'")
    enable_restore(system_api)
    host = system_api.app.extensions["workbench_system_restore_host"]
    monkeypatch.setattr(host, "timeout", 0.05)
    original_join = WorkbenchRunRuntime.join

    def slow_join(runtime, timeout=None):
        result = original_join(runtime, timeout=timeout)
        if timeout is None or timeout > 0:
            time.sleep(0.08)
        return result

    monkeypatch.setattr(WorkbenchRunRuntime, "join", slow_join)
    response = system_api.file_action("restore")
    assert response.status_code == 200, response.get_json()
    operation = response.get_json()["data"]["operation"]
    assert (operation["state"], operation["code"], operation["database_origin"]) == ("failed", "busy", "unchanged")
    with closing(system_api.connect()) as conn:
        assert conn.execute("SELECT config_value FROM SystemConfig WHERE config_key='overrun_marker'").fetchone()[0] == "live"


def test_recovery_page_job_lookup_succeeds_when_another_journal_record_is_corrupt(tmp_path):
    from werkzeug.test import Client
    from werkzeug.wrappers import Response

    from web.bootstrap.workbench_system_restore import make_workbench_system_restore_recovery_app

    database, directory = tmp_path / "test.db", tmp_path / "journal"
    directory.mkdir()
    journal = SystemMaintenanceJournal(str(directory), str(database))
    scope = journal.admission()
    row = journal.begin("create", database_scope=scope, now=datetime.now())
    journal.record(row, "succeeded", now=datetime.now(), code="backup_verified")

    corrupt_job_ref = "0" * 32
    (directory / (corrupt_job_ref + ".json")).write_bytes(b'{"version":2,"corrupt')

    recovery = Client(
        make_workbench_system_restore_recovery_app(str(database), str(directory), logging.getLogger(__name__), job_ref=None),
        Response,
    )

    diagnostic = recovery.get("/", query_string={"reference": row["job_ref"], "download": "diagnostic"})
    assert diagnostic.status_code == 200
    payload = diagnostic.json
    assert payload is not None
    assert payload["history_error"] == "维护记录损坏或读不出来，这里无法列出记录。请不要再操作，联系维护人员。"
    assert payload["recent_records"] == []
    assert payload["query_error"] is None
    assert payload["result"]["operation"]["job_ref"] == row["job_ref"]
    assert payload["result"]["operation"]["state"] == "succeeded"

    html_page = recovery.get("/", query_string={"reference": row["job_ref"]})
    assert html_page.status_code == 503
    html = html_page.get_data(as_text=True)
    assert row["job_ref"] in html
    assert "维护记录损坏或读不出来，这里无法列出记录" in html
    assert "不能确认这次恢复的结果" not in html

    corrupt_query = recovery.get("/", query_string={"reference": corrupt_job_ref, "download": "diagnostic"})
    assert corrupt_query.status_code == 200
    corrupt_payload = corrupt_query.json
    assert corrupt_payload is not None
    assert corrupt_payload["result"] is None
    assert corrupt_payload["query_error"] == "维护记录损坏或读不出来，不能确认这次恢复的结果。系统已停下，请不要再操作，联系维护人员。"


def test_unexpected_system_failure_logs_the_request_ref_shown_to_the_user(tmp_path, monkeypatch, caplog):
    """系统工作区的未预期错误：日志记下的编号就是响应里的编号，原始异常留在日志里。"""
    from web.routes.workbench import system_reads

    def broken(*_args, **_kwargs):
        raise RuntimeError("maintenance records broke")

    api = SystemTestAPI(tmp_path)
    monkeypatch.setattr(system_reads, "maintenance_records", broken)
    with caplog.at_level(logging.ERROR):
        response = api.get("/backups")
    assert response.status_code == 500, response.get_data(as_text=True)
    assert response.headers["Cache-Control"] == "no-store"
    result = response.get_json()
    error = result["error"]
    assert result["committed"] is False and "request_key" not in error
    assert (error["code"], error["message"]) == ("storage_failure", messages.FAILURE)
    record, = [item for item in caplog.records if item.getMessage().startswith("系统工作区请求失败")]
    assert record.getMessage() == "系统工作区请求失败 endpoint=system_test.system_backups_read request_ref=" + error["request_ref"]
    assert isinstance(record.exc_info[1], RuntimeError)


def test_unexpected_file_workspace_failure_returns_500_storage_failure(tmp_path, monkeypatch):
    """系统文件维护接口未预期失败时返回 500 storage_failure，不返回弱网未知态。"""
    from web.routes.workbench import system_actions

    def broken(*_args, **_kwargs):
        raise RuntimeError("file workspace broke")

    api = SystemTestAPI(tmp_path)
    monkeypatch.setattr(system_actions, "_file_service", broken)
    response = api.file_action("create")
    assert response.status_code == 500, response.get_data(as_text=True)
    result = response.get_json()
    error = result["error"]
    assert result["committed"] is False
    assert (error["code"], error["message"]) == ("storage_failure", messages.FAILURE)
    assert "result_target" not in error


@pytest.mark.parametrize(("key", "value"), [("auto_backup_keep_days", 366), ("auto_log_cleanup_interval_minutes", 0),
                                            ("auto_backup_enabled", "on")])
def test_config_save_rejection_points_at_the_setting_key(system_api, key, value):
    config = system_api.read("/config")["data"]
    with closing(system_api.connect()) as conn:
        before = [tuple(row) for row in conn.execute("SELECT * FROM SystemConfig ORDER BY rowid")]
    response = system_api.post("/config/save", {**config["values"], key: value}, config["write_context"]["write_token"])
    assert response.status_code == 422, response.get_data(as_text=True)
    error = response.get_json()["error"]
    message = "维护设置里有一项填写不对，这次保存没有生效。请检查开关和天数、分钟数后重新保存。"
    assert (error["code"], error["message"], error["fields"]) == ("invalid_input", message, [{"path": key, "message": message}])
    with closing(system_api.connect()) as conn:
        assert [tuple(row) for row in conn.execute("SELECT * FROM SystemConfig ORDER BY rowid")] == before


_BAD_DATE = "筛选日期填写不对，请按 2026-09-13 这样填写。"
_BAD_PAGE = "翻页位置已失效，请回到第 1 页重新查询。"


@pytest.mark.parametrize(("query", "status", "message"), [
    ({"start": "\uff12\uff10\uff12\uff16-10-16"}, 422, _BAD_DATE),
    ({"end": "2026-10-1\uff16"}, 422, _BAD_DATE),
    ({"page": "1\uff10"}, 400, _BAD_PAGE),
    ({"page_size": "1\uff10"}, 400, _BAD_PAGE),
])
def test_log_filters_reject_full_width_digits_in_dates_and_page_numbers(system_api, query, status, message):
    """Python 的 \\d 和 strptime 都认全角数字：全角日期会按字符串比较筛错，全角页码会被 int() 读成别的页。"""
    response = system_api.get("/logs", **query)
    assert response.status_code == status, response.get_data(as_text=True)
    error = response.get_json()["error"]
    assert (error["code"], error["message"]) == ("invalid_input", message)


def test_unsaved_system_config_keys_use_conservative_defaults(tmp_path):
    from core.services.system.system_config_service import SystemConfigService

    api = SystemTestAPI(tmp_path)
    with closing(api.connect()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM SystemConfig").fetchone()[0] == 0
        snapshot, stored = SystemConfigService(conn).snapshot_with_storage(9)
    assert stored == {}
    assert (snapshot.auto_backup_enabled, snapshot.auto_backup_cleanup_enabled, snapshot.auto_log_cleanup_enabled) == ("no", "no", "no")
    assert (snapshot.auto_backup_interval_minutes, snapshot.auto_backup_keep_days,
            snapshot.auto_backup_cleanup_interval_minutes, snapshot.auto_log_cleanup_keep_days,
            snapshot.auto_log_cleanup_interval_minutes) == (60, 9, 1440, 30, 60)


@pytest.mark.parametrize(("config_key", "corrupt_value"), [
    ("auto_backup_enabled", b"yes"),
    ("auto_backup_interval_minutes", "not-an-int"),
])
def test_system_overview_isolates_corrupt_config_section_and_returns_200(system_api, config_key, corrupt_value):
    """单条维护配置存成 BLOB 或坏整数时，系统概况接口仍返回 200 且仅 config 分区报错，其余诊断分区正常。"""
    with closing(system_api.connect()) as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO SystemConfig(config_key, config_value) VALUES (?, ?)",
            (config_key, corrupt_value),
        )
    response = system_api.client.get("/api/workbench/v1/system/overview")
    assert response.status_code == 200, response.get_data(as_text=True)
    data = response.get_json()["data"]
    assert data["config"]["state"] == "error"
    assert data["config"]["error"]["code"] == "ValueError"
    assert data["database"]["state"] == "available"
    assert data["backups"]["state"] in ("available", "empty")
    assert data["logs"]["state"] in ("available", "empty")
    assert data["maintenance"]["state"] in ("available", "empty")


def test_restore_preflight_readiness_rejects_unready_host_before_admitting_backup(system_api, monkeypatch):
    """宿主已停止时，前置 check_ready 在 guard 与整库 admit_backup 之前即以 busy 拒绝，不触碰备份文件也不置 recovery_required。"""
    from core.services.workbench.system import files

    system_api.backup()
    enable_restore(system_api)
    system_api.app.extensions["workbench_run_runtime"].shutdown(wait=False)
    admitted_calls = []

    def fail_if_admit_called(path):
        admitted_calls.append(path)
        raise AssertionError("admit_backup must not run when host is already unready")

    monkeypatch.setattr(files, "admit_backup", fail_if_admit_called)
    response = system_api.file_action("restore")
    assert response.status_code == 503 and response.get_json()["error"]["code"] == "busy"
    assert admitted_calls == []
    assert system_api.journal().collection() == []
    assert system_api.app.extensions["workbench_system_restore_host"].static_status()["state"] == "ready"


@pytest.mark.parametrize("terminal_write_fails", [False, True])
def test_rollback_proceeds_even_when_rolling_back_journal_write_raises_oserror(
    system_api, monkeypatch, caplog, terminal_write_fails
):
    """恢复覆盖失败后，写 rolling_back 阶段记录遇 OSError 仅告警且绝不中断回滚：磁盘库必还原到保护副本。"""
    from core.infrastructure import backup as backup_module

    with closing(system_api.connect()) as conn, conn:
        conn.execute("INSERT INTO SystemConfig(config_key,config_value) VALUES('rb_journal_marker','backed_up')")
    system_api.backup()
    with closing(system_api.connect()) as conn, conn:
        conn.execute("UPDATE SystemConfig SET config_value='original' WHERE config_key='rb_journal_marker'")
    enable_restore(system_api)

    database, read_only, open_database = os.path.abspath(str(system_api.database)), [], backup_module._open_database_file

    def read_only_first_overwrite(path, mode, **kwargs):
        protected = any(item.name.endswith("_before_restore.db") for item in system_api.backups.iterdir())
        if os.path.abspath(path) == database and mode == "rw" and protected and not read_only:
            read_only.append(path)
            mode = "ro"
        return open_database(path, mode, **kwargs)

    real_record = SystemMaintenanceJournal.record

    def failing_rollback_journal(journal, row, state, **values):
        if state == "rolling_back":
            raise OSError(errno.ENOSPC, "No space left on device")
        if terminal_write_fails and state == "rolled_back":
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_record(journal, row, state, **values)

    monkeypatch.setattr(backup_module, "_open_database_file", read_only_first_overwrite)
    monkeypatch.setattr(SystemMaintenanceJournal, "record", failing_rollback_journal)

    with caplog.at_level(logging.WARNING):
        response = system_api.file_action("restore")
    assert read_only
    assert response.status_code == 200, response.get_json()
    result = response.get_json()["data"]["operation"]
    assert any("未能写入还原中维护记录，将继续还原保护副本" in msg for msg in _warnings(caplog))
    # 无论终态日志是否落盘，磁盘数据库都已切实还原到保护副本。
    with closing(system_api.connect()) as conn:
        assert conn.execute("SELECT config_value FROM SystemConfig WHERE config_key='rb_journal_marker'").fetchone()[0] == "original"
    if not terminal_write_fails:
        assert (result["state"], result["code"], result["database_origin"]) == (
            "rolled_back", "restore_failed_rolled_back", "protection_backup")
        assert response.get_json()["data"]["host"]["state"] == "restart_required"
    else:
        assert (result["state"], result["code"], result["database_origin"]) == (
            "recovery_required", "host_restore_unconfirmed", "unconfirmed")
        assert response.get_json()["data"]["host"]["state"] == "recovery_required"


def test_backup_manager_init_failure_during_restore_reports_protection_failed_unchanged(system_api, monkeypatch):
    """BackupManager 构造（如 os.makedirs）失败纳入保护副本阶段异常边界：原库未动，不误标 recovery_required。"""
    from core.services.workbench.system import files

    with closing(system_api.connect()) as conn, conn:
        conn.execute("INSERT INTO SystemConfig(config_key,config_value) VALUES('init_fail_marker','backed_up')")
    system_api.backup()
    with closing(system_api.connect()) as conn, conn:
        conn.execute("UPDATE SystemConfig SET config_value='live' WHERE config_key='init_fail_marker'")
    enable_restore(system_api)

    def broken_manager(*_args, **_kwargs):
        raise OSError(errno.EACCES, "backup dir unavailable")

    monkeypatch.setattr(files, "BackupManager", broken_manager)
    response = system_api.file_action("restore")
    assert response.status_code == 200, response.get_json()
    result = response.get_json()["data"]["operation"]
    assert (result["state"], result["code"], result["database_origin"]) == (
        "failed", "before_restore_backup_failed", "unchanged")
    assert response.get_json()["data"]["host"]["state"] == "restart_required"
    with closing(system_api.connect()) as conn:
        assert conn.execute("SELECT config_value FROM SystemConfig WHERE config_key='init_fail_marker'").fetchone()[0] == "live"
    assert_system_maintenance_ready(str(system_api.database), str(system_api.journal_dir))


def test_journal_lookup_job_reads_recorded_step(tmp_path):
    database = tmp_path / "cache_isolation.db"
    directory = tmp_path / "cache_isolation.db.system-journal"
    directory.mkdir()
    writer = SystemMaintenanceJournal(str(directory), str(database))
    writer_scope = writer.admission()
    row = writer.begin("create", database_scope=writer_scope, now=datetime(2026, 11, 1, 8, 0))
    writer.record(row, "succeeded", now=datetime(2026, 11, 1, 8, 2), code="backup_verified", message="step-2")
    third = SystemMaintenanceJournal(str(directory), str(database)).lookup_job(row["job_ref"])
    assert third is not None and third["state"] == "succeeded" and third["message"] == "step-2"


def test_unexpected_internal_error_during_restore_escalates_to_host_instead_of_storage_failure(system_api, monkeypatch):
    system_api.backup()
    enable_restore(system_api)

    def unexpected_bug(_manager, _source):
        raise TypeError("unexpected internal programming bug")

    monkeypatch.setattr(BackupManager, "overwrite", unexpected_bug)
    response = system_api.file_action("restore")
    assert response.status_code == 200, response.get_json()
    result = response.get_json()["data"]["operation"]
    assert (result["state"], result["code"], result["database_origin"]) == (
        "recovery_required",
        "host_restore_unconfirmed",
        "unconfirmed",
    )
    assert response.get_json()["data"]["host"]["state"] == "recovery_required"


def test_concurrent_backup_download_and_delete_serialize_on_backup_file_io_lock(system_api, monkeypatch):
    """MINOR 8：按路径细粒度 backup_file_io_lock 串行同文件下载与删除且等待期不占维护锁（宿主维持 200 ready），
    同时下载备份 A 完全不阻塞删除无关备份 B；SQLite 复制留在锁外，os.replace 与自动清理持路径锁且引用计数清零。"""
    from contextlib import contextmanager

    from core.infrastructure import backup as backup_module
    from core.infrastructure import maintenance_lock
    from core.services.system.maintenance import cleanup_task
    from core.services.workbench.system import files as files_module
    from web.routes.workbench import system_backup_export as export_module

    seed_mgr = BackupManager(str(system_api.database), str(system_api.backups), logger=logging.getLogger(__name__))
    backup_a = Path(seed_mgr.backup("a_target"))
    backup_b = Path(seed_mgr.backup("b_other"))
    page = system_api.read("/backups")
    rows_by_name = {row["filename"]: row for row in page["data"]["rows"] if row["record_kind"] == "backup_file"}
    selected_a = rows_by_name[backup_a.name]
    selected_b = rows_by_name[backup_b.name]

    def _is_path_locked(path: Path) -> bool:
        key = backup_module._backup_file_lock_key(str(path))
        with backup_module._BACKUP_FILE_IO_LOCKS_GUARD:
            return key in backup_module._BACKUP_FILE_IO_LOCKS

    download_in_lock = threading.Event()
    release_download = threading.Event()
    delete_a_waiting_lock = threading.Event()
    delete_a_entered_remove = threading.Event()
    remove_saw_lock_held = []
    order = []

    real_open_read = export_module.open_fixed_file_for_read_binary_with_stat
    real_remove = files_module.remove_fixed_file
    real_file_lock = backup_module.backup_file_io_lock
    key_a = backup_module._backup_file_lock_key(str(backup_a))

    def paused_open_read(path):
        assert _is_path_locked(Path(path))
        download_in_lock.set()
        assert release_download.wait(timeout=5)
        result = real_open_read(path)
        order.append("download_a_done")
        return result

    @contextmanager
    def observed_file_lock(path):
        if backup_module._backup_file_lock_key(path) == key_a and download_in_lock.is_set():
            delete_a_waiting_lock.set()
        with real_file_lock(path):
            yield

    def observed_remove(path, *, missing_ok=True):
        remove_saw_lock_held.append((Path(path).name, _is_path_locked(Path(path))))
        order.append("delete_remove:" + Path(path).name)
        if Path(path).name == backup_a.name:
            delete_a_entered_remove.set()
        return real_remove(path, missing_ok=missing_ok)

    from web.routes.workbench import system_actions as actions_module

    monkeypatch.setattr(export_module, "open_fixed_file_for_read_binary_with_stat", paused_open_read)
    monkeypatch.setattr(actions_module, "backup_file_io_lock", observed_file_lock)
    monkeypatch.setattr(files_module, "remove_fixed_file", observed_remove)

    download_box = {}
    delete_a_box = {}

    def run_download_a():
        with system_api.app.test_client() as client:
            download_box["response"] = client.get(
                "/api/workbench/v1/system/backups/" + selected_a["backup_ref"] + "/download",
                query_string={"snapshot_ref": page["meta"]["snapshot_ref"]},
            )

    def run_delete_a():
        with system_api.app.test_client() as client:
            delete_a_box["response"] = client.post(
                "/api/workbench/v1/system/backups/delete",
                json={
                    "write_token": selected_a["write_context"]["write_token"],
                    "input": {"backup_ref": selected_a["backup_ref"]},
                },
            )

    t_download = threading.Thread(target=run_download_a)
    t_delete_a = threading.Thread(target=run_delete_a)
    t_download.start()
    try:
        assert download_in_lock.wait(timeout=5)
        # 1. 下载 A 持锁期间，删除无关备份 B 零阻塞立即完成。
        with system_api.app.test_client() as client_b:
            delete_b_resp = client_b.post(
                "/api/workbench/v1/system/backups/delete",
                json={
                    "write_token": selected_b["write_context"]["write_token"],
                    "input": {"backup_ref": selected_b["backup_ref"]},
                },
                buffered=True,
            )
            try:
                assert delete_b_resp.status_code == 200, delete_b_resp.get_json()
                assert delete_b_resp.get_json()["data"]["operation"]["state"] == "succeeded"
            finally:
                delete_b_resp.close()
        assert not backup_b.exists()

        # 2. 删除同文件 A 在进入 maintenance_window 之前等待路径锁：等待期间宿主维持 200 ready，无维护锁 503。
        t_delete_a.start()
        assert delete_a_waiting_lock.wait(timeout=5)
        assert not delete_a_entered_remove.is_set()
        assert not maintenance_lock.has_active_maintenance_lock(str(system_api.database))
        with system_api.app.test_client() as probe_client:
            host_probe = probe_client.get("/api/workbench/v1/system/restore-host", buffered=True)
            try:
                assert host_probe.status_code == 200
                assert host_probe.get_json()["data"]["host"]["state"] == "ready"
            finally:
                host_probe.close()
            backups_probe = probe_client.get("/api/workbench/v1/system/backups", buffered=True)
            try:
                assert backups_probe.status_code == 200
            finally:
                backups_probe.close()
    finally:
        release_download.set()
        t_download.join(timeout=5)
        if t_delete_a.ident is not None:
            t_delete_a.join(timeout=5)
    assert not t_download.is_alive() and not t_delete_a.is_alive()

    assert download_box["response"].status_code == 200
    assert download_box["response"].data.startswith(b"SQLite format 3\x00")
    delete_a_payload = delete_a_box["response"].get_json()
    assert delete_a_box["response"].status_code == 200, delete_a_payload
    assert delete_a_payload["data"]["operation"]["state"] == "succeeded"
    assert delete_a_payload["data"]["operation"]["code"] == "deleted"
    assert order == ["delete_remove:" + backup_b.name, "download_a_done", "delete_remove:" + backup_a.name]
    assert remove_saw_lock_held == [(backup_b.name, True), (backup_a.name, True)]
    assert not backup_a.exists()
    assert system_api.read("/restore-host")["data"]["host"]["state"] == "ready"
    with backup_module._BACKUP_FILE_IO_LOCKS_GUARD:
        assert backup_module._BACKUP_FILE_IO_LOCKS == {}

    # 3. 验证自动轮转清理与备份发布 os.replace 同样持路径锁，而 SQLite 复制留在锁外，且固定保底 MIN_KEEP_BACKUPS = 3 生效。
    copy_lock_states = []
    replace_lock_states = []
    cleanup_lock_states = []
    real_copy = backup_module._copy_to_rollback_snapshot
    real_replace = backup_module.os.replace
    real_cleanup_remove = cleanup_task.remove_fixed_file

    def tracked_copy(src, dst):
        with backup_module._BACKUP_FILE_IO_LOCKS_GUARD:
            copy_lock_states.append(bool(backup_module._BACKUP_FILE_IO_LOCKS))
        return real_copy(src, dst)

    def tracked_replace(src, dst):
        replace_lock_states.append(_is_path_locked(Path(dst)))
        return real_replace(src, dst)

    def tracked_cleanup_remove(path, *, missing_ok=True):
        cleanup_lock_states.append(_is_path_locked(Path(path)))
        return real_cleanup_remove(path, missing_ok=missing_ok)

    monkeypatch.setattr(backup_module, "_copy_to_rollback_snapshot", tracked_copy)
    monkeypatch.setattr(backup_module.os, "replace", tracked_replace)
    monkeypatch.setattr(cleanup_task, "remove_fixed_file", tracked_cleanup_remove)

    mgr = BackupManager(str(system_api.database), str(system_api.backups), logger=logging.getLogger(__name__))
    oldest = Path(mgr.backup(suffix="0_oldest"))
    kept = [Path(mgr.backup(suffix=f"{index}_keep")) for index in range(1, 4)]
    assert copy_lock_states == [False, False, False, False]
    assert replace_lock_states == [True, True, True, True]

    future_now = datetime.now() + timedelta(days=2)

    class FutureClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return future_now

    monkeypatch.setattr(cleanup_task, "datetime", FutureClock)
    removed, meta = cleanup_task.cleanup_backups_with_limit(str(system_api.backups), keep_days=1, max_delete=10)
    assert removed == 1
    assert meta["min_keep"] == backup_module.MIN_KEEP_BACKUPS == 3
    assert meta["kept_recent_count"] == 3
    assert cleanup_lock_states == [True]
    assert not oldest.exists()
    assert all(path.exists() for path in kept)
    with backup_module._BACKUP_FILE_IO_LOCKS_GUARD:
        assert backup_module._BACKUP_FILE_IO_LOCKS == {}


def test_delete_backup_occupied_by_external_process_records_terminal_failed_and_keeps_host_ready(system_api, monkeypatch):
    """外部占用导致删除抛 OSError 时直接落终态 failed/delete_failed 且宿主维持 ready。"""
    from core.services.workbench.system import files as files_module

    backup_path = Path(system_api.backup())
    selected = system_api.selected()
    enable_restore(system_api)

    def occupied_remove(_path, *, missing_ok=False):
        raise PermissionError(errno.EACCES, "backup file occupied by external process")

    monkeypatch.setattr(files_module, "remove_fixed_file", occupied_remove)
    response = system_api.file_action("delete", selected)
    assert response.status_code == 200, response.get_json()
    operation = response.get_json()["data"]["operation"]
    assert (operation["state"], operation["code"], operation["terminal"]) == ("failed", "delete_failed", True)
    assert "文件仍保留在原处" in operation["message"]
    assert backup_path.exists()
    host = system_api.read("/restore-host")["data"]["host"]
    assert (host["state"], host["operations_available"]) == ("ready", True)
    assert_system_maintenance_ready(str(system_api.database), str(system_api.journal_dir))

    # OD13：删除阶段命中 FileNotFoundError 也并入统一 failed/delete_failed 文案（不再升级 recovery_required），
    # 且仅在路由外层加锁一次、内层 _perform_file 不再重复加锁。
    from contextlib import contextmanager

    from core.infrastructure import backup as backup_module
    from web.routes.workbench import system_actions as actions_module

    lock_entries = []
    real_lock = backup_module.backup_file_io_lock

    @contextmanager
    def counted_lock(path):
        lock_entries.append(path)
        with real_lock(path):
            yield

    def missing_remove(_path, *, missing_ok=False):
        raise FileNotFoundError(errno.ENOENT, "backup vanished")

    selected_again, = [row for row in system_api.read("/backups")["data"]["rows"] if row["record_kind"] == "backup_file"]
    with monkeypatch.context() as patch:
        patch.setattr(actions_module, "backup_file_io_lock", counted_lock)
        patch.setattr(files_module, "backup_file_io_lock", counted_lock)
        patch.setattr(files_module, "remove_fixed_file", missing_remove)
        missing_resp = system_api.file_action("delete", selected_again)
    assert missing_resp.status_code == 200, missing_resp.get_json()
    missing_op = missing_resp.get_json()["data"]["operation"]
    assert (missing_op["state"], missing_op["code"], missing_op["terminal"]) == ("failed", "delete_failed", True)
    assert "已不存在" in missing_op["message"]
    assert len(lock_entries) == 1
    assert system_api.read("/restore-host")["data"]["host"]["state"] == "ready"


@pytest.mark.parametrize("action", ["create", "delete", "restore"])
def test_system_file_action_pre_window_token_rejection_never_acquires_maintenance_window(
    system_api, monkeypatch, action
):
    """MINOR 7：create/delete/restore 过期、错动作或不匹配的 write_token/backup_ref 在进维护锁前直接返 409 stale_write，绝不写 .maintenance.lock。"""
    from core.services.workbench.system import files as files_module

    system_api.backup()
    enable_restore(system_api)
    page = system_api.read("/backups")
    selected, = [row for row in page["data"]["rows"] if row["record_kind"] == "backup_file"]
    create_token = page["data"]["create_context"]["write_token"]

    def forbid_window(*_args, **_kwargs):
        raise AssertionError("锁前预准入失败时绝不能抢占 maintenance_window")

    with monkeypatch.context() as patch:
        patch.setattr(files_module, "maintenance_window", forbid_window)
        if action == "create":
            bad_bodies = [
                {"write_token": "expired-create-token", "input": {}},
                {"write_token": selected["write_context"]["write_token"], "input": {}},
            ]
        else:
            bad_bodies = [
                {"write_token": "expired-file-token", "input": {"backup_ref": selected["backup_ref"]}},
                {"write_token": create_token, "input": {"backup_ref": selected["backup_ref"]}},
                {"write_token": selected["write_context"]["write_token"], "input": {"backup_ref": "mismatched-ref"}},
            ]
        for body in bad_bodies:
            resp = system_api.client.post("/api/workbench/v1/system/backups/" + action, json=body)
            assert resp.status_code == 409, resp.get_data(as_text=True)
            assert resp.get_json()["error"]["code"] == "stale_write"
    assert system_api.journal().collection() == []
    assert system_api.read("/restore-host")["data"]["host"]["state"] == "ready"


def test_has_active_maintenance_lock_is_pure_read_and_never_deletes_stale_lock(tmp_path, monkeypatch):
    """纯读维护锁观察零磁盘写副作用：陈旧锁返 False 不删文件，活跃锁与读取异常 Fail-Closed 返 True。"""
    from core.infrastructure import maintenance_lock

    db_path = tmp_path / "pure_read.db"
    db_path.write_bytes(b"")
    lock_path = Path(str(db_path.resolve()) + ".maintenance.lock")

    assert maintenance_lock.has_active_maintenance_lock(str(db_path)) is False
    assert not lock_path.exists()

    # 活跃锁 -> True
    lock_path.write_text(f"pid={os.getpid()} action=backup ts={datetime.now().isoformat()}", encoding="utf-8")
    assert maintenance_lock.has_active_maintenance_lock(str(db_path)) is True

    # 超龄且进程已退出的陈旧锁 -> False，且绝不删除锁文件
    stale_ts = (datetime.now() - timedelta(seconds=600)).isoformat()
    lock_path.write_text(f"pid=99999999 action=backup ts={stale_ts}", encoding="utf-8")
    monkeypatch.setattr(maintenance_lock, "_pid_exists", lambda _pid: False)
    assert maintenance_lock.has_active_maintenance_lock(str(db_path)) is False
    assert lock_path.exists()

    # 锁文件不可读 -> Fail-Closed 返回 True 且不删文件
    def deny_read(_path):
        raise PermissionError(errno.EACCES, "denied")

    monkeypatch.setattr(maintenance_lock, "read_fixed_bytes", deny_read)
    assert maintenance_lock.has_active_maintenance_lock(str(db_path)) is True
    assert lock_path.exists()


def test_parallel_system_overview_restore_host_and_backups_never_503_or_touch_lock(system_api, monkeypatch):
    """系统管理并行刷新 /overview + /restore-host + /backups 零 503 卡死，纯读不写维护锁文件且宿主不持长生命周期 journal。"""
    from web.bootstrap import workbench_system_restore as restore_module

    system_api.backup()
    enable_restore(system_api)
    host = system_api.app.extensions["workbench_system_restore_host"]
    assert not hasattr(host, "journal")
    original_journal_dir = host.journal_dir
    lock_path = Path(host.db_path + ".maintenance.lock")

    def forbid_maintenance_window(*_args, **_kwargs):
        raise AssertionError("纯读刷新不应获取写维护锁")

    monkeypatch.setattr(restore_module, "maintenance_window", forbid_maintenance_window)

    paths = [
        "/api/workbench/v1/system/overview",
        "/api/workbench/v1/system/restore-host",
        "/api/workbench/v1/system/backups",
        "/api/workbench/v1/system/backups",
        "/api/workbench/v1/system/restore-host",
        "/api/workbench/v1/system/overview",
    ]

    def fetch(path):
        with system_api.app.test_client() as client:
            resp = client.get(path)
            return path, resp.status_code, resp.get_json()

    with ThreadPoolExecutor(max_workers=len(paths)) as pool:
        results = list(pool.map(fetch, paths))

    for path, status, payload in results:
        assert status == 200, (path, status, payload)
        if path.endswith("/restore-host"):
            assert payload["data"]["host"]["state"] == "ready"
            assert payload["data"]["host"]["operations_available"] is True
    assert not hasattr(host, "journal")
    assert host.journal_dir == original_journal_dir
    assert not lock_path.exists()


@pytest.mark.parametrize("reader_path", ["/api/workbench/v1/system/restore-host", "/api/workbench/v1/system/backups"])
def test_win32_lock_file_io_mutex_serializes_concurrent_read_and_window_exit(system_api, monkeypatch, caplog, reader_path):
    """模拟 Win32 读句柄存活期间禁止 DeleteFileW：并发状态读取/日志捕获与维护窗退出经 _LOCK_FILE_IO_MUTEX 串行，退出后锁干净移除。"""
    from core.infrastructure import maintenance_lock

    system_api.backup()
    enable_restore(system_api)
    host = system_api.app.extensions["workbench_system_restore_host"]
    lock_path = Path(host.db_path + ".maintenance.lock")

    handle_guard = threading.Lock()
    open_read_handles = 0
    window_entered = threading.Event()
    release_window = threading.Event()
    window_exiting = threading.Event()
    reader_holding_handle = threading.Event()
    release_reader = threading.Event()
    order = []

    real_read_bytes = maintenance_lock.read_fixed_bytes
    real_remove_file = maintenance_lock.remove_fixed_file

    def win32_guarded_read(path):
        nonlocal open_read_handles
        is_target = os.path.abspath(path) == str(lock_path)
        if is_target:
            assert maintenance_lock._LOCK_FILE_IO_MUTEX.locked()
            with handle_guard:
                open_read_handles += 1
        try:
            if is_target and window_entered.is_set() and not reader_holding_handle.is_set():
                reader_holding_handle.set()
                assert release_reader.wait(timeout=5)
                order.append("reader_done")
            return real_read_bytes(path)
        finally:
            if is_target:
                with handle_guard:
                    open_read_handles -= 1

    def win32_guarded_remove(path, *, missing_ok=True):
        if os.path.abspath(path) == str(lock_path):
            assert maintenance_lock._LOCK_FILE_IO_MUTEX.locked()
            with handle_guard:
                if open_read_handles > 0:
                    raise PermissionError(errno.EACCES, "Win32 sharing violation: lock file has open read handle")
            order.append("lock_removed")
        return real_remove_file(path, missing_ok=missing_ok)

    monkeypatch.setattr(maintenance_lock, "read_fixed_bytes", win32_guarded_read)
    monkeypatch.setattr(maintenance_lock, "remove_fixed_file", win32_guarded_remove)

    window_errors = []
    reader_box = {}

    def run_window():
        try:
            with maintenance_lock.maintenance_window(host.db_path, logger=logging.getLogger(__name__), action="win32_mutex_test"):
                window_entered.set()
                assert release_window.wait(timeout=5)
                window_exiting.set()
        except BaseException as exc:
            window_errors.append(exc)

    def run_reader():
        with system_api.app.test_client() as client:
            with client.get(reader_path) as resp:
                reader_box["status"] = resp.status_code
                reader_box["payload"] = resp.get_json()

    t_window = threading.Thread(target=run_window)
    t_reader = threading.Thread(target=run_reader)
    with caplog.at_level(logging.WARNING):
        t_window.start()
        try:
            assert window_entered.wait(timeout=5)
            t_reader.start()
            assert reader_holding_handle.wait(timeout=5)
            # 放行维护窗退出；它将在 _LOCK_FILE_IO_MUTEX 上等待读句柄释放后再删除锁文件。
            release_window.set()
            assert window_exiting.wait(timeout=5)
            assert order == []
        finally:
            release_window.set()
            release_reader.set()
            t_window.join(timeout=5)
            if t_reader.ident is not None:
                t_reader.join(timeout=5)

    assert not t_window.is_alive() and not t_reader.is_alive()
    assert window_errors == []
    assert order == ["reader_done", "lock_removed"]
    assert not lock_path.exists()
    assert not any("维护锁文件删除失败" in msg for msg in _warnings(caplog))
    if reader_path.endswith("/restore-host"):
        assert reader_box["status"] == 200
        assert reader_box["payload"]["data"]["host"]["operations_available"] is False
    else:
        assert reader_box["status"] == 503

    # 维护窗退出并干净移除锁后，/overview、/backups 与 /restore-host 全部恢复 200 就绪。
    assert system_api.read("/overview")["ok"] is True
    assert system_api.read("/backups")["ok"] is True
    host_after = system_api.read("/restore-host")["data"]["host"]
    assert (host_after["state"], host_after["operations_available"]) == ("ready", True)


def test_journal_gate_coordinates_reads_and_writes_and_releases_before_restore_drain(system_api, monkeypatch):
    """读写门：读捕获期间写门等待在途读完成，写门期间新读返 503 busy 不停宿主；恢复在排空 HTTP 前释放写门。"""
    from core.infrastructure.maintenance_lock import MaintenanceWindowError

    system_api.backup()
    enable_restore(system_api)
    host = system_api.app.extensions["workbench_system_restore_host"]

    # 1) 在途读捕获期间，写操作等待读完成；写操作持写门期间，新读捕获立即返 MaintenanceWindowError("busy") 且宿主保持 ready。
    read_started = threading.Event()
    release_read = threading.Event()
    write_entered_execute = threading.Event()
    release_write = threading.Event()
    real_collection = SystemMaintenanceJournal.collection
    first_read = True

    def gated_collection(self):
        nonlocal first_read
        if first_read:
            first_read = False
            read_started.set()
            assert release_read.wait(timeout=5)
        return real_collection(self)

    monkeypatch.setattr(SystemMaintenanceJournal, "collection", gated_collection)

    real_service_execute = SystemFileWorkspace.execute

    def gated_service_execute(self, **kwargs):
        write_entered_execute.set()
        assert release_write.wait(timeout=5)
        return real_service_execute(self, **kwargs)

    monkeypatch.setattr(SystemFileWorkspace, "execute", gated_service_execute)

    read_errors = []
    write_box = {}

    def run_capture():
        try:
            host.capture_maintenance_records()
        except BaseException as exc:
            read_errors.append(exc)

    def run_create():
        write_box["response"] = system_api.file_action("create")

    t_read = threading.Thread(target=run_capture)
    t_write = threading.Thread(target=run_create)
    t_read.start()
    assert read_started.wait(timeout=5)
    t_write.start()
    # 写门必须等待在途纯读结束，尚未进入 service.execute。
    assert not write_entered_execute.wait(timeout=0.08)
    release_read.set()
    assert write_entered_execute.wait(timeout=5)
    t_read.join(timeout=5)
    assert read_errors == []

    # 写门持有期间新纯读立即 503 busy，且绝不把宿主置为 recovery_required。
    with pytest.raises(MaintenanceWindowError) as busy_exc:
        host.capture_maintenance_records()
    assert busy_exc.value.code == "busy"
    assert host.static_status()["state"] == "ready"

    release_write.set()
    t_write.join(timeout=5)
    assert write_box["response"].status_code == 200
    assert host.static_status()["state"] == "ready"

    # 2) 恢复在进入 gate.maintenance_owner() 排空 HTTP 前已释放写门（_active_writers == 0 且 _state == "draining"）。
    monkeypatch.setattr(SystemMaintenanceJournal, "collection", real_collection)
    monkeypatch.setattr(SystemFileWorkspace, "execute", real_service_execute)
    observed_at_owner = {}
    real_maintenance_owner = host.gate.maintenance_owner

    def observed_maintenance_owner():
        observed_at_owner["active_writers"] = host._active_writers
        observed_at_owner["state"] = host.static_status()["state"]
        with pytest.raises(WorkbenchCommandRejected) as draining_exc:
            host.capture_maintenance_records()
        observed_at_owner["capture_code"] = draining_exc.value.code
        return real_maintenance_owner()

    monkeypatch.setattr(host.gate, "maintenance_owner", observed_maintenance_owner)
    backup_row = next(row for row in system_api.read("/backups")["data"]["rows"] if row["record_kind"] == "backup_file")
    restore_resp = system_api.file_action("restore", backup_row)
    assert restore_resp.status_code == 200, restore_resp.get_json()
    assert observed_at_owner == {"active_writers": 0, "state": "draining", "capture_code": "maintenance_active"}


def test_backup_temp_file_oserror_propagates_without_runtime_error_wrapper(tmp_path, monkeypatch):
    """OD-05 + RC-B：发布前临时文件创建失败包装为 BackupPrePublishError(OSError) 且保留原因，_BACKUP_STAGE_ERRORS 不含宽泛 RuntimeError。"""
    from core.infrastructure import backup as backup_module
    from core.infrastructure.backup import BackupPrePublishError
    from core.services.workbench.system import files as files_module

    assert RuntimeError not in files_module._BACKUP_STAGE_ERRORS

    db_path = tmp_path / "src.db"
    with closing(sqlite3.connect(str(db_path))) as conn, conn:
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")

    def fail_create(_path):
        raise PermissionError(errno.EACCES, "cannot create temp backup")

    monkeypatch.setattr(backup_module, "create_fixed_file_exclusive", fail_create)
    mgr = BackupManager(str(db_path), str(tmp_path / "backups"), logger=logging.getLogger(__name__))
    with pytest.raises(BackupPrePublishError, match="cannot create temp backup") as exc_info:
        mgr.backup(suffix="od05")
    assert isinstance(exc_info.value, OSError)
    assert isinstance(exc_info.value.__cause__, PermissionError)


def test_maintenance_lock_read_permission_error_fails_closed_without_lexists_short_circuit(tmp_path, monkeypatch):
    """MINOR 2：不前置调 os.path.lexists，直接调 read_fixed_bytes 读锁文件；即便 lexists 为 False，PermissionError 仍走 Fail-Closed。"""
    from core.infrastructure import maintenance_lock

    db_path = tmp_path / "perm_lock.db"
    lock_path = Path(str(db_path.resolve()) + ".maintenance.lock")
    assert not os.path.lexists(str(lock_path))

    def deny_read(_path):
        raise PermissionError(errno.EACCES, "access denied reading maintenance lock")

    monkeypatch.setattr(maintenance_lock, "read_fixed_bytes", deny_read)
    with pytest.raises(PermissionError, match="access denied reading maintenance lock"):
        maintenance_lock.read_maintenance_lock_state(str(db_path))
    assert maintenance_lock.has_active_maintenance_lock(str(db_path)) is True
    with pytest.raises(maintenance_lock.MaintenanceWindowError) as exc:
        maintenance_lock.is_maintenance_window_active(str(db_path), logger=logging.getLogger(__name__))
    assert exc.value.code == "lock_state_unavailable"


def test_maintenance_window_nested_same_db_and_cross_db_boundary(tmp_path):
    """OD 4：同线程同库嵌套进入维护窗保持持锁直至外层退出，跨库嵌套按 busy 拒绝。"""
    from core.infrastructure import maintenance_lock

    db_a = str(tmp_path / "a.db")
    db_b = str(tmp_path / "b.db")
    logger = logging.getLogger(__name__)
    assert not maintenance_lock.current_thread_holds_maintenance_window(db_a)
    with maintenance_lock.maintenance_window(db_a, logger=logger, action="outer"):
        assert maintenance_lock.current_thread_holds_maintenance_window(db_a)
        with maintenance_lock.maintenance_window(db_a, logger=logger, action="inner"):
            assert maintenance_lock.current_thread_holds_maintenance_window(db_a)
        assert maintenance_lock.current_thread_holds_maintenance_window(db_a)
        with pytest.raises(maintenance_lock.MaintenanceWindowError) as exc:
            with maintenance_lock.maintenance_window(db_b, logger=logger, action="other"):
                pass
        assert exc.value.code == "busy"
    assert not maintenance_lock.current_thread_holds_maintenance_window(db_a)
    assert not Path(db_a + ".maintenance.lock").exists()


def test_journal_database_scope_requires_admission_and_read_parses_json_outside_io_lock(tmp_path, monkeypatch):
    """OD 10/12/13/14：admission() 显式返回 database_scope；_read 在锁外解析 JSON；维护锁状态不再解析 action；remove_fixed_file 返回 None。"""
    from core.infrastructure import maintenance_lock
    from core.infrastructure.safe_files import remove_fixed_file
    from core.services.workbench.facts import system_journal as journal_module

    database = tmp_path / "od12.db"
    directory = tmp_path / "od12.db.system-journal"
    directory.mkdir()
    fresh = SystemMaintenanceJournal(str(directory), str(database))
    scope = fresh.admission()
    assert scope == os.path.normcase(os.path.realpath(str(database)))
    row = fresh.begin("create", database_scope=scope, now=datetime(2026, 11, 1, 9, 0))
    fresh.record(row, "succeeded", now=datetime(2026, 11, 1, 9, 1), code="backup_verified")

    parse_saw_lock = []
    real_load_strict_json = journal_module.load_strict_json

    def tracked_load(content, *, on_malformed):
        parse_saw_lock.append(journal_module._JOURNAL_IO_LOCK.locked())
        return real_load_strict_json(content, on_malformed=on_malformed)

    monkeypatch.setattr(journal_module, "load_strict_json", tracked_load)
    loaded = SystemMaintenanceJournal(str(directory), str(database)).lookup_job(row["job_ref"])
    assert loaded is not None and loaded["state"] == "succeeded"
    assert parse_saw_lock == [False]

    with maintenance_lock.maintenance_window(str(database), logger=logging.getLogger(__name__), action="check"):
        state = maintenance_lock.read_maintenance_lock_state(str(database))
        assert state is not None and "action" not in state

    temp_file = tmp_path / "remove-none.txt"
    temp_file.write_text("x", encoding="utf-8")
    assert remove_fixed_file(temp_file) is None
    assert not temp_file.exists()
    assert remove_fixed_file(temp_file) is None


def test_execute_file_terminal_journal_write_oserror_keeps_job_ref_and_returns_503_unconfirmed(system_api, monkeypatch):
    """备份落盘后终态维护日志写盘失败（如 ENOSPC）：宿主保留已绑定 job_ref 并返回 503 maintenance_unconfirmed。"""
    enable_restore(system_api)
    host = restore_host(system_api.app)
    assert host is not None
    real_record = SystemMaintenanceJournal.record

    def fail_terminal(journal, row, state, **values):
        if state == "succeeded":
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_record(journal, row, state, **values)

    monkeypatch.setattr(SystemMaintenanceJournal, "record", fail_terminal)
    response = system_api.file_action("create")
    assert response.status_code == 503, response.get_data(as_text=True)
    payload = response.get_json()
    assert payload["error"]["code"] == "maintenance_unconfirmed"
    job_ref = host.status["job_ref"]
    assert host.status["state"] == "recovery_required" and job_ref is not None and len(job_ref) == 32
    assert job_ref in payload["error"]["message"]


def test_cold_recovery_page_uses_job_ref_reuses_history_read_and_auto_selects_unique_unfinished(tmp_path, monkeypatch):
    """冷恢复页按 job_ref 比对与提示、复用列表读出的记录不二次开文件，且恰有唯一未完成记录时默认选中展示。"""
    from werkzeug.test import Client
    from werkzeug.wrappers import Response

    from web.bootstrap.workbench_system_restore import make_workbench_system_restore_recovery_app
    from web.bootstrap.workbench_system_restore_recovery import check_system_restore_startup

    database, directory = tmp_path / "cold.db", tmp_path / "cold.db.system-journal"
    directory.mkdir()
    journal = SystemMaintenanceJournal(str(directory), str(database))
    scope = journal.admission()
    done = journal.begin("create", database_scope=scope, now=datetime(2026, 11, 2, 8, 0))
    journal.record(done, "succeeded", now=datetime(2026, 11, 2, 8, 1), code="backup_verified")
    pending = journal.begin("restore", database_scope=scope, now=datetime(2026, 11, 2, 8, 2))
    startup_check = check_system_restore_startup(str(database), logging.getLogger(__name__))
    assert startup_check.recovery_required is True and startup_check.job_ref == pending["job_ref"]

    opened = []
    real_read_bytes = SystemMaintenanceJournal._read_bytes

    def track_read_bytes(self, path):
        opened.append(path)
        return real_read_bytes(self, path)

    monkeypatch.setattr(SystemMaintenanceJournal, "_read_bytes", track_read_bytes)
    app = make_workbench_system_restore_recovery_app(
        str(database), str(directory), logging.getLogger(__name__), job_ref=startup_check.job_ref
    )
    client = Client(app, Response)
    page = client.get("/")
    assert page.status_code == 503
    html = page.get_data(as_text=True)
    # 两个文件只各读一次，不因详情查询二次打开。
    assert len(opened) == 2
    assert pending["job_ref"] in html
    assert "当前显示历史维护记录" not in html
    assert "请保留维护记录编号和备份" in html
    assert "操作编号" not in html
    assert ".choice-gap" not in html
    assert "request_key" not in done and "request_key" not in pending

    opened.clear()
    diagnostic = client.get("/", query_string={"download": "diagnostic"})
    assert diagnostic.status_code == 200
    payload = diagnostic.json
    assert payload is not None
    assert len(opened) == 2
    assert payload["host"]["job_ref"] == pending["job_ref"]
    assert "request_key" not in payload["host"]
    assert payload["query"]["reference"] == pending["job_ref"]
    assert payload["result"]["operation"]["job_ref"] == pending["job_ref"]
    assert "replayed" not in payload["result"]["operation"]

    # MINOR 5：GET /restore-host 直接返回启动定型状态，0 次读盘/扫目录。
    opened.clear()
    status_resp = client.get("/api/workbench/v1/system/restore-host")
    assert status_resp.status_code == 200
    status_host = status_resp.json["data"]["host"]
    assert status_host["job_ref"] == pending["job_ref"] and "request_key" not in status_host
    assert opened == []


def test_concurrent_maintenance_rejection_preserves_bound_job_ref(system_api, monkeypatch):
    """请求 A 终态落盘失败绑定 job_ref 进入 recovery_required 后，并发请求 B 命中 maintenance_active 绝不抹掉已绑定 job_ref。"""
    from core.services.workbench.system.files import SystemFileWorkspace

    enable_restore(system_api)
    host = restore_host(system_api.app)
    assert host is not None
    assert "request_key" not in host.status
    token = system_api.read("/backups")["data"]["create_context"]["write_token"]
    real_record = SystemMaintenanceJournal.record
    real_execute = SystemFileWorkspace.execute
    both_admitted = threading.Barrier(2)
    a_stopped = threading.Event()
    caller_tag = threading.local()

    def fail_terminal(journal, row, state, **values):
        if state == "succeeded":
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_record(journal, row, state, **values)

    def coordinate_concurrent_execute(workspace, **kwargs):
        # 请求 A、B 均在 host 仍为 ready、维护锁尚未占用时通过 _accepting() 进入 execute_file。
        both_admitted.wait(timeout=5)
        if getattr(caller_tag, "name", "") == "a":
            return real_execute(workspace, **kwargs)
        # 请求 B 等请求 A 终态写盘失败停机并释放维护锁后再进入真实 admission，从而命中 503 maintenance_active。
        assert a_stopped.wait(timeout=5)
        return real_execute(workspace, **kwargs)

    monkeypatch.setattr(SystemMaintenanceJournal, "record", fail_terminal)
    monkeypatch.setattr(SystemFileWorkspace, "execute", coordinate_concurrent_execute)
    results = {}

    def run_a():
        caller_tag.name = "a"
        try:
            with system_api.app.test_client() as client:
                results["a"] = client.post(
                    "/api/workbench/v1/system/backups/create",
                    json={"write_token": token, "input": {}},
                    buffered=True,
                )
        finally:
            a_stopped.set()

    def run_b():
        caller_tag.name = "b"
        with system_api.app.test_client() as client:
            results["b"] = client.post(
                "/api/workbench/v1/system/backups/create",
                json={"write_token": token, "input": {}},
                buffered=True,
            )

    thread_a = threading.Thread(target=run_a)
    thread_b = threading.Thread(target=run_b)
    thread_a.start()
    thread_b.start()
    thread_a.join(timeout=10)
    thread_b.join(timeout=10)
    assert not thread_a.is_alive() and not thread_b.is_alive()

    resp_a, resp_b = results["a"], results["b"]
    assert resp_a.status_code == 503 and resp_a.get_json()["error"]["code"] == "maintenance_unconfirmed"
    assert resp_b.status_code == 503 and resp_b.get_json()["error"]["code"] == "maintenance_active"
    bound_job_ref = host.status["job_ref"]
    assert host.status["state"] == "recovery_required" and bound_job_ref is not None and len(bound_job_ref) == 32
    assert bound_job_ref in resp_a.get_json()["error"]["message"]

    # 后续任何无 job_ref 的停机调用（如外部读取发现未完成日志）也不得抹掉已绑定的 job_ref。
    host.stop_unconfirmed()
    assert host.status["state"] == "recovery_required" and host.status["job_ref"] == bound_job_ref


def test_cold_recovery_over_capacity_auto_locates_first_unfinished_job_ref_and_validates_all_paths(
    tmp_path, monkeypatch, caplog
):
    """历史终态记录超限时，冷启动恢复宿主仍能在单次 scandir 下识别未完成 job_ref；若后续记录损坏则诊断边界记异常并报损坏且拒绝误绑。"""
    from werkzeug.test import Client
    from werkzeug.wrappers import Response

    from web.bootstrap.workbench_system_restore import make_workbench_system_restore_recovery_app
    from web.bootstrap.workbench_system_restore_recovery import check_system_restore_startup

    database, directory = tmp_path / "cold-cap.db", tmp_path / "cold-cap.db.system-journal"
    directory.mkdir()
    journal = SystemMaintenanceJournal(str(directory), str(database))
    scope = journal.admission()
    done = journal.begin("create", database_scope=scope, now=datetime(2026, 11, 2, 8, 0))
    journal.record(done, "succeeded", now=datetime(2026, 11, 2, 8, 1), code="backup_verified")
    template = journal.lookup_job(done["job_ref"])
    assert template is not None
    for index in range(2000):
        job_ref = format(index + 1, "032x")
        row = {**template, "job_ref": job_ref}
        (directory / (job_ref + ".json")).write_text(canonical_json(row), encoding="utf-8")
    pending = journal.begin("restore", database_scope=scope, now=datetime(2026, 11, 2, 8, 2))

    # 启动检查在超限时只枚举一次目录、每份记录各读一次（不受列表 2,000 条上限）识别唯一未完成 job_ref，后续 GET /restore-host 0 次 scandir。
    enumerated, read_paths = [], []
    json_paths, read = SystemMaintenanceJournal._json_paths, SystemMaintenanceJournal._read

    def counted_json_paths(current):
        paths = json_paths(current)
        enumerated.append(len(paths))
        return paths

    def counted_read(current, path):
        read_paths.append(path)
        return read(current, path)

    with monkeypatch.context() as startup_patch:
        startup_patch.setattr(SystemMaintenanceJournal, "_json_paths", counted_json_paths)
        startup_patch.setattr(SystemMaintenanceJournal, "_read", counted_read)
        startup_check = check_system_restore_startup(str(database), logging.getLogger(__name__))
    assert startup_check.recovery_required is True and startup_check.job_ref == pending["job_ref"]
    assert enumerated == [2002] and len(read_paths) == len(set(read_paths)) == 2002

    scandir_calls = []
    real_scandir = os.scandir

    def counted_scandir(path):
        if os.fspath(path) == str(directory):
            scandir_calls.append(path)
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", counted_scandir)
    bound_client = Client(
        make_workbench_system_restore_recovery_app(
            str(database), str(directory), logging.getLogger(__name__), job_ref=startup_check.job_ref
        ),
        Response,
    )
    status_resp = bound_client.get("/api/workbench/v1/system/restore-host")
    assert status_resp.status_code == 200
    assert status_resp.json["data"]["host"]["job_ref"] == pending["job_ref"]
    assert scandir_calls == []

    # 无绑定 job_ref 的冷恢复宿主在恢复页仍可在单次 scandir 下自动定位唯一未完成记录。
    unbound_client = Client(
        make_workbench_system_restore_recovery_app(str(database), str(directory), logging.getLogger(__name__), job_ref=None),
        Response,
    )
    page = unbound_client.get("/")
    assert page.status_code == 503
    assert len(scandir_calls) == 1
    html = page.get_data(as_text=True)
    assert pending["job_ref"] in html
    assert "当前显示历史维护记录" not in html
    assert "维护记录条数超过一次能列出的上限" in html

    diagnostic = unbound_client.get("/", query_string={"download": "diagnostic"})
    assert diagnostic.status_code == 200
    payload = diagnostic.json
    assert payload is not None
    assert payload["host"]["job_ref"] == pending["job_ref"]
    assert payload["query"]["reference"] == pending["job_ref"]
    assert payload["result"]["operation"]["job_ref"] == pending["job_ref"]

    # R3 MINOR 2：超限且显式查询某条记录、host.job_ref 仍为 None 时，绝不误报“当前显示历史维护记录”，而是提示“当前维护归属编号待确认”。
    explicit_page = unbound_client.get("/", query_string={"reference": pending["job_ref"]})
    assert explicit_page.status_code == 503
    explicit_html = explicit_page.get_data(as_text=True)
    assert "当前显示历史维护记录" not in explicit_html
    assert "当前维护归属编号待确认" in explicit_html

    # 当 host.job_ref 明确非空且不等于查询编号时，才显示“当前显示历史维护记录”。
    history_page = bound_client.get("/", query_string={"reference": done["job_ref"]})
    assert history_page.status_code == 503
    history_html = history_page.get_data(as_text=True)
    assert "当前显示历史维护记录" in history_html
    assert "当前维护归属编号待确认" not in history_html

    # 若排在未完成记录字典序后面的文件损坏，就绪扫描读完未完成记录后照样读到它并原样抛出损坏异常，由恢复页诊断边界记录日志并置 _HISTORY_UNREADABLE，且不误绑 job_ref。
    corrupt_tail = directory / ("f" * 32 + ".json")
    corrupt_tail.write_text("{truncated", encoding="utf-8")
    corrupt_check = check_system_restore_startup(str(database), logging.getLogger(__name__))
    assert corrupt_check.recovery_required is True and corrupt_check.job_ref is None
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        corrupt_diag = unbound_client.get("/", query_string={"download": "diagnostic"}).json
        corrupt_page = unbound_client.get("/")
    assert corrupt_diag is not None and corrupt_diag["host"]["job_ref"] is None
    assert corrupt_diag["history_error"] == "维护记录损坏或读不出来，这里无法列出记录。请不要再操作，联系维护人员。"
    assert corrupt_page.status_code == 503
    corrupt_html = corrupt_page.get_data(as_text=True)
    assert "维护记录损坏或读不出来，这里无法列出记录。请不要再操作，联系维护人员。" in corrupt_html
    assert "维护记录条数超过一次能列出的上限" not in corrupt_html
    logged_errors = [rec for rec in caplog.records if "恢复页读取维护记录列表失败" in rec.getMessage()]
    assert len(logged_errors) == 2 and all(isinstance(rec.exc_info[1], RuntimeError) for rec in logged_errors)


def test_file_actions_strictly_reject_request_key_and_preregister_create_filename(system_api, monkeypatch):
    """文件动作仅接收 {write_token, input}（含多余 request_key 返 400）；手动新建备份先写目标文件名进 checking 再落盘。"""
    from core.infrastructure import backup as backup_module

    system_api.backup()
    page = system_api.read("/backups")["data"]
    create_token = page["create_context"]["write_token"]
    selected = [row for row in page["rows"] if row["record_kind"] == "backup_file"][0]

    for path, token, payload in (
        ("/backups/create", create_token, {}),
        ("/backups/delete", selected["write_context"]["write_token"], {"backup_ref": selected["backup_ref"]}),
        ("/backups/restore", selected["write_context"]["write_token"], {"backup_ref": selected["backup_ref"]}),
    ):
        rejected = system_api.post(path, payload, token, key="extra-request-key-rejected-01")
        assert rejected.status_code == 400
        assert rejected.get_json()["error"]["code"] == "invalid_input"

    observed_checking_targets = []
    real_backup_named = backup_module.BackupManager.backup_named

    def check_journal_before_write(manager, backup_name):
        records = system_api.journal().collection()
        assert len(records) == 1
        assert records[0]["state"] == "checking"
        assert records[0]["target"] == {"filename": backup_name}
        assert "request_key" not in records[0]
        observed_checking_targets.append(backup_name)
        return real_backup_named(manager, backup_name)

    monkeypatch.setattr(backup_module.BackupManager, "backup_named", check_journal_before_write)
    created = system_api.file_action("create")
    assert created.status_code == 200, created.get_json()
    op = created.get_json()["data"]["operation"]
    assert "request_key" not in op
    assert observed_checking_targets == [op["filename"]]


def test_restore_persistent_disk_full_after_overwrite_returns_503_unconfirmed_with_job_ref(system_api, monkeypatch):
    """R3 MAJOR 2：恢复覆盖主库后终态 journal 与兜底 recovery_required 均因 ENOSPC 写盘失败时，统一返回 503 maintenance_unconfirmed + job_ref，绝不穿透 500。"""
    with closing(system_api.connect()) as conn, conn:
        conn.execute("INSERT INTO SystemConfig(config_key, config_value) VALUES ('major2_marker', 'backup_val')")
    system_api.backup()
    with closing(system_api.connect()) as conn, conn:
        conn.execute("UPDATE SystemConfig SET config_value = 'before_val' WHERE config_key = 'major2_marker'")
    enable_restore(system_api)
    host = restore_host(system_api.app)
    assert host is not None

    real_record = SystemMaintenanceJournal.record

    def disk_full_on_terminal(journal, row, state, **values):
        if state in ("succeeded", "recovery_required"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_record(journal, row, state, **values)

    monkeypatch.setattr(SystemMaintenanceJournal, "record", disk_full_on_terminal)
    response = system_api.file_action("restore")
    assert response.status_code == 503, response.get_data(as_text=True)
    payload = response.get_json()
    assert payload["error"]["code"] == "maintenance_unconfirmed"
    job_ref = host.static_status()["job_ref"]
    assert host.static_status()["state"] == "recovery_required" and job_ref is not None and len(job_ref) == 32
    assert job_ref in payload["error"]["message"]
    # 主库确实已被恢复覆盖，且错误没有误报“操作没有完成。请刷新重试”。
    assert "请刷新重试" not in payload["error"]["message"]
    with closing(system_api.connect()) as conn:
        assert conn.execute("SELECT config_value FROM SystemConfig WHERE config_key = 'major2_marker'").fetchone()[0] == "backup_val"


def test_restore_drain_failure_journal_disk_full_returns_503_unconfirmed_with_job_ref(system_api, monkeypatch):
    """R3 MAJOR 2 同源路径：恢复排空失败后写 failed journal 遇 ENOSPC，同样返回 503 maintenance_unconfirmed + job_ref。"""
    from web.bootstrap.workbench_system_restore import WorkbenchSystemRestoreHost

    system_api.backup()
    enable_restore(system_api)
    host = restore_host(system_api.app)
    assert host is not None

    monkeypatch.setattr(WorkbenchSystemRestoreHost, "_drain", lambda *_a: (_ for _ in ()).throw(RuntimeError("drain timeout")))
    real_record = SystemMaintenanceJournal.record

    def disk_full_on_failed(journal, row, state, **values):
        if state == "failed":
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_record(journal, row, state, **values)

    monkeypatch.setattr(SystemMaintenanceJournal, "record", disk_full_on_failed)
    response = system_api.file_action("restore")
    assert response.status_code == 503, response.get_data(as_text=True)
    payload = response.get_json()
    assert payload["error"]["code"] == "maintenance_unconfirmed"
    job_ref = host.static_status()["job_ref"]
    assert host.static_status()["state"] == "recovery_required" and job_ref is not None
    assert job_ref in payload["error"]["message"]


def test_hot_restore_publish_and_job_get_never_observe_torn_restoring_and_succeeded(system_api, monkeypatch):
    """R3 MINOR 1：终态 journal os.replace 与宿主状态切换共用 host._lock -> _JOURNAL_IO_LOCK 短临界区，并发 GET 绝不出现 restoring + succeeded 撕裂。"""
    system_api.backup()
    enable_restore(system_api)
    host = restore_host(system_api.app)
    assert host is not None

    entered_publish = threading.Event()
    release_publish = threading.Event()
    observed_pairs = []
    real_publish = host._publish_restore_result

    def paused_publish(replace_record, updated):
        def inner_replace():
            replace_record()
            # os.replace 已完成但仍在 host._lock 临界区内，尚未切换 self._state。
            entered_publish.set()
            assert release_publish.wait(timeout=5)
        return real_publish(inner_replace, updated)

    monkeypatch.setattr(host, "_publish_restore_result", paused_publish)
    post_box = {}

    def run_restore():
        post_box["response"] = system_api.file_action("restore")

    def run_poll():
        assert entered_publish.wait(timeout=5)
        job_ref = host._job_ref
        assert job_ref is not None
        # 启动并发 GET：必须等待 host._lock 释放，看到原子切换后的 (restart_required, succeeded)。
        def release_soon():
            time.sleep(0.05)
            release_publish.set()

        releaser = threading.Thread(target=release_soon, daemon=True)
        releaser.start()
        with system_api.app.test_client() as client:
            resp = client.get("/api/workbench/v1/system/jobs/" + job_ref, buffered=True)
            data = resp.get_json()["data"]
            observed_pairs.append((data["host"]["state"], data["operation"]["state"], data["operation"]["terminal"]))
        releaser.join(timeout=5)

    t_post = threading.Thread(target=run_restore)
    t_poll = threading.Thread(target=run_poll)
    t_post.start()
    t_poll.start()
    t_post.join(timeout=15)
    t_poll.join(timeout=15)
    assert not t_post.is_alive() and not t_poll.is_alive()
    assert post_box["response"].status_code == 200
    assert observed_pairs == [("restart_required", "succeeded", True)]


def test_hot_restore_recovery_page_and_diagnostic_never_observe_torn_state(system_api, monkeypatch):
    """m01：热恢复并发访问 / 与 /?download=diagnostic 时通过 observe_job 原子取数，绝不出现 restoring + succeeded 撕裂。"""
    from web.bootstrap import workbench_system_restore_view as restore_view

    system_api.backup()
    enable_restore(system_api)
    host = restore_host(system_api.app)
    assert host is not None

    entered_restoring_history = threading.Event()
    entered_publish = threading.Event()
    release_publish = threading.Event()
    history_calls = 0
    history_lock = threading.Lock()
    real_history = restore_view._history
    real_publish = host._publish_restore_result

    def paused_history(journal, logger):
        nonlocal history_calls
        result = real_history(journal, logger)
        with history_lock:
            history_calls += 1
            if history_calls <= 2:
                if history_calls == 2:
                    entered_restoring_history.set()
        # 两个并发请求都在 _route 读到 restoring 后停在这里，等 os.replace 落盘进入临界区再继续走 _lookup。
        assert entered_publish.wait(timeout=5)
        return result

    def paused_publish(replace_record, updated):
        assert entered_restoring_history.wait(timeout=5)

        def inner_replace():
            replace_record()
            # os.replace 已写出 succeeded，但仍在 host._lock 内、self._state 仍为 restoring。
            entered_publish.set()
            time.sleep(0.05)
            release_publish.set()

        return real_publish(inner_replace, updated)

    monkeypatch.setattr(restore_view, "_history", paused_history)
    monkeypatch.setattr(host, "_publish_restore_result", paused_publish)

    post_box = {}
    view_box = {}

    def run_restore():
        post_box["response"] = system_api.file_action("restore")

    def wait_for_restoring():
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if host.static_status()["state"] == "restoring":
                return
            time.sleep(0.005)
        raise AssertionError("restore did not reach restoring state")

    def run_diagnostic():
        wait_for_restoring()
        with system_api.app.test_client() as client:
            resp = client.get("/", query_string={"download": "diagnostic"}, buffered=True)
            view_box["diagnostic_status"] = resp.status_code
            view_box["diagnostic"] = resp.get_json()

    def run_html():
        wait_for_restoring()
        with system_api.app.test_client() as client:
            resp = client.get("/", buffered=True)
            view_box["html_status"] = resp.status_code
            view_box["html"] = resp.get_data(as_text=True)

    t_post = threading.Thread(target=run_restore)
    t_diag = threading.Thread(target=run_diagnostic)
    t_html = threading.Thread(target=run_html)
    t_post.start()
    t_diag.start()
    t_html.start()
    t_post.join(timeout=15)
    t_diag.join(timeout=15)
    t_html.join(timeout=15)
    assert not t_post.is_alive() and not t_diag.is_alive() and not t_html.is_alive()
    assert post_box["response"].status_code == 200
    assert release_publish.is_set()

    assert view_box["diagnostic_status"] == 200
    diag = view_box["diagnostic"]
    assert diag["host"]["state"] == "restart_required"
    assert diag["result"]["host"]["state"] == "restart_required"
    assert diag["result"]["operation"]["state"] == "succeeded"
    assert diag["result"]["operation"]["terminal"] is True
    job_ref = diag["result"]["operation"]["job_ref"]
    matching_recent = [item for item in diag["recent_records"] if item["job_ref"] == job_ref]
    assert matching_recent and matching_recent[0]["state"] == "succeeded"

    assert view_box["html_status"] == 503
    html = view_box["html"]
    assert "维护已结束，请重启整个软件" in html
    assert "已完成" in html
    assert "系统已暂停，维护结果待确认" not in html


def test_config_save_disabling_auto_log_cleanup_prevents_in_flight_idle_maintenance_deletion(system_api, monkeypatch):
    """R3 MAJOR 1 端到端回归：真实 POST /system/config/save 返回 200 关闭自动清理后，已在锁外初筛的空闲维护进窗重读后 0 删除。"""
    from core.services.system.system_maintenance_service import SystemMaintenanceService
    from data.repositories.system_config_repo import SystemConfigRepository

    with closing(system_api.connect()) as conn, conn:
        repo = SystemConfigRepository(conn)
        repo.set("auto_backup_enabled", "no")
        repo.set("auto_backup_cleanup_enabled", "no")
        repo.set("auto_log_cleanup_enabled", "yes")
        repo.set("auto_log_cleanup_keep_days", "1")
        repo.set("auto_log_cleanup_interval_minutes", "60")
        conn.executemany(
            "INSERT INTO OperationLogs(log_time, log_level, module, action) VALUES (?, 'INFO', 'system', 'old_history')",
            [("2020-01-01 00:00:00",) for _ in range(60)],
        )

    config_view = system_api.read("/config")["data"]
    save_token = config_view["write_context"]["write_token"]
    updated_values = {**config_view["values"], "auto_log_cleanup_enabled": "no"}

    prescreen_done = threading.Event()
    config_saved = threading.Event()
    real_plan = SystemMaintenanceService._plan
    plan_calls = [0]

    def coordinated_plan(cls, conn, **kwargs):
        result = real_plan.__func__(cls, conn, **kwargs)
        plan_calls[0] += 1
        if plan_calls[0] == 1:
            prescreen_done.set()
            assert config_saved.wait(timeout=5)
        return result

    monkeypatch.setattr(SystemMaintenanceService, "_plan", classmethod(coordinated_plan))
    monkeypatch.setattr(SystemMaintenanceService, "CHECK_THROTTLE_SECONDS", 0)

    runtime = system_api.app.extensions["workbench_run_runtime"]
    try:
        runtime.request_maintenance_check()
        assert prescreen_done.wait(timeout=5)

        save_resp = system_api.post("/config/save", updated_values, save_token, key="major1-disable-log-cleanup-01")
        assert save_resp.status_code == 200 and save_resp.get_json()["result"] == "committed"
    finally:
        config_saved.set()

    deadline = time.monotonic() + 5
    while plan_calls[0] < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert plan_calls[0] >= 2

    with closing(system_api.connect()) as conn:
        old_count = conn.execute(
            "SELECT COUNT(*) FROM OperationLogs WHERE action = 'old_history'"
        ).fetchone()[0]
    assert old_count == 60


def test_backup_create_readonly_dir_and_prepublish_errors_keep_host_ready_and_avoid_cold_recovery(
    system_api, monkeypatch
):
    """RC-B：备份目录只读与发布前失败统一回落为 failed/backup_failed，宿主保持 ready，重启不进冷恢复；os.replace 结果不明仍走 recovery_required。"""
    from flask import Flask

    from core.infrastructure import backup as backup_module
    from core.infrastructure.backup import BackupPrePublishError
    from web.bootstrap.workbench_system_restore_recovery import (
        check_system_restore_startup,
        prepare_system_restore_startup,
    )

    enable_restore(system_api)
    host = restore_host(system_api.app)
    assert host is not None

    # 1) 备份目录只读：POSIX 下直接用真实 chmod 触发发布前失败（root 环境用 monkeypatch 补齐）。
    if os.name != "nt" and os.geteuid() != 0:
        os.chmod(str(system_api.backups), 0o555)
        try:
            failed = system_api.file_action("create")
        finally:
            os.chmod(str(system_api.backups), 0o755)
    else:
        monkeypatch.setattr(
            backup_module,
            "create_fixed_file_exclusive",
            lambda _path: (_ for _ in ()).throw(PermissionError(errno.EACCES, "readonly backup dir")),
        )
        failed = system_api.file_action("create")
        monkeypatch.undo()

    assert failed.status_code == 200, failed.get_data(as_text=True)
    op = failed.get_json()["data"]["operation"]
    assert op["state"] == "failed" and op["code"] == "backup_failed" and op["restart_required"] is False
    assert host.status["state"] == "ready"
    assert list(system_api.backups.glob("aps_backup_*.db")) == []

    # 恢复权限后普通工作台接口正常返回 200（绝不返 503），且模拟重启不进入冷恢复。
    resp_after = system_api.client.get("/api/workbench/v1/system/backups", buffered=True)
    assert resp_after.status_code == 200
    restarted = Flask(__name__)
    restarted.config["DATABASE_PATH"] = str(system_api.database)
    restarted_check = check_system_restore_startup(str(system_api.database), restarted.logger)
    assert prepare_system_restore_startup(restarted, startup_check=restarted_check) is False

    # 2) BackupManager.__init__ 的 os.makedirs 失败包装为 BackupPrePublishError，同样回落为 failed/backup_failed。
    real_makedirs = os.makedirs

    def fail_backup_dir_makedirs(name, *args, **kwargs):
        if os.fspath(name) == str(system_api.backups):
            raise PermissionError(errno.EACCES, "cannot mkdir backups")
        return real_makedirs(name, *args, **kwargs)

    with monkeypatch.context() as init_patch:
        init_patch.setattr(backup_module.os, "makedirs", fail_backup_dir_makedirs)
        init_failed = system_api.file_action("create")
    assert init_failed.status_code == 200, init_failed.get_data(as_text=True)
    init_op = init_failed.get_json()["data"]["operation"]
    assert init_op["state"] == "failed" and init_op["code"] == "backup_failed"
    assert host.status["state"] == "ready"

    # 3) os.replace 抛 OSError 且 os.lstat 确证 FileNotFoundError -> BackupPrePublishError -> failed/backup_failed。
    real_replace = os.replace

    def fail_backup_replace(src, dst):
        if str(dst).endswith(".db") and "aps_backup_" in str(dst):
            raise OSError(errno.EACCES, "replace denied")
        return real_replace(src, dst)

    with monkeypatch.context() as replace_missing_patch:
        replace_missing_patch.setattr(backup_module.os, "replace", fail_backup_replace)
        missing_failed = system_api.file_action("create")
    assert missing_failed.status_code == 200, missing_failed.get_data(as_text=True)
    missing_op = missing_failed.get_json()["data"]["operation"]
    assert missing_op["state"] == "failed" and missing_op["code"] == "backup_failed"
    assert host.status["state"] == "ready"

    # 4) os.replace 抛 OSError 但 os.lstat 抛 PermissionError（不可证未落地）-> 原样重抛走 recovery_required。
    real_lstat = os.lstat

    def lstat_denied(target_path):
        if str(target_path).endswith(".db") and "aps_backup_" in str(target_path):
            raise PermissionError(errno.EACCES, "cannot lstat target")
        return real_lstat(target_path)

    with monkeypatch.context() as ambiguous_patch:
        ambiguous_patch.setattr(backup_module.os, "replace", fail_backup_replace)
        ambiguous_patch.setattr(backup_module.os, "lstat", lstat_denied)
        ambiguous = system_api.file_action("create")
    assert ambiguous.status_code == 200, ambiguous.get_data(as_text=True)
    ambiguous_op = ambiguous.get_json()["data"]["operation"]
    assert ambiguous_op["state"] == "recovery_required" and ambiguous_op["code"] == "storage_failure"
    assert host.status["state"] == "recovery_required" and host.status["job_ref"] == ambiguous_op["job_ref"]
    assert issubclass(BackupPrePublishError, OSError)


def test_execute_file_checking_write_failure_single_falls_back_and_persistent_returns_503_unconfirmed(
    system_api, monkeypatch
):
    """RC-B：checking 单次写盘失败回落为 failed/storage_failure 且宿主保持 ready；连续写盘失败返回 503 maintenance_unconfirmed + job_ref。"""
    enable_restore(system_api)
    host = restore_host(system_api.app)
    assert host is not None
    real_record = SystemMaintenanceJournal.record

    # 1) checking 单次 OSError，后续 _finish 写 failed 成功 -> 200 failed/storage_failure，宿主保持 ready。
    def fail_checking_once(journal, row, state, **values):
        if state == "checking":
            raise OSError(errno.ENOSPC, "transient checking disk full")
        return real_record(journal, row, state, **values)

    with monkeypatch.context() as single_patch:
        single_patch.setattr(SystemMaintenanceJournal, "record", fail_checking_once)
        single_resp = system_api.file_action("create")
    assert single_resp.status_code == 200, single_resp.get_data(as_text=True)
    single_op = single_resp.get_json()["data"]["operation"]
    assert single_op["state"] == "failed" and single_op["code"] == "storage_failure"
    assert host.status["state"] == "ready"
    assert system_api.client.get("/api/workbench/v1/system/backups", buffered=True).status_code == 200

    # 2) checking 与 _finish(failed) 均因磁盘满失败 -> 503 maintenance_unconfirmed 且携带 job_ref。
    def fail_checking_and_failed(journal, row, state, **values):
        if state in ("checking", "failed"):
            raise OSError(errno.ENOSPC, "persistent disk full")
        return real_record(journal, row, state, **values)

    monkeypatch.setattr(SystemMaintenanceJournal, "record", fail_checking_and_failed)
    persistent_resp = system_api.file_action("create")
    assert persistent_resp.status_code == 503, persistent_resp.get_data(as_text=True)
    payload = persistent_resp.get_json()
    assert payload["error"]["code"] == "maintenance_unconfirmed"
    bound_ref = host.status["job_ref"]
    assert host.status["state"] == "recovery_required" and bound_ref is not None and len(bound_ref) == 32
    assert bound_ref in payload["error"]["message"]


def test_hot_recovery_page_historical_reference_syncs_active_job_reuses_history_and_tolerates_active_error(
    system_api, monkeypatch
):
    """RC-F1：热恢复页显式查历史单时复用 _history 记录不重复开文件，并同步观察当前活跃单更新页首 host 与排序后 recent_records；活跃单观察失败不阻断历史展示。"""
    import itertools

    from web.bootstrap import workbench_system_restore_view as restore_view
    from web.runtime_host import install_wall_clock

    ticks = itertools.count(0)
    install_wall_clock(system_api.app, lambda: datetime(2026, 11, 27, 10, 0) + timedelta(seconds=next(ticks)))

    created = system_api.file_action("create")
    assert created.status_code == 200
    history_ref = created.get_json()["data"]["operation"]["job_ref"]
    enable_restore(system_api)
    host = restore_host(system_api.app)
    assert host is not None

    entered_history = threading.Event()
    entered_publish = threading.Event()
    real_history = restore_view._history
    real_publish = host._publish_restore_result
    real_read_bytes = SystemMaintenanceJournal._read_bytes
    history_file_reads = []
    history_file_reads_lock = threading.Lock()
    track_reads = threading.Event()

    def counted_read_bytes(journal, path):
        if track_reads.is_set() and os.path.basename(path) == history_ref + ".json":
            with history_file_reads_lock:
                history_file_reads.append(path)
        return real_read_bytes(journal, path)

    def paused_history(journal, logger):
        result = real_history(journal, logger)
        entered_history.set()
        assert entered_publish.wait(timeout=5)
        return result

    def paused_publish(replace_record, updated):
        assert entered_history.wait(timeout=5)

        def inner_replace():
            replace_record()
            entered_publish.set()
            time.sleep(0.05)

        return real_publish(inner_replace, updated)

    monkeypatch.setattr(SystemMaintenanceJournal, "_read_bytes", counted_read_bytes)
    monkeypatch.setattr(restore_view, "_history", paused_history)
    monkeypatch.setattr(host, "_publish_restore_result", paused_publish)

    post_box = {}
    diag_box = {}

    def run_restore():
        post_box["response"] = system_api.file_action("restore")

    def run_history_query():
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if host.static_status()["state"] == "restoring":
                break
            time.sleep(0.005)
        else:
            raise AssertionError("restore did not reach restoring state")
        track_reads.set()
        with system_api.app.test_client() as client:
            resp = client.get("/", query_string={"reference": history_ref, "download": "diagnostic"}, buffered=True)
            diag_box["status"] = resp.status_code
            diag_box["payload"] = resp.get_json()

    t_post = threading.Thread(target=run_restore)
    t_query = threading.Thread(target=run_history_query)
    t_post.start()
    t_query.start()
    t_post.join(timeout=15)
    t_query.join(timeout=15)
    assert not t_post.is_alive() and not t_query.is_alive()
    assert post_box["response"].status_code == 200
    active_ref = post_box["response"].get_json()["data"]["operation"]["job_ref"]

    assert diag_box["status"] == 200
    diag = diag_box["payload"]
    # 历史单只被 _history 读过一次，_lookup 复用 records_by_ref 不二次开文件。
    assert len(history_file_reads) == 1
    assert diag["query"]["reference"] == history_ref
    assert diag["result"]["operation"]["job_ref"] == history_ref
    assert diag["host"]["state"] == "restart_required"
    assert diag["result"]["host"]["state"] == "restart_required"
    assert diag["recent_records"][0]["job_ref"] == active_ref
    assert diag["recent_records"][0]["state"] == "succeeded"

    # 活跃恢复单已终态完成后，查历史单的 HTML 页首状态仍按活跃单判定为已结束，同时提示正在看历史记录。
    monkeypatch.setattr(restore_view, "_history", real_history)
    page_resp = system_api.client.get("/", query_string={"reference": history_ref})
    assert page_resp.status_code == 503
    page_html = page_resp.get_data(as_text=True)
    assert "维护已结束，请重启整个软件" in page_html
    assert "请关闭整个 APS 软件后重新启动。" in page_html
    assert "当前显示历史维护记录；软件仍处于维护停止状态。" in page_html
    assert "系统已暂停，维护结果待确认" not in page_html
    assert history_ref in page_html

    # 活跃单 observe_job 失败（OSError/RuntimeError）时容错，不阻断历史单详情展示，页首退回待确认。
    real_read_job_bytes = SystemMaintenanceJournal.read_job_bytes
    failed_active_reads = []

    def fail_active_read_job_bytes(journal, job_ref):
        if job_ref == active_ref:
            failed_active_reads.append(job_ref)
            raise OSError(errno.EIO, "active record temporarily unreadable")
        return real_read_job_bytes(journal, job_ref)

    monkeypatch.setattr(SystemMaintenanceJournal, "read_job_bytes", fail_active_read_job_bytes)
    fallback = system_api.client.get("/", query_string={"reference": history_ref, "download": "diagnostic"})
    assert fallback.status_code == 200
    fb_diag = fallback.get_json()
    assert fb_diag["query_error"] is None
    assert fb_diag["active_error"] is not None and "当前维护记录损坏或读不出来" in fb_diag["active_error"]
    assert fb_diag["result"]["operation"]["job_ref"] == history_ref

    fallback_html_resp = system_api.client.get("/", query_string={"reference": history_ref})
    assert fallback_html_resp.status_code == 503
    fallback_html = fallback_html_resp.get_data(as_text=True)
    assert "系统已暂停，维护结果待确认" in fallback_html
    assert "当前维护记录损坏或读不出来" in fallback_html
    assert "维护已结束，请重启整个软件" not in fallback_html
    assert history_ref in fallback_html
    assert failed_active_reads == [active_ref, active_ref]


def test_accept_restore_fsync_runs_outside_host_lock_and_checking_failure_stops_host(system_api, monkeypatch):
    """OD05：恢复受理 accepted/checking 两次落盘的 os.fsync 不在 host._lock 临界区内，并发 static_status 不被阻塞；
    accepted 发布后 checking 写盘失败时，宿主置为 recovery_required + bound job_ref 并返回 503 maintenance_unconfirmed。"""
    system_api.backup()
    enable_restore(system_api)
    host = restore_host(system_api.app)
    assert host is not None

    original_fsync = os.fsync
    real_accept = SystemFileWorkspace._accept
    in_accept = [False]
    observed_states = []

    def traced_accept(workspace, *args, **kwargs):
        in_accept[0] = True
        try:
            return real_accept(workspace, *args, **kwargs)
        finally:
            in_accept[0] = False

    def observed_fsync(fd):
        if in_accept[0] and not stat.S_ISDIR(os.fstat(fd).st_mode):
            with ThreadPoolExecutor(max_workers=1) as pool:
                status = pool.submit(host.static_status).result(timeout=2)
            observed_states.append(status["state"])
        return original_fsync(fd)

    monkeypatch.setattr(SystemFileWorkspace, "_accept", traced_accept)
    monkeypatch.setattr(os, "fsync", observed_fsync)
    response = system_api.file_action("restore")
    assert response.status_code == 200, response.get_data(as_text=True)
    # accepted 与 checking 两次文件 fsync 时另一线程都能无阻塞读取 host.static_status()。
    assert observed_states == ["ready", "ready"]


def test_accept_restore_checking_write_failure_marks_host_recovery_required_with_bound_job(system_api, monkeypatch):
    """OD05 异常收敛：accepted 落盘绑定 job_ref 后、checking 写盘抛 OSError，宿主转 recovery_required 并返 503。"""
    system_api.backup()
    enable_restore(system_api)
    host = restore_host(system_api.app)
    assert host is not None

    real_record = SystemMaintenanceJournal.record

    def fail_checking(journal, row, state, **values):
        if state == "checking":
            raise OSError(errno.ENOSPC, "checking disk full")
        return real_record(journal, row, state, **values)

    monkeypatch.setattr(SystemMaintenanceJournal, "record", fail_checking)
    response = system_api.file_action("restore")
    assert response.status_code == 503, response.get_data(as_text=True)
    payload = response.get_json()
    assert payload["error"]["code"] == "maintenance_unconfirmed"
    status = host.static_status()
    assert status["state"] == "recovery_required" and status["job_ref"] is not None and len(status["job_ref"]) == 32
    assert status["job_ref"] in payload["error"]["message"]


@pytest.mark.parametrize("action", ["create", "delete", "restore"])
def test_pre_publish_accepted_fsync_enospc_returns_503_unavailable_and_keeps_host_ready(
    system_api, monkeypatch, action
):
    """R6 BLOCKER：create/delete/restore 在 accepted 临时文件首次 os.fsync 报 ENOSPC 时，
    磁盘零维护记录、备份与主库未改动，返回 503 maintenance_unavailable（committed=False），
    宿主维持 ready，后续普通读取 GET /backups 仍返回 200。"""
    from core.services.workbench.facts import system_journal as journal_module

    if action in ("delete", "restore"):
        system_api.backup()
    enable_restore(system_api)
    host = restore_host(system_api.app)
    assert host is not None
    selected = system_api.selected() if action in ("delete", "restore") else None
    backups_before = sorted(path.name for path in system_api.backups.iterdir())
    original_db = _database_dump(system_api)

    real_fsync = journal_module.os.fsync
    injected = [False]

    def fail_first_file_fsync(fd):
        if not injected[0] and not stat.S_ISDIR(os.fstat(fd).st_mode):
            injected[0] = True
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(journal_module.os, "fsync", fail_first_file_fsync)
        response = system_api.file_action(action, selected)

    assert injected[0] is True
    assert response.status_code == 503, response.get_data(as_text=True)
    payload = response.get_json()
    assert payload["ok"] is False and payload["committed"] is False
    assert payload["error"]["code"] == "maintenance_unavailable"
    assert system_api.journal().collection() == []
    assert list(system_api.journal_dir.glob("*.tmp")) == []
    status = host.status
    assert (status["state"], status["job_ref"], status["operations_available"]) == ("ready", None, True)
    assert sorted(path.name for path in system_api.backups.iterdir()) == backups_before
    assert _database_dump(system_api) == original_db
    follow_up = system_api.get("/backups")
    assert follow_up.status_code == 200, follow_up.get_data(as_text=True)


def test_maintenance_gate_and_detection_failure_emit_direct_v1_envelope(db_env, monkeypatch):
    """OD-15：/api/workbench/v1/ 命中维护门禁或状态检测失败时由 factory 直接返回 v1 失败信封，非 v1 保持原 JSON 契约。"""
    from web.bootstrap import factory

    app = factory.create_app_core()
    client = app.test_client()

    with monkeypatch.context() as patch:
        patch.setattr(factory, "is_maintenance_window_active", lambda *_args, **_kwargs: True)
        v1_resp = client.get("/api/workbench/v1/system/backups")
        legacy_resp = client.get("/api/legacy-probe", headers={"Accept": "application/json"})
    assert v1_resp.status_code == 503
    assert v1_resp.headers["Cache-Control"] == "no-store"
    v1_body = v1_resp.get_json()
    assert v1_body["ok"] is False and v1_body["committed"] is False
    assert v1_body["error"]["code"] == "service_unavailable"
    assert "刷新" not in v1_body["error"]["message"]
    assert legacy_resp.status_code == 503
    assert legacy_resp.get_json()["success"] is False

    def fail_detection(*_args, **_kwargs):
        raise OSError("lock probe failed")

    with monkeypatch.context() as patch:
        patch.setattr("core.infrastructure.maintenance_lock.read_maintenance_lock_state", fail_detection)
        v1_err = client.get("/api/workbench/v1/system/backups")
        legacy_err = client.get("/api/legacy-probe", headers={"Accept": "application/json"})
    assert v1_err.status_code == 500
    assert v1_err.headers["Cache-Control"] == "no-store"
    v1_err_body = v1_err.get_json()
    assert v1_err_body["ok"] is False and v1_err_body["committed"] is False
    assert v1_err_body["error"]["code"] == "request_failed"
    assert "刷新" not in v1_err_body["error"]["message"]
    assert legacy_err.status_code == 500
    assert legacy_err.get_json()["success"] is False


def test_config_save_four_step_lock_order_error_split_stale_heal_and_replay(db_env, monkeypatch, caplog):
    """§3.2.1：config/save 经真实 create_app 工厂延迟开库 + 预留锁序，覆盖零触库早拒、并发互斥 503、陈旧锁自愈、成功仅 2 次回执查询、500 二分（request_failed vs storage_failure）与无窗重放。"""
    import importlib
    import threading
    from contextlib import contextmanager

    from core.infrastructure import maintenance_lock
    from web.bootstrap import factory

    app = importlib.import_module("app").create_app()
    client = app.test_client()
    db_file = Path(app.config["DATABASE_PATH"]).resolve()

    opened = []
    receipt_selects = []
    real_get_connection = factory.get_connection

    def tracked_get_connection(database, *args, **kwargs):
        opened.append(os.fspath(database))
        conn = real_get_connection(database, *args, **kwargs)
        conn.set_trace_callback(
            lambda sql: receipt_selects.append(sql)
            if sql.lstrip().upper().startswith("SELECT") and "WorkbenchCommandReceipts" in sql
            else None
        )
        return conn

    monkeypatch.setattr(factory, "get_connection", tracked_get_connection)

    def read_config():
        resp = client.get("/api/workbench/v1/system/config")
        assert resp.status_code == 200, resp.get_json()
        return resp.get_json()["data"]

    def post_save(input_value, write_token, *, key):
        return client.post(
            "/api/workbench/v1/system/config/save",
            json={"request_key": key, "write_token": write_token, "input": input_value},
        )

    config = read_config()
    values = dict(config["values"], auto_backup_keep_days=14)
    token = config["write_context"]["write_token"]

    # 1) Step 1：即使磁盘存在活跃 .maintenance.lock 且锁读取探测挂载抛错桩，结构错误 400 与配置值越界 422 依然直接返回 400/422，零锁文件 I/O、零预留锁、零开库。
    opened.clear()
    reserve_calls = []
    real_reserve = maintenance_lock.reserve_maintenance_mutex

    @contextmanager
    def tracked_reserve():
        reserve_calls.append("reserve")
        with real_reserve() as ok:
            yield ok

    monkeypatch.setattr("web.routes.workbench.system_actions.reserve_maintenance_mutex", tracked_reserve)
    active_lock = Path(str(db_file) + ".maintenance.lock")
    active_lock.write_text(f"pid={os.getpid()} action=active ts={datetime.now().isoformat()}", encoding="utf-8")
    try:
        with monkeypatch.context() as patch:
            patch.setattr(
                maintenance_lock,
                "read_maintenance_lock_state",
                lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("Step 1 准入前绝不读取维护锁文件")),
            )
            bad_shape = client.post("/api/workbench/v1/system/config/save", json={"bad": 1})
            assert bad_shape.status_code == 400
            bad_val = post_save({**values, "auto_backup_keep_days": 999}, token, key="cfg-bad-val-0001")
            assert bad_val.status_code == 422
    finally:
        active_lock.unlink()
    assert opened == [] and reserve_calls == []

    # 2) Step 2：另一线程持有 _MAINT_MUTEX 时立即返 503 service_unavailable，零开库。
    entered = threading.Event()
    release_bg = threading.Event()

    def hold_mutex():
        with maintenance_lock.reserve_maintenance_mutex() as got:
            assert got is True
            entered.set()
            release_bg.wait(timeout=5)

    holder = threading.Thread(target=hold_mutex, daemon=True)
    holder.start()
    assert entered.wait(timeout=5)
    try:
        opened.clear()
        busy_resp = post_save(values, token, key="cfg-mutex-busy-0001")
        assert busy_resp.status_code == 503
        assert busy_resp.get_json()["error"]["code"] == "service_unavailable"
        assert opened == []
    finally:
        release_bg.set()
        holder.join(timeout=5)

    # 3) 陈旧维护锁自愈 + R2-m02 回执查询计数：超过陈旧阈值且 PID 不存在的锁文件被自动清理，config/save 正常 200 committed，且成功路径严格只查 2 次回执表。
    lock_file = Path(str(db_file) + ".maintenance.lock")
    lock_file.write_text("pid=99999999 action=stale ts=2020-01-01T00:00:00", encoding="utf-8")
    receipt_selects.clear()
    healed = post_save(values, token, key="cfg-heal-commit-0001")
    assert healed.status_code == 200 and healed.get_json()["result"] == "committed", healed.get_json()
    assert not lock_file.exists()
    assert len(receipt_selects) == 2

    # 4a) 原票仍有效时的同键重放：先确认原票在注册表内仍有效，重放时在 replay_prepared 直接短路返回 200 replayed=True，
    #     严格 1 次回执查询、0 次验票、0 次 maintenance_window 领窗、0 次外部日志扫描（进程内互斥预留仍走 1 次）。
    with app.app_context():
        assert system_context.admit_system_token("config", token).token == token
    admit_calls = []
    window_calls = []
    journal_scans = []
    real_admit_token = system_actions.admit_system_token
    real_window = system_actions.maintenance_window
    real_json_paths = SystemMaintenanceJournal._json_paths

    def tracked_admit_token(kind, tok):
        admit_calls.append((kind, tok))
        return real_admit_token(kind, tok)

    @contextmanager
    def tracked_window(*args, **kwargs):
        window_calls.append((args, kwargs))
        with real_window(*args, **kwargs) as state:
            yield state

    def tracked_json_paths(self):
        journal_scans.append(self.directory)
        return real_json_paths(self)

    with monkeypatch.context() as patch:
        patch.setattr(system_actions, "admit_system_token", tracked_admit_token)
        patch.setattr(system_actions, "maintenance_window", tracked_window)
        patch.setattr(SystemMaintenanceJournal, "_json_paths", tracked_json_paths)
        patch.setattr(
            maintenance_lock,
            "create_fixed_file_exclusive",
            lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not create maintenance lock")),
        )
        receipt_selects.clear()
        reserve_calls.clear()
        replayed_live = post_save(values, token, key="cfg-heal-commit-0001")
        replayed_live_body = replayed_live.get_json()
        assert replayed_live.status_code == 200 and replayed_live_body["replayed"] is True
        assert replayed_live_body["result"] == "committed"
        assert len(receipt_selects) == 1
        assert admit_calls == []
        assert window_calls == []
        assert journal_scans == []
        assert len(reserve_calls) == 1

        # 4b) 坏票场景：同键带坏票重放与异键坏票拒绝均在领窗与外部日志扫描前短路。
        receipt_selects.clear()
        replayed = post_save(values, "expired-or-unused-token", key="cfg-heal-commit-0001")
        assert replayed.status_code == 200 and replayed.get_json()["replayed"] is True
        assert len(receipt_selects) == 1
        assert admit_calls == []
        assert window_calls == []
        assert journal_scans == []

        receipt_selects.clear()
        stale_tok = post_save(values, "bad-token", key="cfg-stale-token-0001")
        assert stale_tok.status_code == 409 and stale_tok.get_json()["error"]["code"] == "stale_write"
        assert len(receipt_selects) == 2
        assert len(admit_calls) == 1
        assert window_calls == []
        assert journal_scans == []

    # 5) 异常二分：Step 4 门内再次探测锁抛 lock_state_unavailable -> 500 request_failed（与日志同 request_ref）；
    #    Step 3 开库异常 -> 500 storage_failure。
    fresh_cfg = read_config()
    fresh_tok = fresh_cfg["write_context"]["write_token"]
    next_values = dict(fresh_cfg["values"], auto_backup_keep_days=15)

    probe_count = [0]
    real_active = maintenance_lock.is_maintenance_window_active

    def fail_on_window_probe(db_path, *, logger):
        probe_count[0] += 1
        if probe_count[0] >= 2:
            raise maintenance_lock.MaintenanceWindowError("lock_state_unavailable", "window probe broke")
        return real_active(db_path, logger=logger)

    caplog.clear()
    with monkeypatch.context() as patch:
        patch.setattr(factory, "is_maintenance_window_active", fail_on_window_probe)
        patch.setattr(maintenance_lock, "is_maintenance_window_active", fail_on_window_probe)
        with caplog.at_level(logging.ERROR):
            lock_err = post_save(next_values, fresh_tok, key="cfg-step4-lock-err-01")
    assert probe_count == [2]
    assert lock_err.status_code == 500
    lock_err_json = lock_err.get_json()["error"]
    assert lock_err_json["code"] == "request_failed"
    assert lock_err_json["request_ref"] in caplog.text

    with monkeypatch.context() as patch:
        patch.setattr(
            factory,
            "get_connection",
            lambda *_a, **_k: (_ for _ in ()).throw(sqlite3.OperationalError("cannot open db")),
        )
        db_err = post_save(next_values, fresh_tok, key="cfg-step3-db-err-001")
    assert db_err.status_code == 500
    assert db_err.get_json()["error"]["code"] == "storage_failure"


def test_journal_replace_error_classifies_initial_missing_as_pre_publish_and_preserves_landed_or_followup_oserror(
    tmp_path, monkeypatch
):
    """R7：初始 begin() 的 os.replace 失败且锁内 os.lstat 确证未落地 -> JournalPrePublishError；
    若文件已落地、os.lstat 报其他 OSError，或非初始状态迁移 replace 失败，均原样重抛原始 OSError（不误包为 JournalPrePublishError）。"""
    from core.services.workbench.facts import system_journal as journal_module
    from core.services.workbench.facts.system_journal import JournalPrePublishError

    database = tmp_path / "replace_case.db"
    journal_dir = tmp_path / "replace_case.db.system-journal"
    journal_dir.mkdir()
    journal = SystemMaintenanceJournal(str(journal_dir), str(database))
    scope = journal.admission()
    real_replace = journal_module.os.replace
    real_lstat = journal_module.os.lstat

    # 1) 初始 begin() replace 失败且目标未落地 -> JournalPrePublishError
    def fail_before_land(src, dst):
        raise PermissionError(errno.EACCES, "replace blocked", src, None, dst)

    with monkeypatch.context() as patch:
        patch.setattr(journal_module.os, "replace", fail_before_land)
        with pytest.raises(JournalPrePublishError):
            journal.begin("create", database_scope=scope, now=datetime(2026, 10, 31, 8, 0))
    assert list(journal_dir.iterdir()) == []

    # 2) 初始 begin() replace 已实际落盘却仍抛 OSError -> 原样重抛 OSError（非 JournalPrePublishError）
    def fail_after_land(src, dst):
        real_replace(src, dst)
        raise OSError(errno.EIO, "post-rename i/o error", src, None, dst)

    with monkeypatch.context() as patch:
        patch.setattr(journal_module.os, "replace", fail_after_land)
        with pytest.raises(OSError) as landed_err:
            journal.begin("create", database_scope=scope, now=datetime(2026, 10, 31, 8, 1))
    assert not isinstance(landed_err.value, JournalPrePublishError)
    landed_files = list(journal_dir.glob("*.json"))
    assert len(landed_files) == 1
    landed_files[0].unlink()

    # 3) 初始 begin() replace 失败且 os.lstat 抛 PermissionError（无法确证未落地）-> 原样重抛 OSError
    def deny_lstat(path):
        if os.fspath(path).endswith(".json"):
            raise PermissionError(errno.EACCES, "lstat denied", path)
        return real_lstat(path)

    with monkeypatch.context() as patch:
        patch.setattr(journal_module.os, "replace", fail_before_land)
        patch.setattr(journal_module.os, "lstat", deny_lstat)
        with pytest.raises(PermissionError) as ambiguous_err:
            journal.begin("create", database_scope=scope, now=datetime(2026, 10, 31, 8, 2))
    assert not isinstance(ambiguous_err.value, JournalPrePublishError)

    # 4) 非初始迁移 record() 的 replace 失败 -> 原样重抛 OSError（不误包为 JournalPrePublishError）
    row = journal.begin("create", database_scope=scope, now=datetime(2026, 10, 31, 8, 3))
    with monkeypatch.context() as patch:
        patch.setattr(journal_module.os, "replace", fail_before_land)
        with pytest.raises(PermissionError) as followup_err:
            journal.record(row, "checking", now=datetime(2026, 10, 31, 8, 4))
    assert not isinstance(followup_err.value, JournalPrePublishError)


def test_app_main_cold_recovery_constructs_zero_flask_and_zero_sqlite_connections(tmp_path, monkeypatch):
    """P1 冷恢复真零 Flask 分流：app_main 拿锁后发现未决维护日志，直接托管纯 WSGI 冷恢复宿主，
    全程 0 次构造 Flask、0 次 sqlite3.connect，完整响应 health/restore-host/jobs/恢复页/host-stop 并释放锁。"""
    import urllib.error
    import urllib.request
    from dataclasses import replace

    from core.services.workbench.facts.system_journal import system_journal_directory
    from web.bootstrap import entrypoint as entrypoint_mod
    from web.bootstrap import factory as factory_mod
    from web.bootstrap.app_config import ProductionConfig
    from web.bootstrap.workbench_system_restore_recovery import ColdSystemRestoreRecoveryApp

    runtime_dir = tmp_path / "cold-recovery-runtime"
    runtime_dir.mkdir()
    anchor_file = runtime_dir / "app.py"
    anchor_file.write_text("# anchor\n", encoding="utf-8")
    database = runtime_dir / "db" / "aps.db"
    logs = runtime_dir / "logs"
    journal_dir = Path(system_journal_directory(str(database)))
    journal_dir.mkdir(parents=True)

    unfinished = SystemMaintenanceJournal(str(journal_dir), str(database))
    unfinished_scope = unfinished.admission()
    pending_row = unfinished.begin("restore", database_scope=unfinished_scope, now=datetime(2026, 11, 27, 9, 0))

    monkeypatch.setenv("APS_ENV", "production")
    monkeypatch.setenv("APS_DB_PATH", str(database))
    monkeypatch.setenv("APS_LOG_DIR", str(logs))
    monkeypatch.setenv("APS_PORT", "0")

    flask_inits = []
    sqlite_connects = []
    served_hosts = []
    probe_results = {}

    def forbid_flask(*args, **kwargs):
        flask_inits.append((args, kwargs))
        raise AssertionError("Cold recovery must never construct Flask")

    def forbid_sqlite(*args, **kwargs):
        sqlite_connects.append((args, kwargs))
        raise AssertionError("Cold recovery must never call sqlite3.connect")

    monkeypatch.setattr(factory_mod, "Flask", forbid_flask)
    monkeypatch.setattr(sqlite3, "connect", forbid_sqlite)

    saved_logger = logging.getLogger(ProductionConfig.APP_NAME)
    saved_handlers, saved_level = list(saved_logger.handlers), saved_logger.level
    saved_logger.handlers = []

    def serve_and_probe(*, server):
        served_hosts.append(server.app.app)
        host, port = server.server_address[:2]
        base = f"http://{host}:{port}"
        token = server.app.app.config["APS_RUNTIME_SHUTDOWN_TOKEN"]

        def run_probes():
            try:
                # 1. /system/health -> 503 recovery_required
                try:
                    urllib.request.urlopen(base + "/system/health", timeout=5)
                except urllib.error.HTTPError as exc:
                    probe_results["health_status"] = exc.code
                    probe_results["health_body"] = json.loads(exc.read().decode("utf-8"))
                # 2. /api/workbench/v1/system/restore-host -> 200
                with urllib.request.urlopen(base + "/api/workbench/v1/system/restore-host", timeout=5) as resp:
                    probe_results["restore_host_status"] = resp.status
                    probe_results["restore_host_body"] = json.loads(resp.read().decode("utf-8"))
                # 3. /api/workbench/v1/system/jobs/<job_ref> -> 200 single-file read
                with urllib.request.urlopen(
                    base + "/api/workbench/v1/system/jobs/" + pending_row["job_ref"], timeout=5
                ) as resp:
                    probe_results["job_status"] = resp.status
                    probe_results["job_body"] = json.loads(resp.read().decode("utf-8"))
                # 4. / -> 503 recovery page
                try:
                    urllib.request.urlopen(base + "/", timeout=5)
                except urllib.error.HTTPError as exc:
                    probe_results["page_status"] = exc.code
                    probe_results["page_body"] = exc.read().decode("utf-8")
                # 5. /system/runtime/host-stop -> 202 and stops server cleanly
                req = urllib.request.Request(
                    base + "/system/runtime/host-stop",
                    method="POST",
                    headers={"X-APS-Shutdown-Token": token},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    probe_results["stop_status"] = resp.status
                    probe_results["stop_body"] = json.loads(resp.read().decode("utf-8"))
            except Exception as exc:
                probe_results["error"] = exc
                server.shutdown()

        probe_thread = threading.Thread(target=run_probes, daemon=True)
        probe_thread.start()
        factory_mod.serve_runtime_app(server=server)
        probe_thread.join(timeout=10)

    deps = replace(entrypoint_mod._default_deps(), serve_runtime_app=serve_and_probe)
    try:
        rc = entrypoint_mod.app_main(anchor_file=str(anchor_file), argv=[], deps=deps)
    finally:
        for handler in saved_logger.handlers:
            handler.close()
        saved_logger.handlers = saved_handlers
        saved_logger.setLevel(saved_level)

    assert rc == 0, probe_results
    assert "error" not in probe_results, probe_results["error"]
    assert flask_inits == []
    assert sqlite_connects == []
    assert not database.exists()
    assert len(served_hosts) == 1 and isinstance(served_hosts[0], ColdSystemRestoreRecoveryApp)
    assert probe_results["health_status"] == 503
    assert probe_results["health_body"]["status"] == "recovery_required"
    assert probe_results["restore_host_status"] == 200
    assert probe_results["restore_host_body"]["data"]["host"]["job_ref"] == pending_row["job_ref"]
    assert probe_results["job_status"] == 200
    assert probe_results["job_body"]["data"]["operation"]["job_ref"] == pending_row["job_ref"]
    assert probe_results["page_status"] == 503
    assert pending_row["job_ref"] in probe_results["page_body"]
    assert probe_results["stop_status"] == 202
    assert probe_results["stop_body"]["status"] == "shutting_down"
    # 停机走同一把锁释放链：运行锁和运行时契约文件均已清理。
    assert not (logs / "aps_runtime.lock").exists()
    assert not (logs / "aps_runtime.json").exists()


def test_system_config_save_step0_rejects_bad_token_and_replays_without_maintenance_window(system_api, monkeypatch):
    """M4：请求通过全局开库门禁进入路由后，坏票/错 kind 免领 maintenance_window 与免扫 journal，已提交同键回放免领 maintenance_window，且正常保存只解析一次写票。"""
    from web.routes.workbench import system_actions, system_context

    config_view = system_api.read("/config")["data"]
    save_token = config_view["write_context"]["write_token"]
    updated_values = {**config_view["values"], "auto_backup_enabled": "no"}
    # 取一张不同 kind（create）的合法系统令牌模拟错 kind。
    wrong_kind_token = system_api.read("/backups")["data"]["create_context"]["write_token"]

    def forbid_window(*_args, **_kwargs):
        raise AssertionError("Step-0 坏票拒收或已提交同键回放免领 maintenance_window")

    def forbid_journal(*_args, **_kwargs):
        raise AssertionError("Step-0 坏票拒收免扫维护日志")

    with monkeypatch.context() as patch:
        patch.setattr(system_actions, "maintenance_window", forbid_window)
        patch.setattr(system_context, "read_journal", forbid_journal)
        patch.setattr(system_actions, "read_journal", forbid_journal)
        for bad_token, req_key in (
            ("nonexistent-config-token", "m4-bad-token-00001"),
            (wrong_kind_token, "m4-wrong-kind-0001"),
        ):
            resp = system_api.post("/config/save", updated_values, bad_token, key=req_key)
            assert resp.status_code == 409, resp.get_data(as_text=True)
            assert resp.get_json()["error"]["code"] == "stale_write"

    # 正常保存一次：Step-0 先纯内存验票，进维护窗后 confirm_system_context 再重验一次防跨等待窗口过期（共 2 次）。
    resolve_calls = []
    orig_resolve = system_context.resolve_public_token

    def tracked_resolve(*args, **kwargs):
        resolve_calls.append((args, kwargs))
        return orig_resolve(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(system_context, "resolve_public_token", tracked_resolve)
        first = system_api.post("/config/save", updated_values, save_token, key="m4-replay-no-window-01")
    assert first.status_code == 200, first.get_data(as_text=True)
    assert len(resolve_calls) == 2
    first_body = first.get_json()
    assert first_body["replayed"] is False

    # 跨等待窗口过期保护：Step-0 通过后、进入 maintenance_window 时令牌已失效，confirm_system_context 拒 409 stale_write 且不落库。
    from web.public_token_registry import drop_public_token

    fresh_config = system_api.read("/config")["data"]
    expiring_token = fresh_config["write_context"]["write_token"]
    reverted_values = {**fresh_config["values"], "auto_backup_enabled": "yes"}
    orig_window = system_actions.maintenance_window

    def expire_on_window(*args, **kwargs):
        drop_public_token(system_context.SCOPE, expiring_token)
        return orig_window(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(system_actions, "maintenance_window", expire_on_window)
        expired_in_window = system_api.post(
            "/config/save", reverted_values, expiring_token, key="m4-expired-in-window-01"
        )
    assert expired_in_window.status_code == 409, expired_in_window.get_data(as_text=True)
    assert expired_in_window.get_json()["error"]["code"] == "stale_write"
    assert system_api.read("/config")["data"]["values"]["auto_backup_enabled"] == "no"

    # 已提交同键在维护窗不可用且写票失效时直接重放，免领 maintenance_window 并返回 200 replayed=True。
    with monkeypatch.context() as patch:
        patch.setattr(system_actions, "maintenance_window", forbid_window)
        replayed = system_api.post(
            "/config/save", updated_values, "expired-token-ignored-on-replay", key="m4-replay-no-window-01"
        )
    assert replayed.status_code == 200, replayed.get_data(as_text=True)
    assert replayed.get_json() == {**first_body, "replayed": True}


def test_backup_create_and_delete_terminal_events_visible_and_filterable_in_maintenance_records(system_api):
    """MAJOR 3：手动创建与删除备份的外部维护记录均投影到 /backups 清单，删除后仍可追溯并支持按类型筛选。"""
    created_resp = system_api.file_action("create")
    assert created_resp.status_code == 200, created_resp.get_data(as_text=True)
    created_op = created_resp.get_json()["data"]["operation"]
    filename = created_op["filename"]

    after_create = system_api.read("/backups", page_size=25)["data"]
    sources_text = " ".join(item["message"] for item in after_create["sources"])
    assert "已核对的维护操作记录" in sources_text
    (file_row,) = [row for row in after_create["rows"] if row["record_kind"] == "backup_file"]
    (create_event,) = [row for row in after_create["rows"] if row["record_kind"] == "backup_create_event"]
    assert (create_event["type"], create_event["event_source"], create_event["event_ref"], create_event["status"]) == (
        "backup_create", "external_maintenance_journal", created_op["job_ref"], "succeeded"
    )
    assert create_event["summary"] == "新增备份 · " + filename

    deleted_resp = system_api.file_action("delete", file_row)
    assert deleted_resp.status_code == 200, deleted_resp.get_data(as_text=True)
    deleted_op = deleted_resp.get_json()["data"]["operation"]

    after_delete = system_api.read("/backups", page_size=25)["data"]
    assert [row for row in after_delete["rows"] if row["record_kind"] == "backup_file"] == []
    by_kind = {row["record_kind"]: row for row in after_delete["rows"]}
    assert set(by_kind) == {"backup_create_event", "backup_delete_event"}
    delete_event = by_kind["backup_delete_event"]
    assert (delete_event["type"], delete_event["event_source"], delete_event["event_ref"], delete_event["status"]) == (
        "backup_delete", "external_maintenance_journal", deleted_op["job_ref"], "succeeded"
    )
    assert delete_event["summary"] == "删除备份 · " + filename

    filtered_create = system_api.read("/backups", type="backup_create")["data"]["rows"]
    filtered_delete = system_api.read("/backups", type="backup_delete")["data"]["rows"]
    assert [row["event_ref"] for row in filtered_create] == [created_op["job_ref"]]
    assert [row["event_ref"] for row in filtered_delete] == [deleted_op["job_ref"]]


def test_operation_log_labels_cover_scheduling_module_and_all_workbench_actions():
    """契约 2：操作日志模块与动作词表覆盖 scheduling 与全部 7 个工作台审计动作码。"""
    from core.models.operation_log_labels import ACTION_LABELS, MODULE_LABELS, operation_log_summary

    assert MODULE_LABELS["scheduling"] == "排产设置"
    expected_actions = {
        "adopt_run_candidate": "正式采用排产候选",
        "adopt_trial_scenario": "正式采用试调方案",
        "workbench_config_save": "保存维护设置",
        "workbench_create": "新增备份",
        "workbench_delete": "删除备份",
        "workbench_restore": "恢复备份",
        "workbench_scheduling_preferences_save": "保存排产偏好",
    }
    for code, label in expected_actions.items():
        assert ACTION_LABELS[code] == label
    assert operation_log_summary("scheduling", "workbench_scheduling_preferences_save") == "排产设置 · 保存排产偏好"
    assert operation_log_summary("scheduler", "adopt_run_candidate") == "排产管理 · 正式采用排产候选"
    assert operation_log_summary("system", "workbench_restore") == "系统管理 · 恢复备份"


def test_backup_create_accepts_client_job_ref_and_note_with_idempotency_and_signature_isolation(system_api):
    """提交前定号 job_ref 与备注写入外部 SystemMaintenanceJournal，幂等重放不重复生成，备注不混入备份令牌签名。"""
    from web.routes.workbench.system_context import admit_system_token

    def post_file(path, payload, token):
        return system_api.client.post("/api/workbench/v1/system" + path, json={"write_token": token, "input": payload})

    client_job_ref = "a1b2c3d4" * 4
    page = system_api.read("/backups")["data"]
    create_token = page["create_context"]["write_token"]

    # 1) 参数校验：非法 job_ref 返 400；超长/含 NUL/非字符串 note 返 422。
    bad_ref = post_file("/backups/create", {"job_ref": "not-hex"}, create_token)
    assert bad_ref.status_code == 400 and bad_ref.get_json()["error"]["code"] == "invalid_input"
    for bad_note in ("x" * 201, "abc\x00def", 123, None):
        bad = post_file("/backups/create", {"note": bad_note}, create_token)
        assert bad.status_code == 422 and bad.get_json()["error"]["code"] == "invalid_input"

    # 2) 携带前置 job_ref 与带首尾空白的 note 成功创建备份并落盘 journal。
    created = post_file(
        "/backups/create",
        {"job_ref": client_job_ref, "note": "  排产v2采用前留档  "},
        create_token,
    )
    assert created.status_code == 200, created.get_data(as_text=True)
    op = created.get_json()["data"]["operation"]
    assert op["job_ref"] == client_job_ref
    assert op["note"] == "排产v2采用前留档"
    assert op["state"] == "succeeded"

    # 3) 按精确 job_ref 可直接查询结果且带 note。
    looked = system_api.read("/jobs/" + client_job_ref)["data"]
    assert looked["kind"] == "file_operation"
    assert looked["operation"]["job_ref"] == client_job_ref
    assert looked["operation"]["note"] == "排产v2采用前留档"

    # 4) 幂等重放：相同 (job_ref, note) 返回同一结果，不新建第二个备份文件。
    replayed = post_file(
        "/backups/create",
        {"job_ref": client_job_ref, "note": "排产v2采用前留档"},
        create_token,
    )
    assert replayed.status_code == 200, replayed.get_data(as_text=True)
    assert replayed.get_json()["data"]["operation"] == op
    assert len(list(system_api.backups.glob("aps_backup_*.db"))) == 1

    # 5) 同 job_ref 改 note 触发 409 request_key_conflict。
    conflict = post_file(
        "/backups/create",
        {"job_ref": client_job_ref, "note": "换了一条备注"},
        create_token,
    )
    assert conflict.status_code == 409 and conflict.get_json()["error"]["code"] == "request_key_conflict"

    # 6) maintenance_records 关联投影 note 到 backup_file 行并纳入关键词搜索，且 backup_ref 签名不含 note。
    listed = system_api.read("/backups", page_size=25)["data"]
    (file_row,) = [row for row in listed["rows"] if row["record_kind"] == "backup_file"]
    (event_row,) = [row for row in listed["rows"] if row["record_kind"] == "backup_create_event"]
    assert file_row["note"] == "排产v2采用前留档"
    assert event_row["note"] == "排产v2采用前留档"
    with system_api.app.app_context():
        backup_ticket = admit_system_token("backup", file_row["backup_ref"])
    assert set(backup_ticket.payload["value"].keys()) == {"filename", "signature"}
    assert "note" not in backup_ticket.payload["value"]["signature"]

    searched = system_api.read("/backups", query="采用前留档")["data"]["rows"]
    assert {row["record_kind"] for row in searched} == {"backup_file", "backup_create_event"}

    # 7) 历史无 note 键的 v2 journal 文件在读边界自动归一为 ""。
    legacy_ref = "b2c3d4e5" * 4
    legacy_path = Path(system_api.journal().directory) / (legacy_ref + ".json")
    raw_current = json.loads((Path(system_api.journal().directory) / (client_job_ref + ".json")).read_text("utf-8"))
    raw_legacy = {key: value for key, value in raw_current.items() if key != "note"}
    raw_legacy["job_ref"] = legacy_ref
    raw_legacy["target"] = {"filename": "aps_backup_20261010_080000_manual_legacy.db"}
    legacy_path.write_text(json.dumps(raw_legacy, ensure_ascii=False), encoding="utf-8")
    legacy_looked = system_api.read("/jobs/" + legacy_ref)["data"]["operation"]
    assert legacy_looked["note"] == ""

    # 8) 删除备份支持前置 job_ref 且重放幂等；使用已存在的 create job_ref 删除报 409 冲突。
    del_conflict = post_file(
        "/backups/delete",
        {"backup_ref": file_row["backup_ref"], "job_ref": client_job_ref},
        file_row["write_context"]["write_token"],
    )
    assert del_conflict.status_code == 409 and del_conflict.get_json()["error"]["code"] == "request_key_conflict"

    del_ref = "c3d4e5f6" * 4
    deleted = post_file(
        "/backups/delete",
        {"backup_ref": file_row["backup_ref"], "job_ref": del_ref},
        file_row["write_context"]["write_token"],
    )
    assert deleted.status_code == 200 and deleted.get_json()["data"]["operation"]["job_ref"] == del_ref
    deleted_replay = post_file(
        "/backups/delete",
        {"backup_ref": file_row["backup_ref"], "job_ref": del_ref},
        file_row["write_context"]["write_token"],
    )
    assert deleted_replay.status_code == 200 and deleted_replay.get_json()["data"]["operation"]["job_ref"] == del_ref


def test_backup_note_survives_database_restore(system_api):
    """跨数据库恢复后重新列出备份，原带备注的备份文件仍从外部 SystemMaintenanceJournal 关联展示 note。"""
    from core.services.workbench.system.maintenance_records import maintenance_records

    enable_restore(system_api)
    page = system_api.read("/backups")["data"]
    first = system_api.client.post(
        "/api/workbench/v1/system/backups/create",
        json={"write_token": page["create_context"]["write_token"], "input": {"job_ref": "d4e5f6a1" * 4, "note": "跨恢复留存备注"}},
    )
    assert first.status_code == 200
    first_filename = first.get_json()["data"]["operation"]["filename"]

    (file_row,) = system_api.read("/backups", record_kind="backup_file", page_size=25)["data"]["rows"]
    restored = system_api.file_action("restore", file_row)
    assert restored.status_code == 200 and restored.get_json()["data"]["operation"]["state"] == "succeeded"

    # 模拟重启后从恢复后的数据库 + 外部维护目录重新列出备份，原带备注的备份文件仍完整保留 note。
    restarted_journal = system_api.journal()
    records = restarted_journal.collection()
    with closing(system_api.connect()) as conn:
        rows, _sources = maintenance_records(conn, str(system_api.backups), restarted_journal, journal_records=records)
    matched = [row for row in rows if row["record_kind"] == "backup_file" and row["filename"] == first_filename]
    assert len(matched) == 1 and matched[0]["note"] == "跨恢复留存备注"


def test_backups_server_side_record_kind_pagination_exit_type_and_log_labels(system_api):
    """服务端先按 record_kind 过滤再计算总数与分页，识别 exit 自动备份，并验证 navigation_boot 兼容与操作日志标签。"""
    from core.infrastructure.backup import BackupManager
    from core.infrastructure.operation_logging import OperationLogger
    from web.routes.workbench.navigation_boot import _system_restore_context

    # 生成 11 个备份文件（含 manual、auto、exit）以及至少 2 条维护事件，确保混排跨页。
    for idx in range(2):
        resp = system_api.file_action("create")
        assert resp.status_code == 200
    mgr = BackupManager(str(system_api.database), str(system_api.backups), logger=system_api.app.logger)
    for idx in range(7):
        mgr.backup_named(f"aps_backup_2026101{idx}_090000_auto.db")
    mgr.backup_named("aps_backup_20261018_180000_exit.db")
    mgr.backup_named("aps_backup_20261019_180000_exit.db")

    # 1) record_kind=backup_file 在服务端先滤后分页：第 1 页满 10 条且全为 backup_file，第 2 页 1 条。
    p1 = system_api.read("/backups", record_kind="backup_file", page=1, page_size=10)
    assert p1["data"]["page"] == {"number": 1, "size": 10, "total": 11, "pages": 2}
    assert len(p1["data"]["rows"]) == 10
    assert all(row["record_kind"] == "backup_file" for row in p1["data"]["rows"])
    p2 = system_api.read(
        "/backups",
        record_kind="backup_file",
        page=2,
        page_size=10,
        snapshot_ref=p1["meta"]["snapshot_ref"],
    )
    assert p2["data"]["page"] == {"number": 2, "size": 10, "total": 11, "pages": 2}
    assert len(p2["data"]["rows"]) == 1 and p2["data"]["rows"][0]["record_kind"] == "backup_file"

    # 2) record_kind=maintenance_event 仅返回事件，total 与分页完全匹配。
    ev = system_api.read("/backups", record_kind="maintenance_event", page=1, page_size=10)["data"]
    assert ev["page"]["total"] == 2 and len(ev["rows"]) == 2
    assert all(row["record_kind"] != "backup_file" for row in ev["rows"])

    # 3) 退出自动备份被识别为 type="exit"（不再是 unknown），且支持 type=exit 筛选。
    exit_rows = system_api.read("/backups", type="exit", page_size=10)["data"]["rows"]
    assert len(exit_rows) == 2
    assert all(row["type"] == "exit" and row["record_kind"] == "backup_file" for row in exit_rows)

    # 4) /logs 拒绝非空 record_kind；navigation_boot 兼容新旧 system 上下文。
    bad_logs = system_api.client.get("/api/workbench/v1/system/logs?record_kind=backup_file")
    assert bad_logs.status_code == 400 and bad_logs.get_json()["error"]["code"] == "invalid_input"
    _system_restore_context({
        "tab": "backups",
        "page_size": 10,
        "records": {
            "backups": {"filters": {"record_kind": "backup_file", "type": "exit"}, "page": 1, "selection": None},
            "logs": {"filters": {"query": ""}, "page": 1, "selection": None},
        },
    })
    _system_restore_context({
        "tab": "backups",
        "page_size": 10,
        "records": {
            "backups": {"filters": {"query": ""}, "page": 1, "selection": None},
            "logs": {"filters": {"query": ""}, "page": 1, "selection": None},
        },
    })

    # 5) 操作日志页消费 operation_log_labels 展示 scheduling 与工作台动作中文摘要。
    with closing(system_api.connect()) as conn:
        op_logger = OperationLogger(conn, system_api.app.logger)
        op_logger.info(module="scheduling", action="workbench_scheduling_preferences_save", target_type="config", detail={})
        op_logger.info(module="scheduler", action="adopt_run_candidate", target_type="plan", detail={})
    log_rows = system_api.read("/logs", file="OperationLogs", page_size=25)["data"]["rows"]
    summaries = {row["summary"] for row in log_rows}
    assert "排产设置 · 保存排产偏好" in summaries
    assert "排产管理 · 正式采用排产候选" in summaries


def test_restore_view_and_frontend_system_contracts_align_verification_copy_job_ref_and_log_jumps(tmp_path, monkeypatch):
    """冷热恢复共用 system_journal 单源投影；写准入单次扫盘不重读；窄视角按需装配；前端 not_recorded 非终态正交机与状态清滤。"""
    from werkzeug.test import Client
    from werkzeug.wrappers import Response

    from core.services.workbench.facts.system_journal import operation_origin_label, operation_source_facts
    from core.services.workbench.system import maintenance_records as mr_mod
    from tests._support.node_runtime_support import run_node
    from web.bootstrap.workbench_system_restore import make_workbench_system_restore_recovery_app

    # 1) 单源投影：create / delete / restore 的 action_origin、source_facts、note 在冷页 HTML 与冷诊断 JSON 同步呈现。
    db_file = tmp_path / "cold.db"
    jdir = tmp_path / "cold.db.system-journal"
    jdir.mkdir()
    j = SystemMaintenanceJournal(str(jdir), str(db_file))
    scope = j.admission()
    created_row = j.begin("create", database_scope=scope, now=datetime(2026, 10, 10, 8, 0, 0), note="冷页核对备注")
    j.record(
        created_row,
        "succeeded",
        now=datetime(2026, 10, 10, 8, 1, 0),
        code="backup_verified",
        message="备份已新增并通过完整性检查；还没有做过恢复演练。",
        target={"filename": "aps_backup_20261010_080000_manual_1234567890ab.db"},
        source_verification={"basis": "file_signature_and_sqlite", "target": "verified", "protection": "not_checked", "sqlite_integrity": "passed"},
    )
    pub_create = j.public(created_row)
    assert pub_create["note"] == "冷页核对备注"
    assert pub_create["state_label"] == "已完成"
    assert "不适用" in pub_create["action_origin"]
    assert all("保护副本" not in item["label"] for item in pub_create["source_facts"])
    assert operation_origin_label("delete", "unconfirmed") == "不适用（删除备份不改动当前数据库）"
    assert [item["label"] for item in operation_source_facts("restore", "a.db", {"target": "verified", "protection": "captured", "sqlite_integrity": "passed"})] == [
        "所选备份文件", "保护副本文件", "数据库完整性检查"
    ]

    cold_client = Client(
        make_workbench_system_restore_recovery_app(str(db_file), str(jdir), logging.getLogger(__name__), job_ref=None),
        Response,
    )
    cold_html = cold_client.get("/", query_string={"reference": created_row["job_ref"]}).get_data(as_text=True)
    assert "冷页核对备注" in cold_html
    assert "不适用（新增备份不改动当前数据库）" in cold_html
    assert "新增备份文件" in cold_html and "已生成并核对文件信息" in cold_html
    assert "不适用（仅恢复操作生成保护副本）" in cold_html
    cold_diag = cold_client.get("/", query_string={"reference": created_row["job_ref"], "download": "diagnostic"}).json
    assert cold_diag["action_origin"] == pub_create["action_origin"]
    assert cold_diag["source_facts"] == pub_create["source_facts"]

    # 2) 写准入单次扫盘带出同 job_ref，绝不触发第二次 lookup_job；窄视角 maintenance_records 跳过无关投影。
    narrow_root = tmp_path / "narrow"
    narrow_root.mkdir()
    api = SystemTestAPI(narrow_root)
    lookup_calls = []
    orig_lookup = SystemMaintenanceJournal.lookup_job
    def track_lookup(self, ref):
        lookup_calls.append(ref)
        return orig_lookup(self, ref)
    monkeypatch.setattr(SystemMaintenanceJournal, "lookup_job", track_lookup)
    page = api.read("/backups")["data"]
    create_ref = "e1f2a3b4" * 4
    first_create = api.post_file("/backups/create", {"job_ref": create_ref, "note": "单次扫盘"}, page["create_context"]["write_token"])
    assert first_create.status_code == 200
    replay_create = api.post_file("/backups/create", {"job_ref": create_ref, "note": "单次扫盘"}, page["create_context"]["write_token"])
    assert replay_create.status_code == 200
    assert lookup_calls == [], "Write admission & replay must reuse single readiness pass without lookup_job"

    dir_calls, audit_calls = [], []
    orig_backup_records, orig_cleanup_audits = mr_mod.backup_records, mr_mod._cleanup_audits
    monkeypatch.setattr(mr_mod, "backup_records", lambda d: (dir_calls.append(d), orig_backup_records(d))[1])
    monkeypatch.setattr(mr_mod, "_cleanup_audits", lambda c: (audit_calls.append(True), orig_cleanup_audits(c))[1])
    only_files = api.read("/backups", record_kind="backup_file")["data"]["rows"]
    assert len(only_files) == 1 and len(dir_calls) == 1 and audit_calls == []
    dir_calls.clear()
    audit_calls.clear()
    only_events = api.read("/backups", record_kind="maintenance_event")["data"]["rows"]
    assert len(only_events) == 1 and dir_calls == [] and len(audit_calls) == 1

    script = r"""
const { pubCreate } = sourceData;
const w = h.runtime;
const SystemRestoreStatus = h.module('SystemRestoreStatus.js').default;
const SystemMaintenanceAPI = h.module('SystemMaintenanceAPI.js');
const SystemMaintenanceWorkspace = h.module('SystemMaintenanceWorkspace.jsx').SystemMaintenanceWorkspace;
const SystemLive = h.module('SystemLive.jsx').SystemLive;
const { Confirm } = h.module('SystemMaintenanceControls.jsx');

const clone = value => JSON.parse(JSON.stringify(value));
const btn = (tree, label) => h.walk(tree).find(n => n.type === 'button' && h.text(n) === label);
const click = node => { assert(node && node.props && typeof node.props.onClick === 'function'); return node.props.onClick({ preventDefault() {}, stopPropagation() {} }); };

// 1) SystemRestoreStatus 不再平行拼装 actionOrigin / sourceFacts，直接消费后端单源投影
assert.strictEqual('actionOrigin' in SystemRestoreStatus, false);
assert.strictEqual('sourceFacts' in SystemRestoreStatus, false);
assert.strictEqual('actionLabels' in SystemRestoreStatus, false);
const desc = SystemRestoreStatus.describe({ state: 'ready', job_ref: null }, pubCreate, pubCreate, null);
assert.strictEqual(desc.origin, pubCreate.action_origin);
assert.strictEqual(desc.state, pubCreate.state_label);

// 2) SystemMaintenanceAPI.pageContext 支持 record_kind 且拒绝 logs 非空 record_kind
const restoredCtx = SystemMaintenanceAPI.pageContext({ tab: 'backups', records: { backups: { filters: { record_kind: 'backup_file' }, page: 1 } } });
assert.strictEqual(restoredCtx.records.backups.filters.record_kind, 'backup_file');
assert.throws(() => SystemMaintenanceAPI.pageContext({ tab: 'logs', records: { logs: { filters: { record_kind: 'backup_file' }, page: 1 } } }));

// 3) Confirm 弹窗包含备份备注输入
const confirmTree = h.render(Confirm, { action: 'create', onClose() {}, onConfirm() {} });
assert(h.text(confirmTree).includes('备份备注（选填）'));

// 4) 真实挂载 SystemMaintenanceWorkspace：
//    - 切换 record_kind 自动清除不兼容的 status 筛选项；
//    - 超时后查号返回 not_recorded 或 terminal=false 保持 pending（按钮禁用、展示进行中/未查到提示）；
//    - 再次核对查回 terminal=true 且宿主 ready 时触发维护列表重读（保留当前筛选、清除先前错误）并解锁确认。
const origCrypto = w.crypto;
let fillByte = 0xab;
w.crypto = { getRandomValues: bytes => { bytes.fill(fillByte); return bytes; } };
const journal = payload => ({ ok: true, schema_version: 1, data: payload, meta: { source: 'production', result_source: 'external_maintenance_journal' } });
const readyHost = { state: 'ready', restart_required: false, operations_available: true, job_ref: null };
const asOf = { as_of: '2026-10-10T08:00:00', snapshot_ref: 's'.repeat(32) };
const backupRow = {
  key: 'k-exit', record_kind: 'backup_file', backup_ref: h.reference(1),
  filename: 'aps_backup_20261010_080000_exit.db', type: 'exit', status: 'unverified',
  time: '2026-10-10T08:00:00', size_bytes: 2048, summary: 'aps_backup_20261010_080000_exit.db',
  body: '', note: '自动留档备注', write_context: { write_token: 'f'.repeat(32) },
};
let lookupMode = 'not_recorded', failBackupsOnce = false;
const sentCreateBodies = [], queriedBackupParams = [], queriedJobs = [];
const served = h.serve({
  'GET /api/workbench/v1/system/restore-host': () => journal({ kind: 'restore_host', host: readyHost }),
  'GET /api/workbench/v1/system/overview': () => h.route.envelope({
    database: { state: 'available' },
    backups: { state: 'available', count: 1, message: '' },
    logs: { state: 'available', operation_record_count: 1, message: '' },
    config: { state: 'available', values: null, message: '' },
    maintenance: { jobs: [] },
  }, asOf),
  'GET /api/workbench/v1/system/backups': call => {
    queriedBackupParams.push({ ...call.query });
    if (failBackupsOnce) {
      failBackupsOnce = false;
      return h.route.json(h.route.failure('busy', '数据库正在维护中，请稍后重试。'), 503);
    }
    return h.route.envelope({
      capabilities: { create: true, delete: true, restore: true, blocked_reason: '', restore_reason: '' },
      create_context: { write_token: 'c'.repeat(32) },
      rows: [backupRow],
      sources: [],
      page: { number: 1, size: 10, total: 1, pages: 1 },
    }, asOf);
  },
  'GET /api/workbench/v1/system/logs': () => h.route.envelope({
    rows: [], sources: [], page: { number: 1, size: 10, total: 0, pages: 1 },
  }, asOf),
  'POST /api/workbench/v1/system/backups/create': call => {
    sentCreateBodies.push(call.body);
    return h.route.json(h.route.failure('timeout', '响应超时', { retryable: true }), 504);
  },
  'GET /api/workbench/v1/system/jobs/*': call => {
    const jobRef = call.path.split('/').at(-1);
    queriedJobs.push(jobRef);
    if (lookupMode === 'not_recorded') {
      return journal({
        kind: 'not_recorded',
        host: readyHost,
        message: '外部维护记录里暂未查到这次操作，操作可能仍在排队或尚未写入记录，不能就此认定没有执行。请稍后再次核对结果。',
      });
    }
    if (lookupMode === 'checking') {
      return journal({
        kind: 'file_operation',
        host: readyHost,
        operation: {
          ...pubCreate,
          job_ref: jobRef, state: 'checking', state_label: '检查中', terminal: false, code: 'checking',
          message: '正在检查备份。', filename: 'aps_backup_exact.db', note: '提交前定号备注',
        },
      });
    }
    return journal({
      kind: 'file_operation',
      host: readyHost,
      operation: {
        ...pubCreate,
        job_ref: jobRef, state: 'succeeded', state_label: '已完成', terminal: true, code: 'backup_verified',
        message: '备份已新增并通过完整性检查', updated_at: '2026-10-10T08:01:00', audit_persisted: true,
        filename: 'aps_backup_exact.db', note: '提交前定号备注',
      },
    });
  },
});
void served;

function StatefulWorkspace(props) {
  const [rev, bump] = w.React.useReducer(value => value + 1, 0);
  return w.React.createElement(SystemMaintenanceWorkspace, { ...props, revision: rev, onChanged: bump });
}
const ws = h.mount(StatefulWorkspace, {
  tab: 'backups', theme: 'light', onSetTheme() {}, pageSize: 10, onPageSize() {}, compact: false, onCompact() {},
  onReadSuspendedChange() {},
  recordContexts: SystemMaintenanceAPI.pageContext({}).records, onRecordContext() {}, onNavigate() {}, children: null,
});
let tree = await ws.settle();
assert(h.text(tree).includes('退出自动备份') && h.text(tree).includes('备注：自动留档备注'));

// 选中状态 succeeded 后切换至「备份文件」视角 -> 自动清除不兼容的 status 筛选项
const statusSelect = h.walk(tree).find(n => n.type === 'select' && n.props['aria-label'] === '记录状态');
assert(statusSelect);
statusSelect.props.onChange({ target: { value: 'succeeded' } });
tree = ws.update();
click(btn(tree, '备份文件'));
tree = await ws.settle();
assert.strictEqual(queriedBackupParams.at(-1).record_kind, 'backup_file');
assert.strictEqual(queriedBackupParams.at(-1).status, undefined, 'Incompatible status must be cleared when switching to backup_file');

// 切换「维护事件」并选中 status=unverified 不兼容项清除
const statusSelect2 = h.walk(tree).find(n => n.type === 'select' && n.props['aria-label'] === '记录状态');
statusSelect2.props.onChange({ target: { value: 'unverified' } });
tree = ws.update();
click(btn(tree, '维护事件'));
tree = await ws.settle();
assert.strictEqual(queriedBackupParams.at(-1).record_kind, 'maintenance_event');
assert.strictEqual(queriedBackupParams.at(-1).status, undefined, 'Incompatible status must be cleared when switching to maintenance_event');
click(btn(tree, '全部'));
tree = await ws.settle();
assert.strictEqual(queriedBackupParams.at(-1).record_kind, undefined);

// 打开新增备份确认弹窗、填入备注并提交 -> 超时后查号依次经历 not_recorded -> checking(non-terminal) -> succeeded(terminal)
click(btn(tree, '新增备份'));
tree = ws.update();
const noteInput = h.walk(tree).find(n => n.type === 'input' && n.props['aria-label'] === '备份备注');
assert(noteInput);
noteInput.props.onChange({ target: { value: '  提交前定号备注  ' } });
tree = ws.update();
failBackupsOnce = true;
click(btn(tree, '确认新增'));
tree = await ws.settle();
const expectedJobRef = 'ab'.repeat(16);
assert.strictEqual(sentCreateBodies.length, 1);
assert.strictEqual(sentCreateBodies[0].input.job_ref, expectedJobRef);
assert.strictEqual(sentCreateBodies[0].input.note, '提交前定号备注');
assert.deepStrictEqual(queriedJobs, [expectedJobRef], 'Timeout must verify via exact GET /jobs/<job_ref>');
assert(h.text(tree).includes('外部维护记录里暂未查到这次操作'), 'not_recorded message shown');
assert(h.text(tree).includes('数据库正在维护中'), 'prior lock failure shown before terminal reload');
assert.strictEqual(btn(tree, '已核对维护记录').props.disabled, true, 'not_recorded is NEVER terminal');

// 查回非终态 checking -> 展示进行中提示，仍保持 pending 与按钮禁用
lookupMode = 'checking';
click(btn(tree, '再次核对结果'));
tree = await ws.settle();
assert(h.text(tree).includes('该维护编号尚未结束，请稍后再次核对结果。'), 'non-terminal in-progress hint must be visible');
assert.strictEqual(btn(tree, '已核对维护记录').props.disabled, true, 'non-terminal keeps acknowledge disabled');

// 查回真实终态 succeeded -> 宿主 ready 时自动重读列表清掉先前锁错误并解锁确认
const readsBeforeTerminal = queriedBackupParams.length;
lookupMode = 'succeeded';
click(btn(tree, '再次核对结果'));
tree = await ws.settle();
assert(queriedBackupParams.length > readsBeforeTerminal, 'terminal verified in ready state reloads backup list');
assert(!h.text(tree).includes('数据库正在维护中'), 'successful reload after terminal clears prior lock failure');
assert(h.text(tree).includes('aps_backup_exact.db'), 'Rendered exact verified filename');
assert(h.text(tree).includes('提交前定号备注'), 'Rendered backup note');
const ackBtn = btn(tree, '已核对维护记录');
assert(ackBtn && !ackBtn.props.disabled);
click(ackBtn);
tree = await ws.settle();
ws.unmount();

// 5) SystemLive 透传 onNavigate 给日志页一键跳转按钮（field / outsourcing）
const navTargets = [];
const liveWithNav = h.mount(SystemLive, {
  boot: { overview_url: '/api/workbench/v1/system/overview', instance_label: '本机' },
  theme: 'light',
  initialContext: { tab: 'logs' },
  onNavigate: (view, ctx) => navTargets.push([view, ctx]),
});
const navTree = await liveWithNav.settle();
assert(h.text(navTree).includes('现场报工与外协收发各自保存独立的业务记录与更正历史'));
click(btn(navTree, '查看现场报工记录'));
click(btn(navTree, '查看外协收发记录'));
assert.deepStrictEqual(clone(navTargets), [['field', {}], ['outsourcing', {}]]);
liveWithNav.unmount();

w.crypto = origCrypto;
"""
    root = Path(__file__).resolve().parents[2]
    run_node(
        [root / "tests/_support/gantt_current_runtime.cjs"],
        input=json.dumps({"root": str(root), "program": script, "data": {"pubCreate": pub_create}}),
        cwd=root,
    )


def test_pre_publish_503_emits_admission_rejected_header_while_post_publish_omits_it(system_api, monkeypatch):
    """D7.1：受理前 503（维护窗门禁、停机宿主、JournalPrePublishError、MaintenanceWindowError、admit_readiness）均签发
    X-Workbench-Maintenance-Admission: rejected；受理后落盘失败 maintenance_unconfirmed 与 500 绝不签发该头；
    前端 SystemMaintenanceWorkspace 收到确证头后立即清 inFlight、0 次查号并可发起新维护。"""
    from core.infrastructure import maintenance_lock
    from core.services.workbench.facts.system_journal import JournalPrePublishError
    from tests._support.node_runtime_support import run_node
    from web.runtime_host import MAINTENANCE_ADMISSION_HEADER, MAINTENANCE_ADMISSION_REJECTED

    enable_restore(system_api)
    page = system_api.read("/backups")["data"]
    token = page["create_context"]["write_token"]

    # 1) factory 维护窗口门禁 503 -> 签发确证头
    with maintenance_lock.maintenance_window(str(system_api.database), logger=system_api.app.logger, action="test_gate"):
        gate_resp = system_api.post_file("/backups/create", {}, token)
    assert gate_resp.status_code == 503
    assert gate_resp.get_json()["error"]["code"] == "service_unavailable"
    assert gate_resp.headers.get(MAINTENANCE_ADMISSION_HEADER) == MAINTENANCE_ADMISSION_REJECTED

    # 2) JournalPrePublishError（journal.begin 发布前失败）-> 签发确证头，宿主保持 ready
    orig_begin = SystemMaintenanceJournal.begin
    monkeypatch.setattr(
        SystemMaintenanceJournal,
        "begin",
        lambda *_a, **_kw: (_ for _ in ()).throw(JournalPrePublishError(errno.ENOSPC, "no space")),
    )
    pre_pub_resp = system_api.post_file("/backups/create", {}, token)
    assert pre_pub_resp.status_code == 503
    assert pre_pub_resp.get_json()["error"]["code"] == "maintenance_unavailable"
    assert pre_pub_resp.headers.get(MAINTENANCE_ADMISSION_HEADER) == MAINTENANCE_ADMISSION_REJECTED
    assert system_api.get("/restore-host").get_json()["data"]["host"]["state"] == "ready"
    monkeypatch.setattr(SystemMaintenanceJournal, "begin", orig_begin)

    # 3) system_context 抢维护窗锁失败（MaintenanceWindowError("busy")）-> 签发确证头
    def busy_mw(*_a, **_kw):
        raise maintenance_lock.MaintenanceWindowError("busy", "数据库正在维护中，请稍后重试。")

    from core.services.workbench.system import files as files_mod
    monkeypatch.setattr(files_mod, "maintenance_window", busy_mw)
    busy_resp = system_api.post_file("/backups/create", {}, token)
    assert busy_resp.status_code == 503
    assert busy_resp.get_json()["error"]["code"] == "busy"
    assert busy_resp.headers.get(MAINTENANCE_ADMISSION_HEADER) == MAINTENANCE_ADMISSION_REJECTED
    monkeypatch.setattr(files_mod, "maintenance_window", maintenance_lock.maintenance_window)

    # 4) 受理后（journal.begin 已发布 accepted）后续 record 失败 -> 503 maintenance_unconfirmed，绝不签发确证头！
    orig_record = SystemMaintenanceJournal.record

    def fail_after_accepted(self, row, state, *args, **kwargs):
        if state != "accepted":
            raise OSError(errno.EIO, "disk write failed after accept")
        return orig_record(self, row, state, *args, **kwargs)

    monkeypatch.setattr(SystemMaintenanceJournal, "record", fail_after_accepted)
    post_pub_resp = system_api.post_file("/backups/create", {}, token)
    assert post_pub_resp.status_code == 503
    assert post_pub_resp.get_json()["error"]["code"] == "maintenance_unconfirmed"
    assert MAINTENANCE_ADMISSION_HEADER not in post_pub_resp.headers
    monkeypatch.setattr(SystemMaintenanceJournal, "record", orig_record)

    # 5) 宿主已停机 -> 外层 WSGI 短路 503 system_restore_stopped，签发确证头
    stopped_resp = system_api.post_file("/backups/create", {}, token)
    assert stopped_resp.status_code == 503
    assert stopped_resp.get_json()["error"]["code"] == "system_restore_stopped"
    assert stopped_resp.headers.get(MAINTENANCE_ADMISSION_HEADER) == MAINTENANCE_ADMISSION_REJECTED

    # 6) 前端 SystemMaintenanceWorkspace：确证头 503 清 inFlight、0 次查号、直接展示原因并允许新请求；无头 503 仍进未决锁护
    script = r"""
const w = h.runtime;
const SystemMaintenanceWorkspace = h.module('SystemMaintenanceWorkspace.jsx').SystemMaintenanceWorkspace;
const SystemMaintenanceAPI = h.module('SystemMaintenanceAPI.js');
const btn = (tree, label) => h.walk(tree).find(n => n.type === 'button' && h.text(n) === label);
const click = node => { assert(node && node.props && typeof node.props.onClick === 'function'); return node.props.onClick({ preventDefault() {}, stopPropagation() {} }); };
const origCrypto = w.crypto;
let fillByte = 0x11;
w.crypto = { getRandomValues: bytes => { bytes.fill(fillByte++); return bytes; } };
const readyHost = { state: 'ready', restart_required: false, operations_available: true, job_ref: null };
const journal = payload => ({ ok: true, schema_version: 1, data: payload, meta: { source: 'production', result_source: 'external_maintenance_journal' } });
const asOf = { as_of: '2026-10-10T08:00:00', snapshot_ref: 's'.repeat(32) };
let createMode = 'pre_publish_503';
const jobQueries = [];
h.serve({
  'GET /api/workbench/v1/system/restore-host': () => journal({ kind: 'restore_host', host: readyHost }),
  'GET /api/workbench/v1/system/backups': () => h.route.envelope({
    rows: [], sources: [], page: { number: 1, size: 10, total: 0, pages: 1 },
    capabilities: { create: true, delete: true, restore: true, blocked_reason: '', restore_reason: '' },
    create_context: { write_token: 'c'.repeat(32) },
  }, asOf),
  'POST /api/workbench/v1/system/backups/create': () => {
    if (createMode === 'pre_publish_503') {
      return new Response(JSON.stringify(h.route.failure('service_unavailable', '自动维护进行中，这次新增备份未受理。')), {
        status: 503,
        headers: { 'Content-Type': 'application/json', 'X-Workbench-Maintenance-Admission': 'rejected' },
      });
    }
    return h.route.json(h.route.failure('service_unavailable', '未知 503'), 503);
  },
  'GET /api/workbench/v1/system/jobs/*': call => {
    jobQueries.push(call.path);
    return journal({ kind: 'not_recorded', host: readyHost, message: '未查到记录。' });
  },
});
function Host(props) {
  const [rev, bump] = w.React.useReducer(v => v + 1, 0);
  return w.React.createElement(SystemMaintenanceWorkspace, { ...props, revision: rev, onChanged: bump });
}
const ws = h.mount(Host, {
  tab: 'backups', theme: 'light', onSetTheme() {}, pageSize: 10, onPageSize() {}, compact: false, onCompact() {},
  onReadSuspendedChange() {}, recordContexts: SystemMaintenanceAPI.pageContext({}).records, onRecordContext() {}, onNavigate() {},
});
let tree = await ws.settle();
click(btn(tree, '新增备份'));
tree = await ws.settle();
click(btn(tree, '确认新增'));
tree = await ws.settle();
assert.strictEqual(jobQueries.length, 0, 'Pre-publish 503 with admission header must issue 0 /jobs/<job_ref> polls');
assert(h.text(tree).includes('自动维护进行中，这次新增备份未受理。'), 'Displays exact server rejection reason');
assert(!h.text(tree).includes('待核对维护编号'), 'Must not enter unconfirmed lock on pre-publish rejection');
// 可直接再次发起新维护（无头 503 则进入未决锁护并查号）
createMode = 'unconfirmed_503';
click(btn(tree, '新增备份'));
tree = await ws.settle();
click(btn(tree, '确认新增'));
tree = await ws.settle();
assert.strictEqual(jobQueries.length, 1, '503 without admission header must enter unconfirmed and poll /jobs/<job_ref>');
assert(h.text(tree).includes('待核对维护编号'));
ws.unmount();
w.crypto = origCrypto;
"""
    root = Path(__file__).resolve().parents[2]
    run_node([root / "tests/_support/gantt_current_runtime.cjs"], input=json.dumps({"root": str(root), "program": script, "data": {}}), cwd=root)


def test_system_reads_and_downloads_admit_args_and_tokens_before_scanning_journal(tmp_path, system_api, monkeypatch):
    """D7.3 & A14：/backups、/backups/<ref>/download、/logs/export 与冷恢复页轻量参数和票据准入前移，
    拒绝时零扫描 .system-journal；日志续页只解析一次暂存票，热恢复面板在途状态、活动单与导出错误严格同源隔离。"""
    from werkzeug.test import Client
    from werkzeug.wrappers import Response

    from web.bootstrap.workbench_system_restore import make_workbench_system_restore_recovery_app

    api = SystemTestAPI(tmp_path)
    created = api.file_action("create")
    assert created.status_code == 200
    page = api.read("/backups")
    backup_row = next(row for row in page["data"]["rows"] if row["record_kind"] == "backup_file")
    backup_ref = backup_row["backup_ref"]
    snap_ref = page["meta"]["snapshot_ref"]

    scans = []
    orig_json_paths = SystemMaintenanceJournal._json_paths

    def tracked_json_paths(self):
        scans.append(self.directory)
        return orig_json_paths(self)

    monkeypatch.setattr(SystemMaintenanceJournal, "_json_paths", tracked_json_paths)

    # 非法筛选参数 -> 400，零 journal 扫描
    bad_list = api.get("/backups", page="bad")
    assert bad_list.status_code == 400 and scans == []
    # 过期/非法 snapshot_ref -> 409，零 journal 扫描
    stale_list = api.get("/backups", snapshot_ref="x" * 32)
    assert stale_list.status_code == 409 and scans == []
    # 下载缺 snapshot_ref / 错 backup_ref -> 409，零 journal 扫描
    assert api.get(f"/backups/{backup_ref}/download").status_code == 409 and scans == []
    assert api.get("/backups/invalid-backup-ref/download", snapshot_ref=snap_ref).status_code == 409 and scans == []
    assert api.get("/logs/export/csv", snapshot_ref="x" * 32).status_code == 409 and scans == []

    # A14 & R5-A9 冷恢复页：非法十六进制编号与非 reference 类 400 查询参数（如 ?view=dashboard&download=csv）
    # 均在扫盘前返回 400、零扫描 .system-journal，顶栏显示各自具体 query_error，历史区统一显示中性未读文案。
    recovery = Client(
        make_workbench_system_restore_recovery_app(str(api.database), str(api.journal_dir), logging.getLogger(__name__), job_ref=None),
        Response,
    )
    bad_recovery = recovery.get("/", query_string={"reference": "not-hex"})
    assert bad_recovery.status_code == 400 and scans == []
    bad_html = bad_recovery.get_data(as_text=True)
    assert "这个维护记录编号无效，请重新打开维护页。" in bad_html
    assert "尚未读取最近维护记录。" in bad_html
    assert "本次查询编号格式不正确，尚未读取最近维护记录。" not in bad_html
    assert "暂无维护记录，当前维护结果待确认。" not in bad_html
    bad_download = recovery.get("/", query_string={"view": "dashboard", "download": "csv"})
    assert bad_download.status_code == 400 and scans == []
    bad_download_html = bad_download.get_data(as_text=True)
    assert "这一页只能查看，查询条件不对，没有执行任何操作。" in bad_download_html
    assert "尚未读取最近维护记录。" in bad_download_html
    assert "本次查询编号格式不正确" not in bad_download_html
    assert "暂无维护记录，当前维护结果待确认。" not in bad_download_html
    assert recovery.get("/", query_string={"reference": ""}).status_code == 503 and len(scans) == 1
    assert recovery.get("/").status_code == 503 and len(scans) == 2
    valid_ref = created.get_json()["data"]["operation"]["job_ref"]
    assert recovery.get("/", query_string={"reference": valid_ref}).status_code == 503 and len(scans) == 3
    empty_journal_dir = tmp_path / "empty-recovery-journal"
    empty_journal_dir.mkdir()
    empty_recovery = Client(
        make_workbench_system_restore_recovery_app(str(api.database), str(empty_journal_dir), logging.getLogger(__name__), job_ref=None),
        Response,
    )
    empty_resp = empty_recovery.get("/")
    assert empty_resp.status_code == 503 and len(scans) == 4
    empty_html = empty_resp.get_data(as_text=True)
    assert "暂无维护记录，当前维护结果待确认。" in empty_html
    assert "尚未读取最近维护记录" not in empty_html

    # R5-A9 真实恢复后停止的热宿主：同样覆盖非法 reference 与 ?view=dashboard&download=csv，400 + 具体顶栏错 + 中性历史区 + 零扫盘
    hot_created = system_api.file_action("create")
    assert hot_created.status_code == 200
    hot_backup_row = next(
        row for row in system_api.read("/backups")["data"]["rows"] if row["record_kind"] == "backup_file"
    )
    enable_restore(system_api)
    restored = system_api.file_action("restore", hot_backup_row)
    assert restored.status_code == 200, restored.get_json()
    hot_scans_before = len(scans)
    hot_client = system_api.app.test_client()
    hot_bad_ref = hot_client.get("/workbench", query_string={"reference": "not-hex"})
    assert hot_bad_ref.status_code == 400 and len(scans) == hot_scans_before
    hot_bad_ref_html = hot_bad_ref.get_data(as_text=True)
    assert "这个维护记录编号无效，请重新打开维护页。" in hot_bad_ref_html
    assert "尚未读取最近维护记录。" in hot_bad_ref_html
    assert "本次查询编号格式不正确，尚未读取最近维护记录。" not in hot_bad_ref_html
    hot_bad_query = hot_client.get("/workbench", query_string={"view": "dashboard", "download": "csv"})
    assert hot_bad_query.status_code == 400 and len(scans) == hot_scans_before
    hot_bad_query_html = hot_bad_query.get_data(as_text=True)
    assert "这一页只能查看，查询条件不对，没有执行任何操作。" in hot_bad_query_html
    assert "尚未读取最近维护记录。" in hot_bad_query_html
    assert "本次查询编号格式不正确" not in hot_bad_query_html

    # A14 前端热恢复面板：1) 恢复 POST 在途锁定并导出在途 jobRef；2) 停止态查历史保留活动单；3) 导出异常不覆盖查询错误
    script = r"""
const w = h.runtime;
const reactMod = h.module('shared/runtime/react.js');
h.setStub('shared/runtime/react.js', { ...reactMod, createPortal: x => x });
const SystemRestorePanel = h.module('SystemRestorePanel.jsx').SystemRestorePanel;
const T = h.module('shared/network/transport.js').default;
const btn = (tree, label) => h.walk(tree).find(n => n.type === 'button' && h.text(n) === label);
const click = node => node.props.onClick({ currentTarget: {}, preventDefault() {}, stopPropagation() {} });
const input = tree => h.walk(tree).find(n => n.type === 'input' && n.props['aria-label'] === '查询编号');
const form = tree => h.walk(tree).find(n => n.type === 'form');
const downloads = [];
let downloadThrows = false;
const origDownloadJSON = T.downloadJSON;
T.downloadJSON = (name, payload) => {
  if (downloadThrows) throw new Error('浏览器拦截了诊断文件下载');
  downloads.push({ name, payload: JSON.parse(JSON.stringify(payload)) });
};
try {
  // 1) 恢复 POST 在途：host 仍是提交前 ready，但面板锁定展示在途 jobRef，绝不显示“系统运行中”，诊断导出带在途编号与 in_flight
  const inFlightRef = 'a'.repeat(32);
  const inFlightCmd = {
    host: { state: 'ready', restart_required: false, operations_available: true, job_ref: null },
    inFlightRestore: { action: 'restore', summary: '恢复所选备份', filename: 'bk-1.db', jobRef: inFlightRef, note: '' },
    selection: { filename: 'bk-1.db' },
    busy: true, hostBusy: false, result: null, error: null, hostError: null,
    inspectHost() {}, syncLookup() {},
  };
  const m1 = h.mount(SystemRestorePanel, { command: inFlightCmd, theme: 'light', onSetTheme() {} });
  let tree = await m1.settle();
  const txt1 = h.text(tree);
  assert(txt1.includes('正在提交恢复请求'), txt1);
  assert(!txt1.includes('可返回工作台继续使用'), txt1);
  assert.strictEqual(input(tree).props.value, inFlightRef, '在途编号立即预填到查询框并绑定观测');
  assert(!txt1.includes('没有读到维护记录编号'), '在途提交已有编号，不显示缺失编号文案');
  click(btn(tree, '导出维护诊断'));
  tree = await m1.settle();
  assert.strictEqual(downloads.length, 1);
  assert.strictEqual(downloads[0].payload.query.reference, inFlightRef);
  assert.strictEqual(downloads[0].payload.in_flight.job_ref, inFlightRef);
  assert.strictEqual(downloads[0].payload.host.state, 'ready');
  m1.unmount();

  // 2) 停止态按号查历史：保留已读当前宿主活动单，诊断 JSON 同时含 active_result 与 result；导出抛错不覆盖查询错误
  const activeRef = 'b'.repeat(32), historyRef = 'c'.repeat(32), missingRef = 'd'.repeat(32);
  const makeOp = (jobRef, msg) => ({
    job_ref: jobRef, action: 'restore', state: 'succeeded', state_label: '已完成', terminal: true,
    code: 'verified', message: msg, filename: 'bk.db', protection_filename: 'prot.db',
    database_origin: 'selected_backup', action_origin: '来自所选备份', audit_persisted: true,
    updated_at: '2026-10-10T08:05:00',
    history: [{ time: '2026-10-10T08:05:00', state: 'succeeded', label: '已完成' }],
    source_verification: { target: 'verified', protection: 'captured', sqlite_integrity: 'passed' },
    source_facts: [{ label: '所选备份文件', value: '文件信息未变' }],
  });
  const stoppedHost = { state: 'restart_required', restart_required: true, operations_available: false, job_ref: activeRef };
  const journal = data => ({ ok: true, schema_version: 1, data, meta: { source: 'production', result_source: 'external_maintenance_journal' } });
  h.serve({
    ['GET /api/workbench/v1/system/jobs/' + historyRef]: () => journal({ kind: 'file_operation', host: stoppedHost, operation: makeOp(historyRef, '历史完成') }),
    ['GET /api/workbench/v1/system/jobs/' + missingRef]: () => h.route.json(h.route.failure('maintenance_unconfirmed', '历史记录查询失败'), 503),
  });
  const stoppedCmd = {
    host: stoppedHost,
    inFlightRestore: null,
    busy: false, hostBusy: false,
    result: { kind: 'file_operation', host: stoppedHost, operation: makeOp(activeRef, '本次活动单完成') },
    error: null, hostError: null,
    inspectHost() {}, syncLookup() {},
  };
  const m2 = h.mount(SystemRestorePanel, { command: stoppedCmd, theme: 'light', onSetTheme() {} });
  tree = await m2.settle();
  input(tree).props.onChange({ target: { value: historyRef } });
  tree = await m2.settle();
  await form(tree).props.onSubmit({ preventDefault() {} });
  tree = await m2.settle();
  click(btn(tree, '导出维护诊断'));
  tree = await m2.settle();
  assert.strictEqual(downloads.length, 2);
  assert.strictEqual(downloads[1].payload.query.reference, historyRef);
  assert.strictEqual(downloads[1].payload.result.operation.job_ref, historyRef);
  assert.strictEqual(downloads[1].payload.active_result.operation.job_ref, activeRef);

  // 3) 手动查询失败后，再点「导出维护诊断」抛错：只写下载反馈，绝不覆盖手动查询错误！
  input(tree).props.onChange({ target: { value: missingRef } });
  tree = await m2.settle();
  await form(tree).props.onSubmit({ preventDefault() {} });
  tree = await m2.settle();
  assert(h.text(tree).includes('历史记录查询失败'));
  downloadThrows = true;
  click(btn(tree, '导出维护诊断'));
  tree = await m2.settle();
  const txt3 = h.text(tree);
  assert(txt3.includes('历史记录查询失败'), '导出异常绝不能覆盖手动查询错误');
  const dlErr = h.walk(tree).find(n => n.props && n.props['data-restore-download-error']);
  assert(dlErr && h.text(dlErr).includes('维护诊断导出失败，请重试。'), '导出异常独立展示下载反馈');
  m2.unmount();
} finally {
  T.downloadJSON = origDownloadJSON;
}
"""
    from tests._support.node_runtime_support import run_node

    root = Path(__file__).resolve().parents[2]
    run_node([root / "tests/_support/gantt_current_runtime.cjs"], input=json.dumps({"root": str(root), "program": script, "data": {}}), cwd=root)
