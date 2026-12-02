"""schema.sql 的定位与“声明结构”解析。

schema.sql 是生成物（python -m tools.generate_schema_sql --write），手写源是 DDL 模块；
运行期需要“声明了哪些表、每张表有哪些列、哪些列组不许重复”时，把文本装进一个隔离的 :memory: 库再用
PRAGMA 读，不再用正则猜 CREATE TABLE / CREATE UNIQUE INDEX。schema.sql 随程序发布、运行中不变，同一路径进程内只读一次。
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys
from functools import lru_cache
from typing import Any, Dict, NamedTuple, Optional, Tuple

# 确保进程内 sqlite3.converters["DATE"] 已按产品统一口径注册，再生成静态捕获转换器映射。
from . import sqlite_udf as _sqlite_udf  # noqa: F401

_TEXT_CACHE: Dict[str, str] = {}


def resolve_schema_path(schema_path: Optional[str]) -> str:
    """纯路径解析：显式路径 → 仓库根 → frozen exe 同目录 → 当前目录；找不到抛 FileNotFoundError。"""
    if not schema_path:
        candidates = [os.path.join(os.path.dirname(__file__), "..", "..", "schema.sql")]
        if getattr(sys, "frozen", False):
            candidates.append(os.path.join(os.path.dirname(sys.executable), "schema.sql"))
        candidates.append(os.path.join(os.getcwd(), "schema.sql"))
        for candidate in candidates:
            absolute = os.path.abspath(candidate)
            if os.path.exists(absolute):
                return absolute
        raise FileNotFoundError("找不到数据库结构文件：schema.sql（请确认工作目录或打包参数包含该文件）")
    schema_path = os.path.abspath(schema_path)
    if not os.path.exists(schema_path):
        raise FileNotFoundError(f"找不到数据库结构文件：{schema_path}")
    return schema_path


def load_schema_sql(schema_path: Optional[str] = None) -> str:
    """读取 schema.sql 文本；同一路径进程内只读一次。"""
    path = resolve_schema_path(schema_path)
    if path not in _TEXT_CACHE:
        with open(path, encoding="utf-8") as handle:
            _TEXT_CACHE[path] = handle.read()
    return _TEXT_CACHE[path]


class DeclaredTable(NamedTuple):
    """一张表的声明：列名（声明顺序），以及主键与无条件唯一约束各自的列组。"""

    columns: Tuple[str, ...]
    unique_keys: Tuple[Tuple[str, ...], ...]


class DeclaredCaptureTable(NamedTuple):
    """一张表在原始存储捕获时的静态声明：声明列序、原始读取投影串与列转换器映射。"""

    columns: Tuple[str, ...]
    projection: str
    converters: Dict[str, Any]


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _parse_schema(
    schema_sql: str,
) -> Tuple[Dict[str, DeclaredTable], Dict[str, DeclaredCaptureTable]]:
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(schema_sql)
        names = [
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY rowid")
        ]
        tables: Dict[str, DeclaredTable] = {}
        capture_tables: Dict[str, DeclaredCaptureTable] = {}
        for name in names:
            info = conn.execute("PRAGMA table_info(" + _quoted(name) + ")").fetchall()
            columns = tuple(row[1] for row in info)
            projection = ",".join(
                "+" + _quoted(column) + ' AS "wb_raw_' + str(index) + '"'
                for index, column in enumerate(columns)
            )
            converters = {
                row[1]: sqlite3.converters[kind]
                for row in info
                for kind in (re.split(r"[ (]", row[2], maxsplit=1)[0].upper(),)
                if kind in sqlite3.converters
            }
            capture_tables[name] = DeclaredCaptureTable(columns, projection, converters)
            if not name.startswith("sqlite_"):
                keys = [tuple(row[1] for row in sorted((row for row in info if row[5]), key=lambda row: row[5]))]
                for _seq, index, unique, _origin, partial in conn.execute("PRAGMA index_list(" + _quoted(name) + ")"):
                    if unique and not partial:
                        keys.append(tuple(row[2] for row in conn.execute("PRAGMA index_info(" + _quoted(index) + ")")))
                tables[name] = DeclaredTable(columns, tuple(dict.fromkeys(key for key in keys if key)))
    finally:
        conn.close()
    return tables, capture_tables


@lru_cache(maxsize=None)
def _bundled_schema() -> Tuple[Dict[str, DeclaredTable], Dict[str, DeclaredCaptureTable]]:
    return _parse_schema(load_schema_sql())


def declared_tables() -> Dict[str, DeclaredTable]:
    """当前 schema.sql 声明的业务与工作台表（含 SchemaVersion，不含 sqlite_*），经进程内缓存复用，缓存建立后不再重复解析。

    ``unique_keys`` 是 PRIMARY KEY（含 INTEGER PRIMARY KEY）、列级与表级 UNIQUE、``CREATE UNIQUE INDEX`` 的列组，
    同一列组只记一次。带 WHERE 的部分唯一索引只约束满足条件的行，不在其中，由读这些行的地方自己核对。
    """
    return _bundled_schema()[0]


def declared_capture_tables() -> Dict[str, DeclaredCaptureTable]:
    """当前 schema.sql 声明的全部物理表（含 ``sqlite_sequence``）的捕获元数据，经进程内缓存复用，缓存建立后不再重复解析。"""
    return _bundled_schema()[1]
