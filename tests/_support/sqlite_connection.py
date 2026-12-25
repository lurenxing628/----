"""测试用 SQLite 连接：打开参数（锁等待、连接类）由测试决定，打开后的配置与产品连接走同一条路。"""

import logging
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Iterator, Optional

from core.infrastructure.database import ensure_schema_on_connection, get_connection
from core.infrastructure.sqlite_udf import configure_connection, ensure_sqlite_runtime


def ensure_schema(db_path: str, logger: logging.Logger, schema_path: Optional[str] = None) -> None:
    """按产品连接与结构准入契约初始化或核验测试文件库。"""
    conn = get_connection(db_path)
    try:
        ensure_schema_on_connection(conn, logger, schema_path=schema_path)
    finally:
        conn.close()


def open_test_connection(target, *, timeout=5.0, factory=sqlite3.Connection):
    """按产品口径（行映射、外键、SQL 函数）打开测试库；`target` 可以是文件路径或 ``":memory:"``。"""
    conn = sqlite3.connect(str(target), timeout=timeout, factory=factory, check_same_thread=False)
    configure_connection(conn)
    return conn


@contextmanager
def open_readonly_immutable(path: str) -> Iterator[sqlite3.Connection]:
    """只读、不可变方式打开调用方独占的库副本；打开前的能力核验与打开后的配置都与产品读写连接一致。"""
    ensure_sqlite_runtime()
    uri = Path(path).absolute().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        configure_connection(conn)
        yield conn
