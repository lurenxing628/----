from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple, cast

from .launcher_lock_result import LOCK_STATUS_MISSING, read_runtime_lock_result_from_path
from .launcher_paths import db_scope_lock_path
from .launcher_runtime_lock import lock_process_identity_fields, release_runtime_lock
from .launcher_stop_state import RuntimeStopStatus


def _read_initial_database_lock(
    sources: List[Dict[str, Any]], database: str
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    result = read_runtime_lock_result_from_path(db_scope_lock_path(database))
    if result.status == LOCK_STATUS_MISSING:
        return None, None
    if not result.ok:
        return None, result.reason
    payload = cast(Dict[str, Any], result.payload)
    target = lock_process_identity_fields(payload)
    if any(lock_process_identity_fields(source) != target for source in sources):
        return None, "database_lock_ownership_changed"
    return payload, None


def read_initial_runtime_claims(status: RuntimeStopStatus) -> Dict[str, Any]:
    """停止前读一次原始归属；数据库锁只在这里按 database 读取，释放时按它记录的锁路径复用。"""
    sources = [item for item in (status.lock, status.contract) if item is not None]
    database = next((item["db_path"] for item in sources if item.get("db_path")), "")
    expected_database_lock, db_lock_error = (
        _read_initial_database_lock(sources, database) if database else (None, None)
    )
    return {
        "expected_lock": status.lock,
        "expected_contract": status.contract,
        # 没有可核对的数据库锁时为 None，只释放壳锁。
        "expected_database_lock": expected_database_lock,
        "db_lock_error": db_lock_error,
    }


def release_initial_runtime_locks(
    state_dir: str, expected_lock: Optional[Dict[str, Any]], expected_database_lock: Optional[Dict[str, Any]]
) -> bool:
    if expected_database_lock is None:
        return expected_lock is None or release_runtime_lock(state_dir, expected_payload=expected_lock)
    # 附加数据库锁时另建 claim，停止前读到的壳锁 payload 保持原样。
    shell_claim: Dict[str, Any] = {} if expected_lock is None else expected_lock
    return release_runtime_lock(state_dir, expected_payload={**shell_claim, "db_lock": expected_database_lock})
