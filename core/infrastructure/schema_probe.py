"""SQLite 结构自省探针：用户表个数（启动判空库、系统概况），只读、不做裁决。"""

from __future__ import annotations

import sqlite3


def user_table_count(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND substr(name, 1, 7) != 'sqlite_'"
    ).fetchone()
    return row[0]
