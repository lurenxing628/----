"""退出备份与维护保留策略核心不变量：备份落盘、维护窗跳过、损坏不覆写、保留策略与严格 JSON。"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta

import pytest
from flask import Flask

from core.infrastructure import maintenance_lock
from core.infrastructure.backup import MIN_KEEP_BACKUPS, admit_backup
from core.infrastructure.database import get_connection
from core.infrastructure.maintenance_lock import maintenance_window
from core.infrastructure.operation_logging import OperationLogger
from core.services.system.maintenance import backup_task, cleanup_task
from core.services.system.system_maintenance_service import SystemMaintenanceService
from core.services.workbench.facts.system_journal import system_journal_directory
from core.shared.strict_json import canonical_json
from data.repositories.system_config_repo import SystemConfigRepository
from data.repositories.system_job_state_repo import SystemJobStateRepository
from web.bootstrap import factory as factory_mod
from web.bootstrap.launcher_shutdown import RuntimeExitBackupManager, read_exit_backup_enabled, run_exit_backup


def _list_exit_backups(backup_dir: str) -> list:
    if not os.path.exists(backup_dir):
        return []
    return sorted(f for f in os.listdir(backup_dir) if f.startswith("aps_backup_") and f.endswith("_exit.db"))


def _make_manager(db_path: str, backup_dir: str) -> RuntimeExitBackupManager:
    app = Flask(__name__)
    app.config.update(
        DATABASE_PATH=db_path,
        BACKUP_DIR=backup_dir,
        BACKUP_KEEP_DAYS=7,
        WORKBENCH_SYSTEM_JOURNAL_DIR=system_journal_directory(db_path),
    )
    return RuntimeExitBackupManager(app)


def test_exit_backup_persists_valid_db_and_skips_when_disabled_or_in_maintenance(
    db_path, tmp_path, monkeypatch
) -> None:
    backup_dir = str(tmp_path / "backups")
    os.makedirs(backup_dir, exist_ok=True)
    with closing(get_connection(db_path)) as conn, conn:
        repo = SystemConfigRepository(conn)
        repo.set("auto_backup_enabled", "yes")
        repo.set("exit_backup_marker", "persisted-value")

    monkeypatch.setattr(factory_mod, "_EXIT_BACKUP_MANAGER", _make_manager(db_path, backup_dir))

    # 1) 正常退出：落盘有效备份文件，通过 admit_backup 核验且含最新数据。
    assert factory_mod._run_exit_backup() is True
    created = _list_exit_backups(backup_dir)
    assert len(created) == 1
    with closing(admit_backup(os.path.join(backup_dir, created[0])).connection) as backed:
        row = backed.execute("SELECT config_value FROM SystemConfig WHERE config_key = 'exit_backup_marker'").fetchone()
        assert row == ("persisted-value",)

    # 2) 维护窗口被其他线程持有：fail-fast < 1s 跳过，不新增备份。
    hold_started, hold_release = threading.Event(), threading.Event()

    def _hold() -> None:
        with maintenance_window(db_path):
            hold_started.set()
            assert hold_release.wait(5)

    holder = threading.Thread(target=_hold, daemon=True)
    holder.start()
    assert hold_started.wait(3)
    t0 = time.perf_counter()
    try:
        ran = factory_mod._run_exit_backup()
        elapsed = time.perf_counter() - t0
    finally:
        hold_release.set()
        holder.join(timeout=3)
    assert ran is False and elapsed < 1.0
    assert _list_exit_backups(backup_dir) == created

    # 3) 关闭自动备份开关：跳过且不新增备份。
    with closing(get_connection(db_path)) as conn, conn:
        SystemConfigRepository(conn).set("auto_backup_enabled", "no")
    assert factory_mod._run_exit_backup() is False
    assert _list_exit_backups(backup_dir) == created


def test_corrupt_backup_config_never_overwrites_or_prunes_existing_backups(db_path, tmp_path, caplog) -> None:
    bad_value = "yse"
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    existing_files = []
    old_ts = (datetime.now() - timedelta(days=30)).timestamp()
    for idx in range(MIN_KEEP_BACKUPS + 2):
        fp = backup_dir / f"aps_backup_2025010{idx}_000000_auto.db"
        fp.write_bytes(f"keep-{idx}".encode("ascii"))
        os.utime(fp, (old_ts, old_ts))
        existing_files.append(fp.name)

    with closing(get_connection(db_path)) as conn, conn:
        repo = SystemConfigRepository(conn)
        repo.set("auto_backup_cleanup_enabled", "yes")
        repo.set("auto_log_cleanup_enabled", "no")
        conn.execute(
            "INSERT OR REPLACE INTO SystemConfig(config_key, config_value) VALUES (?, ?)",
            ("auto_backup_enabled", bad_value),
        )

    manager = _make_manager(db_path, str(backup_dir))
    assert read_exit_backup_enabled(manager, get_connection) is None
    assert run_exit_backup(manager, lambda m: read_exit_backup_enabled(m, get_connection)) is False

    logger = logging.getLogger("tests.corrupt_backup_config")
    with closing(get_connection(db_path)) as conn:
        with caplog.at_level(logging.WARNING, logger=logger.name):
            SystemMaintenanceService.run_if_due(
                conn,
                db_path=db_path,
                backup_dir=str(backup_dir),
                backup_keep_days_default=7,
                logger=logger,
                op_logger=OperationLogger(conn, logger=logger),
                admission_window=nullcontext,
            )
    assert sorted(p.name for p in backup_dir.iterdir()) == sorted(existing_files)
    assert "reason=auto_backup_failed_this_round" in caplog.text


def test_in_process_maintenance_lock_reentrant_nonblocking_read_and_exit_notify(tmp_path) -> None:
    db_file = str(tmp_path / "aps.db")
    # 残留磁盘 .maintenance.lock 文件不再导致重启 503。
    leftover = tmp_path / "aps.db.maintenance.lock"
    leftover.write_text(f"pid={os.getpid()} action=backup ts=2026-10-01T00:00:00", encoding="utf-8")
    assert maintenance_lock.has_active_maintenance_lock(db_file) is False
    assert maintenance_lock.has_active_maintenance_mutex(db_file) is False

    notified = []
    unregister = maintenance_lock.register_maintenance_exit_listener(db_file, lambda: notified.append("exit"))
    entered, release = threading.Event(), threading.Event()
    other_results = {}

    def _holder() -> None:
        with maintenance_lock.maintenance_window(db_file):
            # 同线程同库合法重入（恢复保护副本调用 BackupManager.backup）
            with maintenance_lock.maintenance_window(db_file):
                assert maintenance_lock.has_active_maintenance_lock(db_file) is True
                assert maintenance_lock.has_active_maintenance_mutex(db_file) is True
                entered.set()
                assert release.wait(5)
            # 内层退出尚未释放外层维护窗，不提前发退出通知
            assert notified == []

    holder = threading.Thread(target=_holder, daemon=True)
    holder.start()
    try:
        assert entered.wait(3)
        # 维护执行期间，异线程状态读取绝不阻塞，且异线程尝试抢占/预留立拒。
        assert maintenance_lock.has_active_maintenance_lock(db_file) is True
        assert maintenance_lock.has_active_maintenance_mutex(db_file) is True
        with maintenance_lock.reserve_maintenance_mutex(db_file) as reserved:
            other_results["reserved"] = reserved
        with pytest.raises(maintenance_lock.MaintenanceWindowError) as exc:
            with maintenance_lock.maintenance_window(db_file):
                pass
        other_results["code"] = exc.value.code
    finally:
        release.set()
        holder.join(timeout=3)

    assert other_results == {"reserved": False, "code": "busy"}
    assert notified == ["exit"]
    assert maintenance_lock.has_active_maintenance_lock(db_file) is False
    assert maintenance_lock.has_active_maintenance_mutex(db_file) is False

    # 外层预留 + 内层维护窗（如设置保存）：内层维护窗退出绝不提前通知，仅最外层预留释放时通知一次。
    notified.clear()
    inner_exited, release_outer = threading.Event(), threading.Event()

    def _nested_reserve_holder() -> None:
        with maintenance_lock.reserve_maintenance_mutex(db_file) as reserved:
            assert reserved is True
            assert maintenance_lock.has_active_maintenance_lock(db_file) is False
            assert maintenance_lock.has_active_maintenance_mutex(db_file) is True
            with maintenance_lock.maintenance_window(db_file):
                assert maintenance_lock.has_active_maintenance_lock(db_file) is True
                assert maintenance_lock.has_active_maintenance_mutex(db_file) is True
            # 内层维护窗已退但外层预留仍持有：HTTP 门禁放行、互斥仍占、零提前通知。
            assert maintenance_lock.has_active_maintenance_lock(db_file) is False
            assert maintenance_lock.has_active_maintenance_mutex(db_file) is True
            assert notified == []
            inner_exited.set()
            assert release_outer.wait(5)

    nested_holder = threading.Thread(target=_nested_reserve_holder, daemon=True)
    nested_holder.start()
    try:
        assert inner_exited.wait(3)
        assert maintenance_lock.has_active_maintenance_lock(db_file) is False
        assert maintenance_lock.has_active_maintenance_mutex(db_file) is True
        assert notified == []
        with maintenance_lock.reserve_maintenance_mutex(db_file) as other_reserved:
            assert other_reserved is False
    finally:
        release_outer.set()
        nested_holder.join(timeout=3)
        unregister()

    assert notified == ["exit"]
    assert maintenance_lock.has_active_maintenance_mutex(db_file) is False
    with maintenance_lock.reserve_maintenance_mutex(db_file) as acquired_after:
        assert acquired_after is True


def test_backup_and_log_cleanup_retention_policies_and_window_reread(
    db_path, schema_conn, tmp_path, monkeypatch
) -> None:
    # 1) 备份保留策略：最新 MIN_KEEP_BACKUPS 份一律保留，超龄且超出保底数量的旧备份按最旧优先淘汰，非备份文件不动。
    backup_dir = tmp_path / "retention_backups"
    backup_dir.mkdir()
    now_dt = datetime.now()
    old_names = []
    for idx in range(MIN_KEEP_BACKUPS + 2):
        fp = backup_dir / f"aps_backup_2025010{idx}_000000_auto.db"
        fp.write_bytes(b"backup")
        ts = (now_dt - timedelta(days=20 - idx)).timestamp()
        os.utime(fp, (ts, ts))
        old_names.append(fp.name)
    unrelated = backup_dir / "notes.txt"
    unrelated.write_text("keep", encoding="utf-8")

    removed, meta = cleanup_task.cleanup_backups_with_limit(str(backup_dir), keep_days=7, max_delete=10)
    assert removed == 2 and meta["min_keep"] == MIN_KEEP_BACKUPS and meta["kept_recent_count"] == MIN_KEEP_BACKUPS
    remaining_backups = sorted(p.name for p in backup_dir.glob("aps_backup_*.db"))
    assert remaining_backups == old_names[2:]
    assert unrelated.exists()

    # 2) 操作日志保留策略：UTC 截止时间 + min_keep_logs + max_delete。
    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 16, 0, 30)

        @classmethod
        def utcnow(cls):
            return cls(2026, 10, 15, 16, 30)

    monkeypatch.setattr(cleanup_task, "datetime", _Clock)
    times = (
        "2026-10-14 16:29:58",
        "2026-10-14 16:29:59",
        "2026-10-14 16:30:00",
        "2026-10-14 16:30:01",
        "2026-10-14 23:59:59",
        "2026-10-15 16:30:00",
    )
    schema_conn.executemany(
        "INSERT INTO OperationLogs(log_time,log_level,module,action) VALUES (?,'INFO','system','test')",
        [(v,) for v in times],
    )
    deleted, log_meta = cleanup_task.cleanup_operation_logs_with_limit(
        schema_conn, keep_days=1, min_keep_logs=4, max_delete=1
    )
    assert deleted == 1 and log_meta["cutoff"] == "2026-10-14 16:30:00" and log_meta["candidates"] == 2
    deleted, _ = cleanup_task.cleanup_operation_logs_with_limit(
        schema_conn, keep_days=1, min_keep_logs=4, max_delete=10
    )
    assert deleted == 1
    deleted, stop_meta = cleanup_task.cleanup_operation_logs_with_limit(
        schema_conn, keep_days=1, min_keep_logs=4, max_delete=10
    )
    assert deleted == 0 and stop_meta["reason"] == "total_le_min_keep"

    # 3) 锁内重读配置：进入维护窗前关闭自动清理日志，锁内必须 0 删除。
    with closing(get_connection(db_path)) as conn, conn:
        repo = SystemConfigRepository(conn)
        repo.set("auto_backup_enabled", "no")
        repo.set("auto_backup_cleanup_enabled", "no")
        repo.set("auto_log_cleanup_enabled", "yes")
        repo.set("auto_log_cleanup_keep_days", "1")
        repo.set("auto_log_cleanup_interval_minutes", "60")
        conn.executemany(
            "INSERT INTO OperationLogs(log_time, log_level, module, action) VALUES (?, 'INFO', 'system', 'old')",
            [("2020-01-01 00:00:00",) for _ in range(60)],
        )

    @contextmanager
    def _disable_before_window():
        with closing(get_connection(db_path)) as writer, writer:
            SystemConfigRepository(writer).set("auto_log_cleanup_enabled", "no")
        yield

    with closing(get_connection(db_path)) as worker_conn:
        SystemMaintenanceService.run_if_due(
            worker_conn,
            db_path=db_path,
            backup_dir=str(backup_dir),
            backup_keep_days_default=7,
            logger=logging.getLogger("tests.window_reread"),
            op_logger=OperationLogger(worker_conn, logger=logging.getLogger("tests.window_reread")),
            admission_window=_disable_before_window,
        )
        assert worker_conn.execute("SELECT COUNT(*) FROM OperationLogs").fetchone()[0] == 60


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")])
def test_operation_log_detail_enforces_strict_json(schema_conn, number) -> None:
    op_logger = OperationLogger(schema_conn, logger=logging.getLogger("tests.op_log_strict"))
    assert op_logger.info("system", "probe", detail={"value": number}) is False
    with pytest.raises(ValueError, match="Out of range float values are not JSON compliant"):
        op_logger.info("system", "probe", detail={"value": number}, raise_on_fail=True)
    assert op_logger.info("system", "probe", detail={"value": 1.5, "名称": "设备"}) is True
    assert [row[0] for row in schema_conn.execute("SELECT detail FROM OperationLogs")] == [
        canonical_json({"value": 1.5, "名称": "设备"})
    ]


def test_auto_backup_failure_pauses_cleanup_state_matrix(db_path, tmp_path, monkeypatch, caplog):
    """验证 §4.2 自动备份失败暂停清理状态矩阵：失败后静默跳过且不进维护窗、日志清理独立、关闭放行、恢复成功后当轮放行。"""
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    base_now = datetime(2026, 12, 26, 10, 0, 0)
    old_ts = (base_now - timedelta(days=30)).timestamp()
    for idx in range(MIN_KEEP_BACKUPS + 3):
        fp = backup_dir / f"aps_backup_2025010{idx}_000000_auto.db"
        fp.write_bytes(b"backup")
        os.utime(fp, (old_ts, old_ts))

    current_time = [base_now]

    class _FakeDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return current_time[0]

        @classmethod
        def utcnow(cls):
            return current_time[0]

    monkeypatch.setattr("core.services.system.system_maintenance_service.datetime", _FakeDateTime)
    monkeypatch.setattr("core.services.system.maintenance.cleanup_task.datetime", _FakeDateTime)

    with closing(get_connection(db_path)) as conn, conn:
        repo = SystemConfigRepository(conn)
        repo.set("auto_backup_enabled", "yes")
        repo.set("auto_backup_interval_minutes", "60")
        repo.set("auto_backup_cleanup_enabled", "yes")
        repo.set("auto_backup_cleanup_interval_minutes", "10")
        repo.set("auto_backup_keep_days", "7")
        repo.set("auto_log_cleanup_enabled", "yes")
        repo.set("auto_log_cleanup_interval_minutes", "10")
        repo.set("auto_log_cleanup_keep_days", "1")
        conn.executemany(
            "INSERT INTO OperationLogs(log_time, log_level, module, action) VALUES (?, 'INFO', 'system', 'old')",
            [("2020-01-01 00:00:00",) for _ in range(65)],
        )

    logger = logging.getLogger("tests.backup_failure_pause_matrix")
    window_entries = []

    @contextmanager
    def _track_window():
        window_entries.append(current_time[0])
        yield

    # 1) 首次到期备份失败 → 当轮跳过备份清理、记 1 条暂停告警、不推进清理作业时间；操作日志清理照常独立运行。
    monkeypatch.setattr(
        backup_task.BackupManager, "backup", lambda self, suffix="auto": (_ for _ in ()).throw(OSError("disk full"))
    )
    with closing(get_connection(db_path)) as conn:
        with caplog.at_level(logging.WARNING, logger=logger.name):
            SystemMaintenanceService.run_if_due(
                conn,
                db_path=db_path,
                backup_dir=str(backup_dir),
                backup_keep_days_default=60,
                logger=logger,
                op_logger=OperationLogger(conn, logger=logger),
                admission_window=_track_window,
            )
        assert len(list(backup_dir.glob("aps_backup_*.db"))) == MIN_KEEP_BACKUPS + 3
        job_map = {item.job_key: item for item in SystemJobStateRepository(conn).list_all()}
        assert SystemMaintenanceService.JOB_AUTO_BACKUP_CLEANUP not in job_map
        assert SystemMaintenanceService.JOB_AUTO_LOG_CLEANUP in job_map
        assert conn.execute("SELECT COUNT(*) FROM OperationLogs").fetchone()[0] < 65
        assert len(window_entries) == 1
        pause_warnings_after_round1 = caplog.text.count("reason=auto_backup_failed_this_round")
        assert pause_warnings_after_round1 == 1

        # 2) 11 秒后再次检查（备份未到期、日志清理未到期、备份清理到期但被历史失败暂停）→ 预判直接过滤，0 进维护窗、0 刷屏、0 删备份。
        current_time[0] = base_now + timedelta(seconds=11)
        with caplog.at_level(logging.WARNING, logger=logger.name):
            SystemMaintenanceService.run_if_due(
                conn,
                db_path=db_path,
                backup_dir=str(backup_dir),
                backup_keep_days_default=60,
                logger=logger,
                op_logger=OperationLogger(conn, logger=logger),
                admission_window=_track_window,
            )
        assert len(window_entries) == 1
        assert len(list(backup_dir.glob("aps_backup_*.db"))) == MIN_KEEP_BACKUPS + 3
        assert caplog.text.count("reason=auto_backup_failed_this_round") == pause_warnings_after_round1

        # 3) 关闭自动备份再重新开启（仍留上次失败记录、未到期）→ 仍暂停备份清理；合法关闭（"no"）→ 放行清理。
        with conn:
            SystemConfigRepository(conn).set("auto_backup_enabled", "no")
        with conn:
            SystemConfigRepository(conn).set("auto_backup_enabled", "yes")
        SystemMaintenanceService.run_if_due(
            conn,
            db_path=db_path,
            backup_dir=str(backup_dir),
            backup_keep_days_default=60,
            logger=logger,
            op_logger=OperationLogger(conn, logger=logger),
            admission_window=_track_window,
        )
        assert len(window_entries) == 1
        assert len(list(backup_dir.glob("aps_backup_*.db"))) == MIN_KEEP_BACKUPS + 3

        # 合法关闭 auto_backup_enabled="no"：备份清理立刻放行并保留最近 MIN_KEEP_BACKUPS 份。
        with conn:
            SystemConfigRepository(conn).set("auto_backup_enabled", "no")
        SystemMaintenanceService.run_if_due(
            conn,
            db_path=db_path,
            backup_dir=str(backup_dir),
            backup_keep_days_default=60,
            logger=logger,
            op_logger=OperationLogger(conn, logger=logger),
            admission_window=_track_window,
        )
        assert len(window_entries) == 2
        assert len(list(backup_dir.glob("aps_backup_*.db"))) == MIN_KEEP_BACKUPS

        # 4) 重新开启自动备份 + 新增过期旧备份 + 间隔到期后备份恢复成功（partial 算成功落地）→ 当轮同时放行清理！
        extra_old = backup_dir / "aps_backup_20240101_000000_auto.db"
        extra_old.write_bytes(b"old")
        os.utime(extra_old, (old_ts, old_ts))
        with conn:
            SystemConfigRepository(conn).set("auto_backup_enabled", "yes")
        current_time[0] = base_now + timedelta(minutes=61)

        def _ok_backup(self, suffix="auto"):
            out = os.path.join(self.backup_dir, f"aps_backup_20261226_110100_{suffix}.db")
            with open(out, "wb") as fh:
                fh.write(b"new-good-backup")
            now_ts = current_time[0].timestamp()
            os.utime(out, (now_ts, now_ts))
            return out

        real_stat = os.stat
        stat_failed_once = [False]

        def _stat_fail_only_new_backup(path, *args, **kwargs):
            if str(path).endswith("aps_backup_20261226_110100_auto.db") and not stat_failed_once[0]:
                stat_failed_once[0] = True
                raise OSError("stat transient")
            return real_stat(path, *args, **kwargs)

        monkeypatch.setattr(backup_task.BackupManager, "backup", _ok_backup)
        monkeypatch.setattr(backup_task.os, "stat", _stat_fail_only_new_backup)
        SystemMaintenanceService.run_if_due(
            conn,
            db_path=db_path,
            backup_dir=str(backup_dir),
            backup_keep_days_default=60,
            logger=logger,
            op_logger=OperationLogger(conn, logger=logger),
            admission_window=nullcontext,
        )
        assert not extra_old.exists()
        assert (backup_dir / "aps_backup_20261226_110100_auto.db").exists()
        jobs_after_partial = {item.job_key: item for item in SystemJobStateRepository(conn).list_all()}
        st = jobs_after_partial.get(SystemMaintenanceService.JOB_AUTO_BACKUP)
        cleanup_st = jobs_after_partial.get(SystemMaintenanceService.JOB_AUTO_BACKUP_CLEANUP)
        assert st is not None and st.last_run_detail is not None
        assert cleanup_st is not None
        assert json.loads(st.last_run_detail)["status"] == "partial"

        # 5) partial 落地后推进 11 分钟（备份未到期、清理到期）→ 历史成功判定放行清理，删掉超出保底数的最旧过期备份。
        next_old = backup_dir / "aps_backup_20230101_000000_auto.db"
        next_old.write_bytes(b"oldest")
        os.utime(next_old, (old_ts, old_ts))
        current_time[0] = base_now + timedelta(minutes=72)
        SystemMaintenanceService.run_if_due(
            conn,
            db_path=db_path,
            backup_dir=str(backup_dir),
            backup_keep_days_default=60,
            logger=logger,
            op_logger=OperationLogger(conn, logger=logger),
            admission_window=nullcontext,
        )
        assert not next_old.exists()
        jobs_after_next = {item.job_key: item for item in SystemJobStateRepository(conn).list_all()}
        assert jobs_after_next[SystemMaintenanceService.JOB_AUTO_BACKUP].last_run_time == st.last_run_time
        assert (
            jobs_after_next[SystemMaintenanceService.JOB_AUTO_BACKUP_CLEANUP].last_run_time != cleanup_st.last_run_time
        )
