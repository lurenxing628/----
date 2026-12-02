"""Shared SQLite integrity checks for backup creation and database file admission (restore and delivery)."""

from __future__ import annotations

import sqlite3


class BackupIntegrityError(RuntimeError):
    """备份或待准入的数据库文件损坏、缺少业务表，或完整性校验无法执行。"""


class BackupVersionIncompatibleError(BackupIntegrityError):
    """备份或待准入的数据库文件物理完整但 SchemaVersion 与当前程序版本不兼容。"""

    def __init__(
        self,
        message: str,
        *,
        actual_version: int,
        expected_version: int,
        mismatch_kind: str,
    ) -> None:
        super().__init__(message)
        self.actual_version = actual_version
        self.expected_version = expected_version
        self.mismatch_kind = mismatch_kind


def run_sqlite_integrity_check(conn, *, check_label: str, execute_failed_hint: str) -> None:
    """在同一连接执行 PRAGMA integrity_check 校验物理完整性；失败只抛 BackupIntegrityError，日志由调用方在自己的失败出口记一次。"""
    try:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
    except sqlite3.Error as e:
        raise BackupIntegrityError(f"{check_label}执行失败（{execute_failed_hint}）：{e}") from e
    if rows != [("ok",)]:
        raise BackupIntegrityError(f"{check_label}失败：{rows}")
