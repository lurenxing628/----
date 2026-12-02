from __future__ import annotations

import ipaddress
import logging
import urllib.request
from typing import Any, List, Optional, Union

from .launcher_observability import launcher_log_warning

_LOCAL_HTTP_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def urlopen_local(url_or_request: Union[str, urllib.request.Request], *, timeout: float) -> Any:
    """直连本机回环 HTTP 端点，显式绕过系统代理，与 aps-launcher.ps1 ($request.Proxy = $null) 对齐。"""
    return _LOCAL_HTTP_OPENER.open(url_or_request, timeout=timeout)


def pick_bind_host(raw_host: Optional[str], *, logger: logging.Logger) -> str:
    host = (raw_host or "").strip() or "127.0.0.1"
    try:
        ip = ipaddress.ip_address(host)
        if ip.version != 4:
            raise ValueError("not ipv4")
    except ValueError as exc:
        launcher_log_warning(logger, "APS_HOST 非法或非 IPv4：%s，已回退到 127.0.0.1：%s", host, exc)
        host = "127.0.0.1"
    return host


def candidate_ports(preferred: int) -> List[int]:
    candidates: List[int] = []
    for p in [preferred, 5000, 5705, 5706, 5707, 5710, 5711, 5712, 5713, 5714, 5715]:
        if p > 0 and p not in candidates:
            candidates.append(p)
    return candidates
