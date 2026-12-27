"""系统维护备份、损坏备份准入拦截、损坏恢复日志 503 拦截与真实恢复闭环。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from core.infrastructure.backup import admit_backup
from core.infrastructure.migration_state import CURRENT_SCHEMA_VERSION
from core.services.workbench.facts.system_journal import assert_system_maintenance_ready
from tests.workbench.wb_web_api_support import system_api as _system_api_fixture  # noqa: F401
from web.bootstrap import factory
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


def test_backup_create_download_and_delete_roundtrip(system_api, tmp_path):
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
    dl_path = tmp_path / "download.db"
    dl_path.write_bytes(download.get_data())
    download.close()
    admitted = admit_backup(str(dl_path))
    with closing(admitted.connection) as conn:
        assert conn.execute("SELECT version FROM SchemaVersion WHERE id = 1").fetchone()[0] == CURRENT_SCHEMA_VERSION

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
    assert list(system_api.journal_dir.glob("*.json")) == []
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

    # 恢复页无编号打开不渲染空 hidden reference，显式传空/纯空格 reference 返回中文提示
    client = system_api.app.test_client()
    omitted = client.get("/workbench")
    assert omitted.status_code == 503
    omitted_html = omitted.get_data(as_text=True)
    assert (
        '<form action="/workbench" method="get">'
        '<button type="submit" name="download" value="diagnostic">'
        "导出维护诊断</button></form>"
    ) in omitted_html
    assert "请输入 32 位维护记录编号。" not in omitted_html
    assert '<input type="hidden" name="reference"' not in omitted_html

    blank = client.get("/workbench?reference=%20%20")
    assert blank.status_code == 503
    blank_html = blank.get_data(as_text=True)
    assert "请输入 32 位维护记录编号。" in blank_html
    assert '<input type="hidden" name="reference"' not in blank_html


def test_verified_restore_recovers_wal_database_and_requires_restart(system_api, caplog):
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
    client = system_api.app.test_client()
    omitted = client.get("/workbench?view=dashboard")
    assert omitted.status_code == 503
    omitted_html = omitted.get_data(as_text=True)
    assert "维护已结束，请重启本软件" in omitted_html
    assert f'<input type="hidden" name="reference" value="{result["job_ref"]}">' in omitted_html

    # 显式空/纯空格 reference 返回中文提示，但仍同步宿主活跃终态（绝不误报 uncertain）且不渲染空 hidden input
    for query in ("?reference=", "?reference=%20%20"):
        empty_resp = client.get("/workbench" + query)
        assert empty_resp.status_code == 503
        empty_html = empty_resp.get_data(as_text=True)
        assert "请输入 32 位维护记录编号。" in empty_html
        assert "维护已结束，请重启本软件" in empty_html
        assert "系统已暂停，维护结果待确认" not in empty_html
        assert '<input type="hidden" name="reference"' not in empty_html

    # 诊断导出：省略 reference 默认带宿主 job_ref，显式空 reference 导出不报 query_error
    diag_default = client.get("/workbench?download=diagnostic")
    assert diag_default.status_code == 200
    diag_default_data = diag_default.get_json()
    assert diag_default_data["query_error"] is None
    assert diag_default_data["query"]["reference"] == result["job_ref"]
    assert diag_default_data["result"]["operation"]["job_ref"] == result["job_ref"]

    diag_empty = client.get("/workbench?reference=&download=diagnostic")
    assert diag_empty.status_code == 200
    diag_empty_data = diag_empty.get_json()
    assert diag_empty_data["query_error"] is None
    assert diag_empty_data["query"]["reference"] == ""
    assert diag_empty_data["host"]["state"] == "restart_required"

    looked_up = system_api.read("/jobs/" + result["job_ref"])["data"]["operation"]
    assert (looked_up["job_ref"], looked_up["state"]) == (result["job_ref"], "succeeded")
    assert_system_maintenance_ready(str(system_api.database), str(system_api.journal_dir))

    caplog.clear()
    with caplog.at_level("INFO", logger=system_api.app.logger.name):
        assert factory._run_exit_backup() is False
    assert [r.levelname for r in caplog.records if "退出自动备份" in r.getMessage()] == ["INFO"]


def test_over_2000_journal_records_list_cross_page_download_and_recovery_view(system_api):
    """超过 2000 条合法维护记录下：受管宿主列表、跨页验票、跨页选第二页备份下载与恢复页最近 20 条均正常工作。"""
    import os

    from core.shared.strict_json import canonical_json

    for idx in range(11):
        listed = system_api.get("/backups", record_kind="backup_file", page="1", page_size="10")
        assert listed.status_code == 200, listed.get_json()
        token = listed.get_json()["data"]["create_context"]["write_token"]
        created = system_api.client.post(
            "/api/workbench/v1/system/backups/create",
            json={"write_token": token, "input": {"note": f"backup-note-{idx:02d}"}},
        )
        assert created.status_code == 200, created.get_json()
        created.close()

    scope = system_api.journal().readiness().database_scope
    db_abs = os.path.abspath(str(system_api.database))
    for idx in range(2001):
        job_ref = f"{0x300000 + idx:032x}"
        ts = f"2026-11-{(idx % 28) + 1:02d}T00:{(idx // 60) % 60:02d}:{idx % 60:02d}"
        payload = {
            "version": 2,
            "database_scope": scope,
            "state": "succeeded",
            "history": [{"state": "accepted", "time": ts}, {"state": "succeeded", "time": ts}],
            "action": "create",
            "job_ref": job_ref,
            "database_path": db_abs,
            "code": "created",
            "message": "ok",
            "updated_at": ts,
            "audit_persisted": True,
            "target": {"filename": f"aps_backup_20261101_000000_manual_{idx:05d}.db"},
            "protection": None,
            "source_verification": {"target": "verified", "protection": "not_checked", "sqlite_integrity": "passed"},
            "note": "",
        }
        (system_api.journal_dir / f"{job_ref}.json").write_bytes(canonical_json(payload).encode("utf-8"))

    # 1) 备份文件第 1/2 页共用同一 snapshot_ref，下载第 2 页备份时前端固定发 page=1 也能命中。
    p1 = system_api.get("/backups", record_kind="backup_file", page="1", page_size="10")
    assert p1.status_code == 200, p1.get_json()
    snap = p1.get_json()["meta"]["snapshot_ref"]
    assert p1.get_json()["data"]["page"]["total"] == 11
    p2 = system_api.get("/backups", record_kind="backup_file", page="2", page_size="10", snapshot_ref=snap)
    assert p2.status_code == 200, p2.get_json()
    p2_row = p2.get_json()["data"]["rows"][0]
    assert p2_row["note"].startswith("backup-note-")
    dl = system_api.get(
        f"/backups/{p2_row['backup_ref']}/download",
        record_kind="backup_file",
        page="1",
        page_size="10",
        snapshot_ref=snap,
    )
    assert dl.status_code == 200
    assert dl.get_data().startswith(b"SQLite format 3\x00")
    dl.close()

    # 2) 维护事件 >2000 条正常翻到第 200 页；后台新增记录后旧 snapshot_ref 全筛选集验票报 409。
    ev1 = system_api.get("/backups", record_kind="maintenance_event", page="1", page_size="10")
    assert ev1.status_code == 200, ev1.get_json()
    ev_snap = ev1.get_json()["meta"]["snapshot_ref"]
    assert ev1.get_json()["data"]["page"]["total"] >= 2012
    ev200 = system_api.get(
        "/backups", record_kind="maintenance_event", page="200", page_size="10", snapshot_ref=ev_snap
    )
    assert ev200.status_code == 200 and len(ev200.get_json()["data"]["rows"]) == 10

    extra_ref = f"{0x900001:032x}"
    extra_payload = {
        "version": 2,
        "database_scope": scope,
        "state": "succeeded",
        "history": [
            {"state": "accepted", "time": "2026-10-01T00:00:00"},
            {"state": "succeeded", "time": "2026-10-01T00:00:00"},
        ],
        "action": "create",
        "job_ref": extra_ref,
        "database_path": db_abs,
        "code": "created",
        "message": "ok",
        "updated_at": "2026-10-01T00:00:00",
        "audit_persisted": True,
        "target": {"filename": "aps_backup_20261001_000000_manual_extra.db"},
        "protection": None,
        "source_verification": {"target": "verified", "protection": "not_checked", "sqlite_integrity": "passed"},
        "note": "",
    }
    (system_api.journal_dir / f"{extra_ref}.json").write_bytes(canonical_json(extra_payload).encode("utf-8"))
    stale = system_api.get("/backups", record_kind="maintenance_event", page="1", page_size="10", snapshot_ref=ev_snap)
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"

    # 3) 恢复页在 >2000 条记录下不报容量溢出，完整列出最近 20 条记录。
    host = system_api.app.extensions["workbench_system_restore_host"]
    host.stop_unconfirmed()
    diag = system_api.app.test_client().get("/workbench?download=diagnostic")
    assert diag.status_code == 200
    diag_data = diag.get_json()
    assert diag_data["history_error"] is None
    assert len(diag_data["recent_records"]) == 20


def test_unreadable_backup_dir_stays_ready_and_self_heals_while_journal_damage_still_stops(system_api):
    """仓外备份目录 0o700 -> 0o300 -> 0o700：普通工作台持续 200 可用且恢复权限即自愈；真日志损坏仍 503 停服。"""
    import os

    created = system_api.file_action("create")
    assert created.status_code == 200, created.get_json()
    op = created.get_json()["data"]["operation"]
    created_filename = op["filename"]
    assert created_filename

    backups_dir = system_api.backups
    os.chmod(backups_dir, 0o700)
    try:
        os.chmod(backups_dir, 0o300)
        degraded = system_api.get("/backups")
        assert degraded.status_code == 200, degraded.get_json()
        degraded_data = degraded.get_json()["data"]
        assert [r for r in degraded_data["rows"] if r["record_kind"] == "backup_file"] == []
        assert any(src.get("code") == "directory_unreadable" for src in degraded_data["sources"])
        host = system_api.read("/restore-host")["data"]["host"]
        assert (host["state"], host["operations_available"], host["restart_required"]) == ("ready", True, False)
        events_resp = system_api.get("/backups", record_kind="maintenance_event")
        assert events_resp.status_code == 200
        assert any(r["event_ref"] == op["job_ref"] for r in events_resp.get_json()["data"]["rows"])
        assert system_api.get("/config").status_code == 200
        assert system_api.get("/logs").status_code == 200

        os.chmod(backups_dir, 0o700)
        recovered = system_api.get("/backups", record_kind="backup_file")
        assert recovered.status_code == 200, recovered.get_json()
        recovered_data = recovered.get_json()["data"]
        assert not any(src.get("code") == "directory_unreadable" for src in recovered_data["sources"])
        assert any(r["filename"] == created_filename for r in recovered_data["rows"])

        os.chmod(backups_dir, 0o300)
        journal_file = system_api.journal_dir / (op["job_ref"] + ".json")
        journal_file.write_text("{corrupt-json", encoding="utf-8")
        blocked = system_api.get("/backups")
        assert blocked.status_code == 503
        assert blocked.get_json()["error"]["code"] == "maintenance_unconfirmed"
        host_obj = system_api.app.extensions["workbench_system_restore_host"]
        assert host_obj.static_status()["state"] == "recovery_required"
    finally:
        os.chmod(backups_dir, 0o700)


def test_config_save_preserves_replay_and_stops_host_on_unfinished_journal(system_api):
    """设置保存：前置回执重放不受未决影响；新提交遇真实未决记录在维护窗准入边界 503 拒收并停宿主。"""
    from datetime import datetime

    from web.runtime_host import MAINTENANCE_ADMISSION_HEADER, MAINTENANCE_ADMISSION_REJECTED

    cfg = system_api.read("/config")["data"]
    updated = {**cfg["values"], "auto_backup_keep_days": 14}
    saved = system_api.post("/config/save", updated, cfg["write_context"]["write_token"], key="cfg-save-replay-0001")
    assert saved.status_code == 200, saved.get_json()

    journal = system_api.journal()
    scope = journal.readiness().database_scope
    journal.begin("create", database_scope=scope, now=datetime.now())

    replayed = system_api.post("/config/save", updated, cfg["write_context"]["write_token"], key="cfg-save-replay-0001")
    assert replayed.status_code == 200, replayed.get_json()
    assert system_api.read("/restore-host")["data"]["host"]["state"] == "ready"

    fresh_cfg = system_api.read("/config")["data"]
    blocked = system_api.post(
        "/config/save",
        {**fresh_cfg["values"], "auto_backup_keep_days": 21},
        fresh_cfg["write_context"]["write_token"],
        key="cfg-save-new-0002",
    )
    assert blocked.status_code == 503, blocked.get_json()
    assert blocked.get_json()["error"]["code"] == "maintenance_active"
    assert blocked.headers.get(MAINTENANCE_ADMISSION_HEADER) == MAINTENANCE_ADMISSION_REJECTED
    host_obj = system_api.app.extensions["workbench_system_restore_host"]
    assert host_obj.static_status()["state"] == "recovery_required"
