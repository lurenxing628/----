"""SQLite 连接级守卫：query_only 开关。

服务层不再自己拼 PRAGMA；这里只做执行与最小规范化，不做业务裁决。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator, Tuple

_QUERY_ONLY: ContextVar[Tuple[sqlite3.Connection, ...]] = ContextVar("aps_query_only", default=())


@contextmanager
def query_only(conn: sqlite3.Connection) -> Iterator[None]:
    """最外层拥有只读开关；同连接嵌套直接加入已有作用域，退出关闭。"""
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
