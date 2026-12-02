from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

from .launcher_contract_result import CONTRACT_STATUS_INVALID, CONTRACT_STATUS_UNREADABLE


@dataclass(frozen=True)
class RuntimeStopStatus:
    """停止命令读到的一次运行时状态：判定是否已停、发关闭请求、读取初始归属与写失败日志只用这些字段。"""

    runtime_dir: str
    state_dir: str
    contract: Optional[Dict[str, Any]]
    contract_status: str
    lock: Optional[Dict[str, Any]]
    host: str
    port: int
    endpoint_up: bool
    pid: int
    pid_exists: Optional[bool]
    pid_match: Optional[bool]
    lock_active: bool
    state: str


def _contract_pid_mismatch(contract: Optional[Dict[str, Any]], identity: Dict[str, Any]) -> bool:
    return contract is not None and (identity["pid_exists"] is False or identity["pid_match"] is False)


def _contract_pid_requires_mixed(contract: Optional[Dict[str, Any]], identity: Dict[str, Any]) -> bool:
    if contract is None:
        return False
    if identity["pid_exists"] is None:
        return True
    return identity["pid_exists"] and identity["pid_match"] is not False


def runtime_state_name(
    *,
    endpoint_up: bool,
    contract: Optional[Dict[str, Any]],
    contract_status: str,
    identity: Dict[str, Any],
    lock_active: bool,
    has_artifacts: bool,
    endpoint_uncertain: bool,
) -> str:
    if contract_status in (CONTRACT_STATUS_INVALID, CONTRACT_STATUS_UNREADABLE):
        if endpoint_up or lock_active:
            return "mixed"
        if has_artifacts:
            return "blocked_contract"
    if endpoint_uncertain and has_artifacts:
        return "mixed" if endpoint_up else "blocked_endpoint"
    if endpoint_up:
        return "mixed" if _contract_pid_mismatch(contract, identity) else "active"
    if _contract_pid_requires_mixed(contract, identity):
        return "mixed"
    if lock_active:
        return "mixed"
    if has_artifacts:
        return "stale"
    return "absent"


def runtime_stop_is_complete(status: RuntimeStopStatus) -> bool:
    return status.state in ("absent", "stale")
