"""系统维护备份、损坏备份准入拦截、损坏恢复日志 503 拦截与真实恢复闭环。"""

from __future__ import annotations

import os
import sqlite3
import subprocess
from contextlib import closing, contextmanager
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
    assert set(page["meta"]) == {"as_of"}
    backup_rows = [row for row in page["data"]["rows"] if row["record_kind"] == "backup_file"]
    assert len(backup_rows) == 1
    row = backup_rows[0]

    download = system_api.get("/backups/" + row["backup_ref"] + "/download")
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
    """超过 2000 条合法维护记录下：受管宿主无状态分页、免读票跨页选第二页备份下载与恢复页最近 20 条均正常工作。"""
    import os

    from core.shared.strict_json import canonical_json

    for idx in range(11):
        created = system_api.client.post(
            "/api/workbench/v1/system/backups/create",
            json={"input": {"note": f"backup-note-{idx:02d}"}},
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

    # 1) 备份文件免读票跨页分页，下载第 2 页备份免读票也能直接命中
    p1 = system_api.get("/backups", record_kind="backup_file", page="1", page_size="10")
    assert p1.status_code == 200, p1.get_json()
    p1_json = p1.get_json()
    assert set(p1_json["meta"]) == {"as_of"}
    assert p1_json["data"]["page"]["total"] == 11
    p2 = system_api.get("/backups", record_kind="backup_file", page="2", page_size="10")
    assert p2.status_code == 200, p2.get_json()
    p2_row = p2.get_json()["data"]["rows"][0]
    assert p2_row["note"].startswith("backup-note-")
    dl = system_api.get(
        f"/backups/{p2_row['backup_ref']}/download",
        record_kind="backup_file",
        page="1",
        page_size="10",
    )
    assert dl.status_code == 200
    assert dl.get_data().startswith(b"SQLite format 3\x00")
    dl.close()

    # 删掉第 2 页最后 1 份备份后总页数由 2 缩为 1：旧页号 2 与深页 99 均自动夹取到实页 1 并正常物化 10 条记录
    deleted = system_api.file_action("delete", p2_row)
    assert deleted.status_code == 200, deleted.get_json()
    for stale_page in ("2", "99"):
        clamped = system_api.get("/backups", record_kind="backup_file", page=stale_page, page_size="10")
        assert clamped.status_code == 200, clamped.get_json()
        clamped_data = clamped.get_json()["data"]
        assert clamped_data["page"] == {"number": 1, "size": 10, "total": 10, "pages": 1}
        assert len(clamped_data["rows"]) == 10

    # 2) 维护事件 >2000 条免读票翻到第 200 页；后台新增记录后列表直接反映最新总数
    ev1 = system_api.get("/backups", record_kind="maintenance_event", page="1", page_size="10")
    assert ev1.status_code == 200, ev1.get_json()
    ev_total_before = ev1.get_json()["data"]["page"]["total"]
    assert ev_total_before >= 2012
    ev200 = system_api.get("/backups", record_kind="maintenance_event", page="200", page_size="10")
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
    ev_after = system_api.get("/backups", record_kind="maintenance_event", page="1", page_size="10")
    assert ev_after.status_code == 200
    assert ev_after.get_json()["data"]["page"]["total"] == ev_total_before + 1

    # 3) 恢复页在 >2000 条记录下不报容量溢出，完整列出最近 20 条记录。
    host = system_api.app.extensions["workbench_system_restore_host"]
    host.stop_unconfirmed()
    diag = system_api.app.test_client().get("/workbench?download=diagnostic")
    assert diag.status_code == 200
    diag_data = diag.get_json()
    assert diag_data["history_error"] is None
    assert len(diag_data["recent_records"]) == 20


@contextmanager
def _deny_directory_listing(directory: Path):
    if os.name == "nt":
        # Windows chmod 只控制只读属性。仅禁止列举本例的临时目录，不向文件继承。
        subprocess.run(["icacls", str(directory), "/deny", "*S-1-1-0:(RD)"], check=True)
    else:
        previous_mode = directory.stat().st_mode
        directory.chmod(0o300)
    try:
        with pytest.raises(PermissionError):
            os.listdir(directory)
        yield
    finally:
        if os.name == "nt":
            subprocess.run(["icacls", str(directory), "/remove:d", "*S-1-1-0"], check=True)
        else:
            directory.chmod(previous_mode)


def test_unreadable_backup_dir_stays_ready_and_self_heals_while_journal_damage_still_stops(system_api):
    created = system_api.file_action("create")
    assert created.status_code == 200, created.get_json()
    op = created.get_json()["data"]["operation"]
    created_filename = op["filename"]
    assert created_filename

    backups_dir = system_api.backups
    with _deny_directory_listing(backups_dir):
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

    recovered = system_api.get("/backups", record_kind="backup_file")
    assert recovered.status_code == 200, recovered.get_json()
    recovered_data = recovered.get_json()["data"]
    assert not any(src.get("code") == "directory_unreadable" for src in recovered_data["sources"])
    assert any(r["filename"] == created_filename for r in recovered_data["rows"])

    with _deny_directory_listing(backups_dir):
        journal_file = system_api.journal_dir / (op["job_ref"] + ".json")
        journal_file.write_text("{corrupt-json", encoding="utf-8")
        blocked = system_api.get("/backups")
        assert blocked.status_code == 503
        assert blocked.get_json()["error"]["code"] == "maintenance_unconfirmed"
        host_obj = system_api.app.extensions["workbench_system_restore_host"]
        assert host_obj.static_status()["state"] == "recovery_required"


def test_config_save_validates_digest_and_stops_host_on_unfinished_journal(system_api):
    """设置保存：按 expected_config_digest 乐观校验；新提交遇真实未决记录在维护窗准入边界 503 拒收并停宿主。"""
    from datetime import datetime

    from web.runtime_host import MAINTENANCE_ADMISSION_HEADER, MAINTENANCE_ADMISSION_REJECTED

    cfg = system_api.read("/config")["data"]
    updated = {**cfg["values"], "auto_backup_keep_days": 14, "expected_config_digest": cfg["config_digest"]}
    saved = system_api.post("/config/save", updated, key="cfg-save-valid-0001")
    assert saved.status_code == 200, saved.get_json()

    stale = system_api.post("/config/save", updated, key="cfg-save-stale-0001")
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "stale_write"

    journal = system_api.journal()
    scope = journal.readiness().database_scope
    journal.begin("create", database_scope=scope, now=datetime.now())

    fresh_cfg = system_api.read("/config")["data"]
    blocked = system_api.post(
        "/config/save",
        {**fresh_cfg["values"], "auto_backup_keep_days": 21, "expected_config_digest": fresh_cfg["config_digest"]},
        key="cfg-save-new-0002",
    )
    assert blocked.status_code == 503, blocked.get_json()
    assert blocked.get_json()["error"]["code"] == "maintenance_active"
    assert blocked.headers.get(MAINTENANCE_ADMISSION_HEADER) == MAINTENANCE_ADMISSION_REJECTED
    host_obj = system_api.app.extensions["workbench_system_restore_host"]
    assert host_obj.static_status()["state"] == "recovery_required"


def test_system_logs_window_ref_r2_oob_precheck_r7_zero_db_and_stale_eviction(system_api, monkeypatch):
    """系统日志独立窗契约（R2 + R7 + 真实 32 窗 LRU 淘汰）：
    - 满 32 窗时插入无窗越界 page=99 / 999 均返回 400 invalid_input 且 0 占窗（不挤出 W1）；
    - 持有效 W1 翻第 2 页、热越界 400、条件变更 409 与导出 CSV 全程 0 次开 TransactionManager / 0 次重扫日志；
    - 热读 W1 刷新其 LRU 位置后新开 W33：W2 翻页与 CSV 均 409 snapshot_stale，W1 仍 200 可用。"""
    from web.routes.workbench import system_reads

    with closing(system_api.connect()) as conn, conn:
        conn.executemany(
            "INSERT INTO OperationLogs(log_level, module, action, detail) VALUES ('INFO', 'system_test', ?, ?)",
            [(f"act-{i:02d}", f"detail-{i:02d}") for i in range(25)],
        )

    # 依次真实首读建立满容 32 个日志窗 W1..W32
    windows = []
    for _ in range(32):
        resp = system_api.get("/logs", page="1", page_size="10")
        assert resp.status_code == 200, resp.get_json()
        doc = resp.get_json()
        assert set(doc["meta"]) == {"as_of"}
        ref = doc["data"]["log_window_ref"]
        assert isinstance(ref, str) and ref
        assert doc["data"]["page"]["pages"] >= 3
        assert len(doc["data"]["rows"]) == 10
        windows.append((ref, doc["meta"]["as_of"]))
    assert len({ref for ref, _ in windows}) == 32
    w1_ref, w1_as_of = windows[0]
    w2_ref, _w2_as_of = windows[1]
    w3_ref, w3_as_of = windows[2]

    # R2：32 窗已满时冷读越界 page=99 与 999 均先验返 400 invalid_input，绝不占用槽位（否则 W1 将被挤出）
    for oob_page in ("99", "999"):
        cold_oob = system_api.get("/logs", page=oob_page, page_size="10")
        assert cold_oob.status_code == 400
        assert cold_oob.get_json()["error"]["code"] == "invalid_input"

    # R7 + R2：持有效 W1 热越界 400、条件变更 409、翻第 2 页与导出 CSV 全程 0 次开 TransactionManager / 0 次重扫日志
    tx_opens = [0]
    disk_scans = [0]
    orig_tx_cls = system_reads.TransactionManager
    orig_log_records = system_reads.log_records

    def spy_tx_cls(conn):
        tx_opens[0] += 1
        return orig_tx_cls(conn)

    def spy_log_records(*args, **kwargs):
        disk_scans[0] += 1
        return orig_log_records(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(system_reads, "TransactionManager", spy_tx_cls)
        mp.setattr(system_reads, "log_records", spy_log_records)

        warm_oob = system_api.get("/logs", page="999", page_size="10", log_window_ref=w1_ref)
        assert warm_oob.status_code == 400
        assert warm_oob.get_json()["error"]["code"] == "invalid_input"

        scope_mismatch = system_api.get("/logs", page="1", page_size="10", level="ERROR", log_window_ref=w1_ref)
        assert scope_mismatch.status_code == 409
        assert scope_mismatch.get_json()["error"]["code"] == "snapshot_stale"

        p2 = system_api.get("/logs", page="2", page_size="10", log_window_ref=w1_ref)
        assert p2.status_code == 200, p2.get_json()
        p2_json = p2.get_json()
        assert p2_json["data"]["log_window_ref"] == w1_ref
        assert len(p2_json["data"]["rows"]) == 10
        assert p2_json["meta"]["as_of"] == w1_as_of

        csv_resp = system_api.get("/logs/export/csv", log_window_ref=w1_ref)
        assert csv_resp.status_code == 200
        csv_bytes = csv_resp.get_data()
        assert csv_bytes.startswith(b"\xef\xbb\xbf") and len(csv_bytes) > 10
        csv_resp.close()

    assert tx_opens[0] == 0
    assert disk_scans[0] == 0

    # 新开第 33 个窗口 W33：因 W1 已被热读刷新至最近使用，真实 LRU 必须淘汰 W2 而保留 W1
    w33 = system_api.get("/logs", page="1", page_size="10")
    assert w33.status_code == 200, w33.get_json()

    w2_page = system_api.get("/logs", page="2", page_size="10", log_window_ref=w2_ref)
    assert w2_page.status_code == 409
    assert w2_page.get_json()["error"]["code"] == "snapshot_stale"
    w2_csv = system_api.get("/logs/export/csv", log_window_ref=w2_ref)
    assert w2_csv.status_code == 409
    assert w2_csv.get_json()["error"]["code"] == "snapshot_stale"

    w1_alive_page = system_api.get("/logs", page="2", page_size="10", log_window_ref=w1_ref)
    assert w1_alive_page.status_code == 200, w1_alive_page.get_json()
    assert w1_alive_page.get_json()["meta"]["as_of"] == w1_as_of
    w1_alive_csv = system_api.get("/logs/export/csv", log_window_ref=w1_ref)
    assert w1_alive_csv.status_code == 200
    assert w1_alive_csv.get_data().startswith(b"\xef\xbb\xbf")
    w1_alive_csv.close()

    # 热越界零占窗守恒：W33 仅能淘汰 1 个最久未用窗口（W2），W3 必须仍在窗内
    w3_alive_page = system_api.get("/logs", page="2", page_size="10", log_window_ref=w3_ref)
    assert w3_alive_page.status_code == 200, w3_alive_page.get_json()
    assert w3_alive_page.get_json()["meta"]["as_of"] == w3_as_of

    # 伪造 log_window_ref 返 409 snapshot_stale
    for path in ("/logs", "/logs/export/csv"):
        forged = system_api.get(path, log_window_ref="forged-window-ref-invalid")
        assert forged.status_code == 409
        assert forged.get_json()["error"]["code"] == "snapshot_stale"
