"""SQLite 连接级守卫与元数据探针：query_only 开关、data_version。

服务层不再自己拼 PRAGMA；这里只做执行与最小规范化，不做业务裁决。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator, Tuple

_QUERY_ONLY: ContextVar[Tuple[sqlite3.Connection, ...]] = ContextVar("aps_query_only", default=())


@contextmanager
def readonly_connection(conn: sqlite3.Connection) -> Iterator[None]:
    """登记新建的 SQLite 原生只读连接（如 mode=ro&immutable=1），使 query_only 直接短路免发 PRAGMA。"""
    token = _QUERY_ONLY.set(_QUERY_ONLY.get() + (conn,))
    try:
        yield
    finally:
        _QUERY_ONLY.reset(token)


@contextmanager
def query_only(conn: sqlite3.Connection) -> Iterator[None]:
    """最外层拥有只读开关；同连接嵌套或原生只读连接直接加入已有作用域，退出关闭。"""
    active = _QUERY_ONLY.get()
    if any(current is conn for current in active):
        yield
        return
    conn.execute("PRAGMA query_only=ON")
    token = _QUERY_ONLY.set(active + (conn,))
    try:
        yield
    finally:
        _QUERY_ONLY.reset(token)
        conn.execute("PRAGMA query_only=OFF")


def data_version(conn: sqlite3.Connection) -> int:
    """PRAGMA data_version，不吞 sqlite3.Error。"""
    return conn.execute("PRAGMA data_version").fetchone()[0]
