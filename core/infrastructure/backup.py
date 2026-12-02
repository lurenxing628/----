"""数据库备份、当前库文件准入与整库复制（BackupManager / admit_backup）。

备份与恢复合同：
- 备份创建后必须通过 PRAGMA integrity_check 才能升正式备份（既有 R32/O27 合同）；
- 恢复源由 admit_backup 在受理时准入：只读打开、PRAGMA integrity_check，再按启动同一套规则
  （migration_state.require_current_database）核对当前版本与结构；打不开、不完整、版本结构不对或结构读不出来
  都抛 BackupIntegrityError，此时主库没碰、也没有保护副本。准入过的只读连接直接用来覆盖主库；
- 备份、覆盖主库与自动回滚共用整库复制原语 _copy_database：分批复制，连续锁忙超过 COPY_LOCK_WAIT_SECONDS 就中止；
- 自动回滚直接用恢复前保护副本，副本在建立时已通过完整性检查；
- 备份轮换由维护清理服务负责，数量保底常量为 MIN_KEEP_BACKUPS。
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterator, Tuple

from core.infrastructure.maintenance_lock import maintenance_window
from core.infrastructure.migration_state import (
    MigrationContractError,
    SchemaVersionMismatchError,
    require_current_database,
)
from core.infrastructure.safe_files import (
    create_fixed_file_exclusive,
    guard_fixed_file_open_target,
    remove_fixed_file,
    stat_regular_file,
)
from core.infrastructure.sqlite_integrity import BackupIntegrityError, BackupVersionIncompatibleError
from core.infrastructure.sqlite_integrity import run_sqlite_integrity_check as _run_sqlite_integrity_check

__all__ = [
    "AdmittedBackup",
    "BackupManager",
    "BackupPrePublishError",
    "COPY_LOCK_WAIT_SECONDS",
    "MIN_KEEP_BACKUPS",
    "admit_backup",
    "backup_file_io_lock",
    "copy_database_snapshot",
]


class BackupPrePublishError(OSError):
    """备份在正式文件发布（os.replace）落地前失败；保证未生成正式备份文件且原数据库未改动。"""


# 按规范化真实路径索引的进程内备份文件短临界区锁（含引用计数防字典泄漏）：
# - 下载与自动清理只拿目标文件锁，不拿 maintenance_window；
# - 手动删除先拿目标旧备份文件锁再进 maintenance_window，等待同文件下载时不阻塞其他请求；
# - 新增备份与恢复前保护副本只在 maintenance_window 内对新建唯一文件名拿锁，两边目标路径不相交，零死锁。
_BACKUP_FILE_IO_LOCKS_GUARD = threading.Lock()
_BACKUP_FILE_IO_LOCKS: Dict[str, Tuple[threading.RLock, int]] = {}


def _backup_file_lock_key(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


@contextmanager
def backup_file_io_lock(path: str) -> Iterator[None]:
    """协调同一备份文件路径的读字节、删除与原子发布（os.replace），不同备份文件互不阻塞。"""
    key = _backup_file_lock_key(path)
    with _BACKUP_FILE_IO_LOCKS_GUARD:
        entry = _BACKUP_FILE_IO_LOCKS.get(key)
        if entry is None:
            lock = threading.RLock()
            _BACKUP_FILE_IO_LOCKS[key] = (lock, 1)
        else:
            lock, count = entry
            _BACKUP_FILE_IO_LOCKS[key] = (lock, count + 1)
    acquired = False
    try:
        lock.acquire()
        acquired = True
        yield
    finally:
        if acquired:
            lock.release()
        with _BACKUP_FILE_IO_LOCKS_GUARD:
            cur_lock, count = _BACKUP_FILE_IO_LOCKS[key]
            if count == 1:
                del _BACKUP_FILE_IO_LOCKS[key]
            else:
                _BACKUP_FILE_IO_LOCKS[key] = (cur_lock, count - 1)

# 备份轮换修剪的数量保底：无论 keep_days 多短、停机多久，至少保留最新 N 份备份
#（对称于日志清理的 MIN_KEEP_LOGS 保底）。
MIN_KEEP_BACKUPS = 3


# 整库复制等别的连接放锁的上限（秒）：覆盖主库的连接按它设 busy_timeout，复制进度里连续锁忙超过它就中止这次复制。
COPY_LOCK_WAIT_SECONDS = 30
# SQLite 备份接口遇到锁时返回的状态：SQLITE_BUSY、SQLITE_LOCKED。
_LOCK_WAIT_STATUSES = (5, 6)
# 整库复制每一步复制的页数：每复制完一批，进度回调就收到一次 SQLITE_OK，锁忙计时从那一刻重新算。
_COPY_PAGES_PER_STEP = 256


@dataclass(frozen=True)
class AdmittedBackup:
    """通过恢复准入的备份：connection 是在所选文件上做完全部检查的只读连接，恢复直接从它整库复制；由调用方关闭。"""

    connection: sqlite3.Connection


def _open_database_file(path: str, mode: str, **kwargs) -> sqlite3.Connection:
    """按 SQLite URI 的 ``mode``（ro / rw）打开已存在的库文件；文件不在时打开失败，不会新建空库。"""
    uri = Path(os.path.abspath(path)).as_uri() + "?mode=" + mode
    return sqlite3.connect(uri, uri=True, **kwargs)


def _copy_database(source: sqlite3.Connection, dest: sqlite3.Connection) -> None:
    """把 source 整库复制到 dest（备份、覆盖主库与自动回滚共用）。

    CPython 3.8 的 ``backup()`` 遇到 BUSY/LOCKED 每 250ms 无限重试；进度回调在连续锁忙超过 COPY_LOCK_WAIT_SECONDS
    时抛错中止复制。按 _COPY_PAGES_PER_STEP 分批复制，复制一直有进展时不受这个上限约束。
    """
    last_progress = time.monotonic()

    def progress(status: int, _remaining: int, _total: int) -> None:
        nonlocal last_progress
        now = time.monotonic()
        if status not in _LOCK_WAIT_STATUSES:
            last_progress = now
        elif now - last_progress >= COPY_LOCK_WAIT_SECONDS:
            raise sqlite3.OperationalError(f"数据库连续 {COPY_LOCK_WAIT_SECONDS} 秒被其他连接占用，整库复制已中止。")

    source.backup(dest, pages=_COPY_PAGES_PER_STEP, progress=progress)


def _copy_to_rollback_snapshot(source: sqlite3.Connection, dest: sqlite3.Connection) -> None:
    """把 source 整库复制到 dest 并复位为单文件回滚日志模式，避免备份或交付快照携带 WAL 头。"""
    _copy_database(source, dest)
    dest.execute("PRAGMA journal_mode=DELETE")


def copy_database_snapshot(source: sqlite3.Connection, dest_path: str) -> None:
    """把已准入只读连接 source 的一致快照整库复制到新建的 dest_path 文件，并复位为单文件回滚日志模式。"""
    fd = create_fixed_file_exclusive(dest_path)
    os.close(fd)
    with closing(_open_database_file(dest_path, "rw")) as dest:
        _copy_to_rollback_snapshot(source, dest)


def admit_backup(path: str) -> AdmittedBackup:
    """数据库文件准入：只读打开并固定读快照，过 PRAGMA integrity_check，再按启动同一套规则核对当前版本与结构。
    系统维护恢复的备份与便携交付的预置业务库共用这一条准入。拒绝 0 表无结构空文件，仅完整 v52 结构的备份库可恢复
    （含业务数据为空的 v52 库）；已标定但与当前程序不兼容的旧版/新版抛 BackupVersionIncompatibleError，
    其余打不开、不完整、无版本/结构不对、结构读不出来（例如 sqlite_master 里的结构文本损坏，integrity_check 查不出）
    都抛 BackupIntegrityError，这里不记日志，由拒绝它的调用方处理一次。"""
    name = os.path.basename(path)
    try:
        connection = _open_database_file(path, "ro", isolation_level=None)
    except sqlite3.Error as exc:
        raise BackupIntegrityError(f"数据库文件打不开（{name}）：{exc}") from exc
    try:
        try:
            connection.execute("BEGIN")
            _run_sqlite_integrity_check(
                connection,
                check_label=f"数据库文件完整性检查（{name}）",
                execute_failed_hint="视为不可信数据库文件",
            )
            require_current_database(connection)
        except SchemaVersionMismatchError as exc:
            raise BackupVersionIncompatibleError(
                f"数据库文件版本不兼容（{name}）：{exc}",
                actual_version=exc.actual_version,
                expected_version=exc.expected_version,
                mismatch_kind=exc.mismatch_kind,
            ) from exc
        except (MigrationContractError, sqlite3.Error) as exc:
            raise BackupIntegrityError(
                f"数据库文件的版本或结构不对，或结构读不出来（{name}）：{exc}"
            ) from exc
    except BaseException:
        connection.close()
        raise
    return AdmittedBackup(connection)


class BackupManager:
    def __init__(
        self,
        db_path: str,
        backup_dir: str,
        *,
        logger: logging.Logger,
    ):
        self.db_path = db_path
        self.backup_dir = backup_dir
        self.logger = logger
        try:
            os.makedirs(backup_dir, exist_ok=True)
        except OSError as exc:
            raise BackupPrePublishError(f"创建备份目录失败（{backup_dir}）：{exc}") from exc

    @staticmethod
    def format_filename(suffix: str, *, now: datetime) -> str:
        return f"aps_backup_{now.strftime('%Y%m%d_%H%M%S')}_{suffix}.db"

    def backup(self, suffix: str) -> str:
        return self.backup_named(self.format_filename(suffix, now=datetime.now()))

    def backup_named(self, backup_name: str) -> str:
        backup_path = os.path.join(self.backup_dir, backup_name)
        tmp_path = backup_path + ".tmp"

        try:
            with maintenance_window(self.db_path, logger=self.logger, action="backup"):
                try:
                    remove_fixed_file(tmp_path)
                    fd = create_fixed_file_exclusive(tmp_path)
                    os.close(fd)

                    stat_regular_file(self.db_path)
                    with closing(_open_database_file(self.db_path, "rw")) as source:
                        with closing(_open_database_file(tmp_path, "rw")) as dest:
                            _copy_to_rollback_snapshot(source, dest)
                            _run_sqlite_integrity_check(
                                dest,
                                check_label="备份后的数据库完整性检查",
                                execute_failed_hint="视为不可信备份，不落地",
                            )
                except (OSError, sqlite3.Error, BackupIntegrityError) as exc:
                    raise BackupPrePublishError(f"备份在发布前失败（{backup_name}）：{exc}") from exc
                with backup_file_io_lock(backup_path):
                    try:
                        guard_fixed_file_open_target(backup_path)
                    except OSError as exc:
                        raise BackupPrePublishError(f"备份目标路径检查失败（{backup_name}）：{exc}") from exc
                    try:
                        os.replace(tmp_path, backup_path)
                    except OSError as exc:
                        try:
                            os.lstat(backup_path)
                        except FileNotFoundError:
                            raise BackupPrePublishError(
                                f"发布备份文件失败且未生成正式文件（{backup_name}）：{exc}"
                            ) from exc
                        except OSError:
                            pass
                        raise
                self.logger.info(f"数据库已备份：{backup_path}")
                return backup_path
        finally:
            try:
                remove_fixed_file(tmp_path)
            except OSError as exc:
                self.logger.warning(f"清理备份临时文件失败（{tmp_path}）：{exc}")

    def overwrite(self, source: sqlite3.Connection) -> None:
        """把 source 整库盖到主库（恢复覆盖与自动回滚共用）。"""
        with closing(_open_database_file(self.db_path, "rw", timeout=COPY_LOCK_WAIT_SECONDS)) as dest:
            _copy_database(source, dest)

    def roll_back(self, protection_path: str) -> None:
        """用恢复前保护副本还原主库；副本建立时已通过完整性检查。"""
        with closing(_open_database_file(protection_path, "ro")) as source:
            self.overwrite(source)
