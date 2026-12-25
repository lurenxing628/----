"""进程级 SQLite schema 模板库克隆助手（磁盘文件库 + 内存库）。

每个进程按 `(os.getpid(), schema_path)` 仅初始化一次模板，放仓外 `tempfile.gettempdir()`，
进程退出时由 `atexit` 自动清理：
- `clone_schema_db(target_path)` 通过 `shutil.copyfile` 复制只读模板库（~5ms，替代 115ms–9.2s 建库）；
- `clone_memory_schema_conn()` 通过 `sqlite3.Connection.backup()` 克隆 `:memory:` 模板（~1.5ms，替代 ~100ms 重解析）。
"""

from __future__ import annotations

import atexit
import logging
import os
import shutil
import sqlite3
import tempfile
import threading
from pathlib import Path
from typing import Dict, Optional, Tuple, Type, Union

from core.infrastructure.database import ensure_schema_on_connection
from core.infrastructure.sqlite_udf import configure_connection
from tests._support.paths import REPO_ROOT
from tests._support.sqlite_connection import ensure_schema, open_test_connection

DEFAULT_SCHEMA_PATH: Path = REPO_ROOT / "schema.sql"

_LOCK = threading.Lock()
_DISK_TEMPLATES: Dict[Tuple[int, str], Tuple[Path, Path]] = {}
_MEM_TEMPLATES: Dict[Tuple[int, str], sqlite3.Connection] = {}
_CLEANUP_REGISTERED = False


def _silent_logger() -> logging.Logger:
    logger = logging.getLogger("tests._support.schema_template")
    if not logger.handlers:
        logger.addHandler(logging.NullHandler())
    logger.propagate = False
    return logger


def _resolve_schema_path(schema_path: Optional[Union[str, os.PathLike]]) -> str:
    target = DEFAULT_SCHEMA_PATH if schema_path is None else Path(os.fspath(schema_path))
    return os.path.abspath(str(target))


def _ensure_cleanup_registered() -> None:
    global _CLEANUP_REGISTERED
    if not _CLEANUP_REGISTERED:
        atexit.register(cleanup_schema_templates)
        _CLEANUP_REGISTERED = True


def _build_disk_template(resolved_schema_path: str) -> Tuple[Path, Path]:
    pid = os.getpid()
    template_dir = Path(tempfile.mkdtemp(prefix=f"aps_schema_tpl_{pid}_"))
    build_path = template_dir / "template.building.db"
    final_path = template_dir / "template.db"
    try:
        ensure_schema(str(build_path), _silent_logger(), schema_path=resolved_schema_path)
        os.replace(str(build_path), str(final_path))
        os.chmod(str(final_path), 0o444)
    except BaseException:
        shutil.rmtree(str(template_dir), ignore_errors=True)
        raise
    return template_dir, final_path


def _build_memory_template(resolved_schema_path: str) -> sqlite3.Connection:
    conn = open_test_connection(":memory:")
    try:
        ensure_schema_on_connection(conn, _silent_logger(), schema_path=resolved_schema_path)
    except BaseException:
        conn.close()
        raise
    return conn


def get_schema_template_path(schema_path: Optional[Union[str, os.PathLike]] = None) -> Path:
    """返回当前进程针对 `schema_path` 的只读磁盘模板库路径（首次调用按需构建）。"""
    resolved = _resolve_schema_path(schema_path)
    key = (os.getpid(), resolved)
    with _LOCK:
        cached = _DISK_TEMPLATES.get(key)
        if cached is not None and cached[1].is_file():
            return cached[1]
        _ensure_cleanup_registered()
        template_dir, template_path = _build_disk_template(resolved)
        _DISK_TEMPLATES[key] = (template_dir, template_path)
        return template_path


def clone_schema_db(
    target_path: Union[str, os.PathLike],
    *,
    schema_path: Optional[Union[str, os.PathLike]] = None,
) -> Path:
    """将进程级只读模板库经 `shutil.copyfile` 克隆到 `target_path`（可写副本），返回目标 Path。"""
    dest = Path(os.fspath(target_path))
    dest.parent.mkdir(parents=True, exist_ok=True)
    template_path = get_schema_template_path(schema_path=schema_path)
    shutil.copyfile(str(template_path), str(dest))
    return dest


def clone_memory_schema_conn(
    *,
    schema_path: Optional[Union[str, os.PathLike]] = None,
    timeout: float = 5.0,
    factory: Type[sqlite3.Connection] = sqlite3.Connection,
) -> sqlite3.Connection:
    """用 `sqlite3.Connection.backup()` 克隆进程级 `:memory:` 模板库，确保 `PRAGMA foreign_keys = ON` 与产品 UDF 就位。"""
    resolved = _resolve_schema_path(schema_path)
    key = (os.getpid(), resolved)
    dest = sqlite3.connect(":memory:", timeout=timeout, factory=factory, check_same_thread=False)
    try:
        with _LOCK:
            tpl = _MEM_TEMPLATES.get(key)
            if tpl is None:
                _ensure_cleanup_registered()
                tpl = _build_memory_template(resolved)
                _MEM_TEMPLATES[key] = tpl
            tpl.backup(dest)
        configure_connection(dest)
        return dest
    except BaseException:
        dest.close()
        raise


def cleanup_schema_templates() -> None:
    """关闭当前进程的内存模板连接并删除仓外磁盘模板目录。"""
    pid = os.getpid()
    with _LOCK:
        mem_keys = [k for k in _MEM_TEMPLATES if k[0] == pid]
        for key in mem_keys:
            conn = _MEM_TEMPLATES.pop(key)
            try:
                conn.close()
            except sqlite3.Error:
                pass
        disk_keys = [k for k in _DISK_TEMPLATES if k[0] == pid]
        for key in disk_keys:
            template_dir, template_path = _DISK_TEMPLATES.pop(key)
            try:
                if template_path.exists():
                    os.chmod(str(template_path), 0o644)
            except OSError:
                pass
            shutil.rmtree(str(template_dir), ignore_errors=True)
