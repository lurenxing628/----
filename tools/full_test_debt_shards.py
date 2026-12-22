from __future__ import annotations

import os
from typing import Literal

from tools.test_registry import iter_startup_regressions

ShardKind = Literal["serial", "parallel"]

SERIAL_EXACT_PATHS = frozenset(iter_startup_regressions())


def nodeid_file(nodeid: str) -> str:
    return str(nodeid or "").split("::", 1)[0].replace("\\", "/")


def classify_nodeid(nodeid: str) -> ShardKind:
    """只把明确独占进程启动态的启动回归文件标为 serial，避免通配误伤普通业务测试（如 report_file / export_file）。"""
    path = nodeid_file(nodeid)
    name = os.path.basename(path)
    if path in SERIAL_EXACT_PATHS:
        return "serial"
    if name.startswith("smoke_web_phase") or name.startswith("test_startup"):
        return "serial"
    return "parallel"
