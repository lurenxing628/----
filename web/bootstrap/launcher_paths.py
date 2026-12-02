from __future__ import annotations

import getpass
import os
import sys
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

from .launcher_observability import RUNTIME_ERROR_FILE, launcher_log_warning

RUNTIME_CONTRACT_VERSION = 1
RUNTIME_SHUTDOWN_PATH = "/system/runtime/shutdown"
RUNTIME_LOCK_FILE = "aps_runtime.lock"
RUNTIME_DB_LOCK_SUFFIX = ".lock"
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


def _compose_runtime_owner(user: str, domain: str) -> str:
    if domain and user and domain.lower() != user.lower():
        return f"{domain}\\{user}"
    return user or domain or "unknown"


def current_runtime_owner() -> str:
    user = str(os.environ.get("USERNAME") or "").strip()
    if not user:
        try:
            user = getpass.getuser().strip()
        except (ImportError, KeyError) as exc:
            launcher_log_warning(None, "读取当前用户失败，运行时 owner 将按 unknown 处理：%s", exc)
            user = ""
    domain = str(os.environ.get("USERDOMAIN") or os.environ.get("COMPUTERNAME") or "").strip()
    return _compose_runtime_owner(user, domain)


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


def resolve_prelaunch_log_dir(runtime_dir: str) -> str:
    return resolve_runtime_paths(runtime_dir).log_dir


def resolve_runtime_db_path(base_dir: str) -> str:
    """解析本次启动将要使用的数据库路径（APS_DB_PATH 优先，否则 shared-data root 下 db/aps.db）。

    合同：与 web/bootstrap/factory.py `_runtime_path_config` 共用 resolve_runtime_paths 同一实现——
    运行时锁的 db-scope 命名空间（B03）依赖这里的结果与 create_app 实际打开的库一致；
    两处共享唯一原语，消除"锁锚定 A、库锚定 B"的同库双开缺口
    （tests/app_runtime/test_runtime_db_scope_lock.py 以合同测试锁定同源性）。
    """
    return resolve_runtime_paths(base_dir).database_path


def db_scope_lock_path(db_path: str) -> str:
    """db-scope 排他锁路径：锚定被保护的 DB 文件本身（<db>.lock，如 aps.db.lock）。

    B03：壳锁（aps_runtime.lock）锚定日志目录，是 bat/stop 读取端的协商信号，
    APS_LOG_DIR 等 env 分叉时互不可见；同库双开的真互斥锁必须与 DB 绑定——
    同一 db 文件唯一锁路径，不同 db 的实例各自独立互不干扰。
    """
    return os.path.abspath(db_path) + RUNTIME_DB_LOCK_SUFFIX


def runtime_log_dir(runtime_dir: str) -> str:
    if is_portable_runtime(runtime_dir):
        return os.path.join(str(runtime_dir), "user-data", "logs")
    return os.path.join(str(runtime_dir), "logs")


def resolve_runtime_state_dir(runtime_dir: str, cfg_log_dir: Optional[str] = None) -> str:
    cfg_log_dir_s = str(cfg_log_dir).strip() if cfg_log_dir is not None else ""
    if cfg_log_dir_s:
        return os.path.abspath(cfg_log_dir_s)
    return os.path.abspath(runtime_log_dir(runtime_dir))


def resolve_runtime_state_dir_for_read(runtime_dir_or_state_dir: str) -> str:
    base = os.path.abspath(str(runtime_dir_or_state_dir))
    if is_portable_runtime(base):
        return runtime_log_dir(base)
    if os.path.basename(base).strip().lower() == "logs":
        return base
    direct_files = (
        "aps_host.txt",
        "aps_port.txt",
        "aps_db_path.txt",
        "aps_runtime.json",
        RUNTIME_LOCK_FILE,
        RUNTIME_LOCK_FILE + ".guard",
        RUNTIME_ERROR_FILE,
    )
    if any(os.path.lexists(os.path.join(base, name)) for name in direct_files):
        return base
    if getattr(sys, "frozen", False):
        return resolve_prelaunch_log_dir(base)
    return os.path.join(base, "logs")


def runtime_dir_from_state_dir(state_dir: str) -> str:
    state_dir_abs = os.path.abspath(state_dir)
    if os.path.basename(state_dir_abs).strip().lower() == "logs":
        parent_dir = os.path.dirname(state_dir_abs)
        portable_dir = os.path.dirname(parent_dir)
        if os.path.basename(parent_dir).lower() == "user-data" and is_portable_runtime(portable_dir):
            return portable_dir
        return parent_dir
    return state_dir_abs


def resolve_runtime_stop_context(runtime_dir_or_state_dir: str) -> Tuple[str, str]:
    raw_path = os.path.abspath(str(runtime_dir_or_state_dir))
    state_dir = resolve_runtime_state_dir_for_read(raw_path)
    if os.path.normcase(raw_path) == os.path.normcase(state_dir):
        runtime_dir = runtime_dir_from_state_dir(state_dir)
    else:
        runtime_dir = raw_path
    return runtime_dir, state_dir


def runtime_log_mirror_dir(runtime_dir: str, cfg_log_dir: Optional[str] = None) -> str:
    if getattr(sys, "frozen", False):
        return ""
    repo_log_dir = os.path.abspath(runtime_log_dir(runtime_dir))
    state_dir = resolve_runtime_state_dir(runtime_dir, cfg_log_dir)
    if os.path.normcase(repo_log_dir) == os.path.normcase(state_dir):
        return ""
    return repo_log_dir


def state_contract_paths(state_dir: str) -> Tuple[str, str, str, str]:
    return (
        os.path.join(state_dir, "aps_host.txt"),
        os.path.join(state_dir, "aps_port.txt"),
        os.path.join(state_dir, "aps_db_path.txt"),
        os.path.join(state_dir, "aps_runtime.json"),
    )


def runtime_lock_path(state_dir: str) -> str:
    return os.path.join(state_dir, RUNTIME_LOCK_FILE)


def launch_error_path(state_dir: str) -> str:
    return os.path.join(state_dir, RUNTIME_ERROR_FILE)


def state_dir_paths(state_dir: str) -> Dict[str, str]:
    """根据已定型的运行态目录返回状态文件的规范路径集合。"""

    host_path, port_path, db_path, contract_path = state_contract_paths(state_dir)
    return {
        "state_dir": state_dir,
        "host_path": host_path,
        "port_path": port_path,
        "db_path": db_path,
        "contract_path": contract_path,
        "lock_path": runtime_lock_path(state_dir),
        "error_path": launch_error_path(state_dir),
    }


def resolve_runtime_state_paths(runtime_dir_or_state_dir: str) -> Dict[str, str]:
    """返回运行态状态文件的规范路径集合。"""

    return state_dir_paths(resolve_runtime_state_dir_for_read(runtime_dir_or_state_dir))


def default_chrome_profile_dir(runtime_dir: str) -> str:
    if is_portable_runtime(runtime_dir):
        return os.path.abspath(os.path.join(runtime_dir, "user-data", "chrome109_profile"))
    return os.path.abspath(os.path.join(str(runtime_dir), "chrome109_profile"))
