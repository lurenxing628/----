"""运行目录下的数据、日志、备份与浏览器配置路径：显式数据根优先，其次便携包 ``user-data``，再次源码环境变量。

启动器、应用工厂与内核会话共用这一份规则；这里只依赖标准库，不碰 Flask。"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import Optional, Sequence

PORTABLE_MARKER_FILE = "aps-portable.txt"
_ACTIVE_DATA_ROOT: Optional[str] = None


@dataclass(frozen=True)
class RuntimePaths:
    data_root: str
    database_path: str
    log_dir: str
    backup_dir: str
    chrome_profile_dir: str


def is_portable_runtime(base_dir: str) -> bool:
    """随交付目录携带的标记优先于外部账户环境变量。"""
    return os.path.isfile(os.path.join(base_dir, PORTABLE_MARKER_FILE))


def _normalize_abs_dir(path: Optional[str]) -> str:
    raw = str(path or "").strip()
    if not raw:
        return ""
    return os.path.abspath(raw)


def extract_cli_data_root(argv: Optional[Sequence[str]]) -> str:
    """在不导入 Flask 或 argparse 的前提下，提前从原始 CLI 参数提取 --data-root。"""
    tokens = sys.argv[1:] if argv is None else list(argv)
    found = ""
    idx = 0
    total = len(tokens)
    while idx < total:
        token = str(tokens[idx])
        if token == "--":
            break
        if token == "--data-root":
            if idx + 1 >= total:
                return ""
            candidate = str(tokens[idx + 1]).strip()
            found = _normalize_abs_dir(candidate) if candidate and not candidate.startswith("-") else ""
            idx += 2
            continue
        if token.startswith("--data-root="):
            found = _normalize_abs_dir(token[len("--data-root=") :])
        idx += 1
    return found


def set_active_data_root(data_root: Optional[str]) -> None:
    """设置或清空当前进程激活的数据根目录（供 CLI 启动与测试隔离重置）。"""
    global _ACTIVE_DATA_ROOT
    normalized = _normalize_abs_dir(data_root)
    _ACTIVE_DATA_ROOT = normalized or None


def _paths_under_data_root(data_root: str) -> RuntimePaths:
    return RuntimePaths(
        data_root=data_root,
        database_path=os.path.join(data_root, "db", "aps.db"),
        log_dir=os.path.join(data_root, "logs"),
        backup_dir=os.path.join(data_root, "backups"),
        chrome_profile_dir=os.path.join(data_root, "chrome109_profile"),
    )


def resolve_runtime_paths(base_dir: str, *, data_root: Optional[str] = None) -> RuntimePaths:
    """三层严格优先级解析运行路径：显式/激活数据根 → 便携默认 user-data → 源码开发/测试 env。"""
    explicit_root = _normalize_abs_dir(data_root) or _ACTIVE_DATA_ROOT
    if explicit_root:
        return _paths_under_data_root(explicit_root)
    if is_portable_runtime(base_dir):
        return _paths_under_data_root(os.path.abspath(os.path.join(base_dir, "user-data")))
    resolved_root = _normalize_abs_dir(os.environ.get("APS_SHARED_DATA_ROOT")) or os.path.abspath(base_dir)
    explicit_db_path = os.environ.get("APS_DB_PATH")
    explicit_log_dir = _normalize_abs_dir(os.environ.get("APS_LOG_DIR"))
    return RuntimePaths(
        data_root=resolved_root,
        database_path=explicit_db_path or os.path.join(resolved_root, "db", "aps.db"),
        log_dir=explicit_log_dir or os.path.join(resolved_root, "logs"),
        backup_dir=os.environ.get("APS_BACKUP_DIR") or os.path.join(resolved_root, "backups"),
        chrome_profile_dir=os.path.join(resolved_root, "chrome109_profile"),
    )
