from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, Optional

from .launcher_network import urlopen_local
from .launcher_observability import launcher_log_warning


@dataclass(frozen=True)
class HealthProbeResult:
    ok: bool
    payload: Optional[Dict[str, Any]] = None


def probe_runtime_health_result(base_url: str, timeout_s: float, *, log_failures: bool = False) -> HealthProbeResult:
    url = base_url.rstrip("/") + "/system/health"
    req = urllib.request.Request(url, method="GET")
    try:
        with urlopen_local(req, timeout=timeout_s) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (OSError, TypeError, ValueError) as exc:
        if log_failures:
            launcher_log_warning(None, "运行时健康探测失败：url=%s error=%s", url, exc)
        return HealthProbeResult(False)
    if not isinstance(payload, dict):
        if log_failures:
            launcher_log_warning(
                None, "运行时健康响应版本非法：url=%s error=%s", url, f"expected object, got {type(payload).__name__}"
            )
        return HealthProbeResult(False, None)
    contract_version = payload.get("contract_version")
    if type(contract_version) is not int:
        if log_failures:
            launcher_log_warning(
                None,
                "运行时健康响应版本非法：url=%s error=%s",
                url,
                f"expected int, got {type(contract_version).__name__}",
            )
        return HealthProbeResult(False, payload)
    ok = payload.get("app") == "aps" and payload.get("status") == "ok" and contract_version == 1
    if not ok and log_failures:
        launcher_log_warning(None, "运行时健康响应不匹配：url=%s payload=%s", url, payload)
    return HealthProbeResult(ok, payload)
