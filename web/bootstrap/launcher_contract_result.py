from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from core.infrastructure.safe_files import read_fixed_json
from core.shared.strict_parse import PORT_MAX, WIN32_DWORD_MAX, parse_bounded_positive_int

from .launcher_observability import write_launch_error
from .launcher_paths import RUNTIME_CONTRACT_VERSION, resolve_runtime_state_dir_for_read

CONTRACT_STATUS_MISSING = "missing"
CONTRACT_STATUS_VALID = "valid"
CONTRACT_STATUS_INVALID = "invalid"
CONTRACT_STATUS_UNREADABLE = "unreadable"
CONTRACT_PUBLIC_LAUNCH_ERROR = "应用启动时遇到问题，请把 launcher.log 发给维护人员排查。"


@dataclass(frozen=True)
class RuntimeContractReadResult:
    status: str
    payload: Optional[Dict[str, Any]]
    path: str
    state_dir: str
    reason: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status == CONTRACT_STATUS_VALID


def runtime_contract_path(state_dir: str) -> str:
    return os.path.join(str(state_dir), "aps_runtime.json")


def read_runtime_contract_result_from_state_dir(state_dir: str) -> RuntimeContractReadResult:
    contract_path = runtime_contract_path(state_dir)
    try:
        payload = read_fixed_json(contract_path)
    except FileNotFoundError:
        return RuntimeContractReadResult(
            status=CONTRACT_STATUS_MISSING,
            payload=None,
            path=contract_path,
            state_dir=state_dir,
            reason="contract_missing",
        )
    except (OSError, TypeError, ValueError) as exc:
        write_launch_error(
            None,
            "读取运行时契约失败，已按不可读契约处理：path=%s error=%s",
            contract_path,
            exc,
            state_dir=state_dir,
            public_message=CONTRACT_PUBLIC_LAUNCH_ERROR,
        )
        return RuntimeContractReadResult(
            status=CONTRACT_STATUS_UNREADABLE,
            payload=None,
            path=contract_path,
            state_dir=state_dir,
            reason="contract_unreadable",
            error=str(exc),
        )
    normalized, reason, error = _normalize_runtime_contract_payload(payload)
    if normalized is None:
        write_launch_error(
            None,
            "运行时契约无效：path=%s reason=%s error=%s",
            contract_path,
            reason,
            error,
            state_dir=state_dir,
            public_message=CONTRACT_PUBLIC_LAUNCH_ERROR,
        )
        return RuntimeContractReadResult(
            status=CONTRACT_STATUS_INVALID,
            payload=None,
            path=contract_path,
            state_dir=state_dir,
            reason=reason or "contract_invalid",
            error=error,
        )
    return RuntimeContractReadResult(
        status=CONTRACT_STATUS_VALID,
        payload=normalized,
        path=contract_path,
        state_dir=state_dir,
    )


def read_runtime_contract_result(runtime_dir: str) -> RuntimeContractReadResult:
    return read_runtime_contract_result_from_state_dir(resolve_runtime_state_dir_for_read(runtime_dir))


def _normalize_runtime_contract_payload(payload: Any) -> Tuple[Optional[Dict[str, Any]], str, str]:
    if not isinstance(payload, dict):
        return None, "contract_not_object", ""
    normalized = payload
    raw_version = normalized.get("contract_version")
    if type(raw_version) is not int:
        return None, "invalid_contract_version", f"expected int, got {type(raw_version).__name__}"
    if raw_version != RUNTIME_CONTRACT_VERSION:
        return None, "contract_version_mismatch", f"expected={RUNTIME_CONTRACT_VERSION} actual={raw_version}"
    for key, limit in (("pid", WIN32_DWORD_MAX), ("port", PORT_MAX)):
        if parse_bounded_positive_int(normalized.get(key), max_value=limit, allow_str=False) is None:
            return None, f"invalid_{key}", f"expected int in 1..{limit}"
    for key in ("host", "instance_id", "shutdown_token", "exe_path", "runtime_dir", "chrome_profile_dir"):
        value = str(normalized.get(key) or "").strip()
        if not value:
            return None, f"missing_{key}", ""
        normalized[key] = value
    return normalized, "", ""
