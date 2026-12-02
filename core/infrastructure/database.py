from __future__ import annotations

import logging
import os
import re
import sqlite3
from pathlib import Path
from typing import Optional

from core.infrastructure.sqlite_udf import DETECT_TYPES, configure_connection, ensure_sqlite_runtime

from .migration_state import require_current_database
from .safe_files import (
    create_fixed_file_exclusive,
    guard_fixed_file_open_target,
)
from .schema_declaration import load_schema_sql
from .schema_probe import user_table_count

__all__ = [
    "get_connection",
    "ensure_schema",
    "ensure_schema_on_connection",
]


def _sqlite_file_uri(db_path: str) -> str:
    return f"{Path(os.path.abspath(db_path)).as_uri()}?mode=rw"


def _ensure_sqlite_db_target_ready(db_path: str) -> None:
    if guard_fixed_file_open_target(db_path) is not None:
        return
    fd = create_fixed_file_exclusive(db_path)
    os.close(fd)


def get_connection(db_path: str) -> sqlite3.Connection:
    """
    获取产品读写连接（每请求一个连接，避免跨线程问题）；文件库只按固定文件目标以读写方式打开。

    首次触库前先核验 SQLite 能力，缺 JSON1 时在创建库文件之前拒绝，不留空库文件。
    """
    ensure_sqlite_runtime()
    is_memory_db = db_path.strip() == ":memory:"
    connect_target = db_path
    if not is_memory_db:
        _ensure_sqlite_db_target_ready(db_path)
        connect_target = _sqlite_file_uri(db_path)
    conn = sqlite3.connect(connect_target, detect_types=DETECT_TYPES, check_same_thread=False, uri=not is_memory_db)
    try:
        configure_connection(conn)
        return conn
    except Exception:
        conn.close()
        raise


def _rollback_failed_schema_initialization(
    conn: sqlite3.Connection, init_exc: Exception, logger: logging.Logger
) -> None:
    try:
        conn.rollback()
    except Exception as rollback_exc:
        logger.error(f"数据库结构初始化失败后的回滚也失败，数据库状态不可信：init={init_exc}; rollback={rollback_exc}")
        raise RuntimeError("数据库结构初始化失败，且回滚失败；数据库状态不可信") from rollback_exc


def _build_schema_exec_script(sql: str) -> str:
    # PRAGMA foreign_keys cannot be changed inside a transaction.
    clean_sql = re.sub(r"(?im)^\s*PRAGMA\s+foreign_keys\s*=\s*\w+;?", "", sql)
    return "BEGIN;\n" + clean_sql + "\nCOMMIT;\n"


def ensure_schema_on_connection(conn: sqlite3.Connection, logger: logging.Logger, schema_path: Optional[str] = None) -> None:
    """空库（还没有任何表的新库文件）按 schema.sql 建成当前版本；非空库按当前库准入 require_current_database
    核对版本与结构，旧版本、新版本或结构走样的库以 MigrationContractError 阻断启动，不迁移、不补齐。"""
    try:
        if user_table_count(conn) == 0:
            conn.executescript(_build_schema_exec_script(load_schema_sql(schema_path)))
        else:
            # One current-database admission owns one read transaction.
            conn.execute("BEGIN")
            require_current_database(conn)
            conn.commit()
        logger.info("数据库结构检查完成（已确保所有表存在）。")
    except Exception as init_exc:
        # 失败尽最大努力回滚，避免半初始化状态
        _rollback_failed_schema_initialization(conn, init_exc, logger)
        raise


def ensure_schema(db_path: str, logger: logging.Logger, schema_path: Optional[str] = None) -> None:
    """确保数据库表结构存在且符合当前版本契约（规则见 ``ensure_schema_on_connection``）。"""
    conn = get_connection(db_path)
    try:
        ensure_schema_on_connection(conn, logger, schema_path=schema_path)
    finally:
        conn.close()
