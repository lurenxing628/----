from __future__ import annotations

import urllib.request
from typing import Any, Union

_LOCAL_HTTP_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def urlopen_local(url_or_request: Union[str, urllib.request.Request], *, timeout: float) -> Any:
    """直连本机回环 HTTP 端点，显式绕过系统代理，与 aps-launcher.ps1 ($request.Proxy = $null) 对齐。"""
    return _LOCAL_HTTP_OPENER.open(url_or_request, timeout=timeout)
