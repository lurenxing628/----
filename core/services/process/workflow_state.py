"""Inline process confirmation projections, the hours rule and the stamp text the workflow settlement writes."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional


def project_part_workflow(part_row: Mapping[str, Any]) -> Dict[str, Any]:
    route_at = part_row["route_confirmed_at"]
    source_at = part_row["source_confirmed_at"]
    hours_at = part_row["hours_confirmed_at"]
    route_unlocked = bool(route_at)
    route_state = "confirmed" if route_at else "missing"
    source_state = "confirmed" if source_at else "unconfirmed" if route_unlocked else "locked"
    hours_state = "confirmed" if hours_at else "unconfirmed" if source_at else "locked"
    stage = (
        "ready"
        if hours_at
        else "hours"
        if source_at
        else "source"
        if route_unlocked
        else "route"
    )
    return {
        "stage": stage,
        "ready": stage == "ready",
        "route": {"state": route_state, "confirmed_at": route_at},
        "source": {"state": source_state, "confirmed_at": source_at},
        "hours": {"state": hours_state, "confirmed_at": hours_at},
    }


def project_operation_confirmation(op_row: Mapping[str, Any]) -> Dict[str, Any]:
    source_at = op_row["source_confirmed_at"]
    hours_at = op_row["hours_confirmed_at"]
    return {
        "source": {
            "state": "confirmed" if source_at else "unconfirmed",
            "confirmed_at": source_at,
        },
        "hours": {
            "state": "confirmed" if hours_at else "unconfirmed",
            "confirmed_at": hours_at,
        },
    }


def valid_hours(op: Mapping[str, Any], group: Optional[Mapping[str, Any]]) -> bool:
    if op["source"] == "internal":
        return op["setup_hours"] is not None and op["unit_hours"] is not None
    # ExternalGroups 的 CHECK 保证 merge_mode='merged' 时 total_days 非空；逐序周期有值即可用。
    if group and group["merge_mode"] == "merged":
        return True
    return op["ext_days"] is not None


def confirmation_stamp(now: datetime) -> str:
    """工艺确认章的存储文本：应用墙钟给出的工厂本地时刻换算成 UTC，精确到微秒，以 ``Z`` 结尾。

    写入命令在真正落库时从应用墙钟取一次时间交给结算器，同一次结算盖上的每一枚章共用这个结果。
    """
    return now.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
