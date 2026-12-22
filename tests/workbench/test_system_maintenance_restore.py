"""系统维护备份、损坏备份准入拦截、损坏恢复日志 503 拦截与真实恢复闭环。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from core.infrastructure.migration_state import CURRENT_SCHEMA_VERSION
from core.services.workbench.facts.system_journal import assert_system_maintenance_ready
from tests.workbench.wb_web_api_support import system_api as _system_api_fixture  # noqa: F401
from web.bootstrap.workbench_system_restore import WorkbenchSystemRestoreHost
from web.runtime_host import restore_host


def _enable_restore(api) -> None:
    host = api.app.extensions["workbench_system_restore_host"]
    assert isinstance(host, WorkbenchSystemRestoreHost) and restore_host(api.app) is host
    assert host.runtime.ready and host.status["operations_available"]
    host.verify()


def _database_dump(api):
    with closing(sqlite3.connect(str(api.database))) as conn:
        return tuple(conn.iterdump())


def test_backup_create_download_and_delete_roundtrip(system_api):
    created = system_api.file_action("create")
    assert created.status_code == 200, created.get_json()
    op = created.get_json()["data"]["operation"]
    assert op["state"] == "succeeded"

    page = system_api.read("/backups")
    backup_rows = [row for row in page["data"]["rows"] if row["record_kind"] == "backup_file"]
    assert len(backup_rows) == 1
    row = backup_rows[0]

    download = system_api.get(
        "/backups/" + row["backup_ref"] + "/download",
        snapshot_ref=page["meta"]["snapshot_ref"],
    )
    assert download.status_code == 200
    assert download.get_data().startswith(b"SQLite format 3\x00")
    download.close()

    deleted = system_api.file_action("delete", row)
    assert deleted.status_code == 200, deleted.get_json()
    assert deleted.get_json()["data"]["operation"]["state"] == "succeeded"
    remaining = [r for r in system_api.read("/backups")["data"]["rows"] if r["record_kind"] == "backup_file"]
    assert remaining == []


@pytest.mark.parametrize(
    "backup_kind,expected_code",
    [
        ("zero-bytes", "backup_integrity_failed"),
        ("empty-sqlite", "backup_integrity_failed"),
        ("previous-version", "backup_version_incompatible"),
        ("newer-version", "backup_version_incompatible"),
    ],
)
def test_corrupt_or_incompatible_backup_rejected_before_any_record(system_api, backup_kind, expected_code):
    with closing(system_api.connect()) as conn, conn:
        conn.execute("INSERT INTO SystemConfig(config_key,config_value) VALUES('admission_marker','original')")
    original = _database_dump(system_api)

    if backup_kind == "previous-version":
        with closing(sqlite3.connect(system_api.backup())) as conn, conn:
            conn.execute("UPDATE SchemaVersion SET version = ? WHERE id = 1", (CURRENT_SCHEMA_VERSION - 1,))
    elif backup_kind == "newer-version":
        with closing(sqlite3.connect(system_api.backup())) as conn, conn:
            conn.execute("UPDATE SchemaVersion SET version = ? WHERE id = 1", (CURRENT_SCHEMA_VERSION + 1,))
    elif backup_kind == "zero-bytes":
        (system_api.backups / "aps_backup_empty.db").write_bytes(b"")
    else:
        with closing(sqlite3.connect(str(system_api.backups / "aps_backup_empty.db"))) as conn:
            conn.execute("PRAGMA user_version = 1")

    selected = system_api.selected()
    _enable_restore(system_api)
    backups_before = sorted(p.name for p in system_api.backups.iterdir())

    response = system_api.file_action("restore", selected)
    assert response.status_code == 409, response.get_json()
    assert response.get_json()["error"]["code"] == expected_code
    assert system_api.journal().collection() == []
    host = system_api.read("/restore-host")["data"]["host"]
    assert (host["state"], host["operations_available"], host["restart_required"]) == ("ready", True, False)
    assert sorted(p.name for p in system_api.backups.iterdir()) == backups_before
    assert _database_dump(system_api) == original
    assert_system_maintenance_ready(str(system_api.database), str(system_api.journal_dir))


def test_corrupt_recovery_journal_blocks_maintenance_with_503(system_api):
    created = system_api.file_action("create").get_json()["data"]["operation"]
    journal_file = system_api.journal_dir / (created["job_ref"] + ".json")
    assert journal_file.is_file()
    journal_file.write_text("{corrupt-json", encoding="utf-8")

    blocked = system_api.get("/backups")
    payload = blocked.get_json()
    assert blocked.status_code == 503
    assert payload["committed"] is False
    assert payload["error"]["code"] == "maintenance_unconfirmed"

    host = system_api.app.extensions["workbench_system_restore_host"]
    assert host.static_status()["state"] == "recovery_required"

    job_resp = system_api.get("/jobs/" + created["job_ref"])
    assert job_resp.status_code == 503
    assert job_resp.get_json()["error"]["code"] == "maintenance_unconfirmed"


def test_verified_restore_recovers_wal_database_and_requires_restart(system_api):
    with closing(system_api.connect()) as conn, conn:
        conn.execute("INSERT INTO SystemConfig(config_key,config_value) VALUES('marker','before')")
    with closing(system_api.connect()) as wal_holder:
        wal_holder.execute("PRAGMA journal_mode=WAL")
        assert system_api.database.read_bytes()[18:20] == b"\x02\x02"
        backup_file = Path(system_api.backup())
    assert backup_file.read_bytes()[18:20] == b"\x01\x01"

    row = system_api.selected()
    with closing(system_api.connect()) as conn, conn:
        conn.execute("UPDATE SystemConfig SET config_value='after' WHERE config_key='marker'")

    _enable_restore(system_api)
    response = system_api.file_action("restore", row)
    assert response.status_code == 200, response.get_json()
    result = response.get_json()["data"]["operation"]
    assert (result["code"], result["state"]) == ("verified", "succeeded")
    assert result["protection_filename"].endswith("before_restore.db")
    assert [item["state"] for item in result["history"]] == [
        "accepted",
        "checking",
        "protecting",
        "protecting",
        "restoring",
        "succeeded",
    ]

    with closing(system_api.connect()) as conn:
        marker = conn.execute("SELECT config_value FROM SystemConfig WHERE config_key='marker'").fetchone()[0]
        audit_count = conn.execute("SELECT COUNT(*) FROM OperationLogs WHERE action='workbench_restore'").fetchone()[0]
    assert marker == "before"
    assert audit_count == 1

    # 恢复后宿主进入待重启态，拒绝继续恢复与工作台访问，但仍可查询作业结果
    assert system_api.file_action("restore", row).status_code == 503
    assert system_api.app.test_client().get("/workbench?view=dashboard").status_code == 503
    looked_up = system_api.read("/jobs/" + result["job_ref"])["data"]["operation"]
    assert (looked_up["job_ref"], looked_up["state"]) == (result["job_ref"], "succeeded")
    assert_system_maintenance_ready(str(system_api.database), str(system_api.journal_dir))
