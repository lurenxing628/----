"""运行目录下的数据、日志、备份与模板路径：便携包按随包标记落到 ``user-data``，源码运行按环境变量或运行根目录。

启动器、应用工厂与内核会话共用这一份规则；这里只依赖标准库，不碰 Flask。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

PORTABLE_MARKER_FILE = "aps-portable.txt"


@dataclass(frozen=True)
class RuntimePaths:
    data_root: str
    database_path: str
    log_dir: str
    backup_dir: str
    excel_template_dir: str


def is_portable_runtime(base_dir: str) -> bool:
    """随交付目录携带的标记优先于外部账户环境变量。"""
    return os.path.isfile(os.path.join(base_dir, PORTABLE_MARKER_FILE))


def _normalize_abs_dir(path: Optional[str]) -> str:
    raw = str(path or "").strip()
    if not raw:
        return ""
    return os.path.abspath(raw)


def resolve_runtime_paths(base_dir: str) -> RuntimePaths:
    """单次判定便携态与数据根目录，返回应用运行所需的一组一致路径。"""
    if is_portable_runtime(base_dir):
        data_root = os.path.abspath(os.path.join(base_dir, "user-data"))
        return RuntimePaths(
            data_root=data_root,
            database_path=os.path.join(data_root, "db", "aps.db"),
            log_dir=os.path.join(data_root, "logs"),
            backup_dir=os.path.join(data_root, "backups"),
            excel_template_dir=os.path.join(data_root, "templates_excel"),
        )
    data_root = _normalize_abs_dir(os.environ.get("APS_SHARED_DATA_ROOT")) or os.path.abspath(base_dir)
    explicit_db_path = os.environ.get("APS_DB_PATH")
    explicit_log_dir = _normalize_abs_dir(os.environ.get("APS_LOG_DIR"))
    return RuntimePaths(
        data_root=data_root,
        database_path=explicit_db_path or os.path.join(data_root, "db", "aps.db"),
        log_dir=explicit_log_dir or os.path.join(data_root, "logs"),
        backup_dir=os.environ.get("APS_BACKUP_DIR") or os.path.join(data_root, "backups"),
        excel_template_dir=os.environ.get("APS_EXCEL_TEMPLATE_DIR") or os.path.join(data_root, "templates_excel"),
    )
