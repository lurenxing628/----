"""Strict public read scopes; internal seek positions never belong in this model."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import NoReturn, Optional

from core.models.workbench_command import WorkbenchCommandRejected
from core.shared.local_datetime import LocalWindow
from core.shared.refs import is_ref

PLAN_READ_TTL_SECONDS = 900


def invalid_scope(message) -> NoReturn:
    raise WorkbenchCommandRejected("invalid_input", message, 400)


def plan_reference(value):
    if not is_ref(value):
        raise WorkbenchCommandRejected("entity_not_found", "所选计划已失效，请回到计划列表重新选择。", 404)
    return value


_LOCAL_TIME_PATTERN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{6})?")
_DEFAULT_FORMAT_MESSAGE = "时间格式不对，请按 2026-09-13T08:30:00 这样填写。"
_DEFAULT_NONEXISTENT_MESSAGE = "时间不存在，请核对日期和时分秒。"
_DEFAULT_MISSING_MESSAGE = "起止时间必须同时提供；不提供时读取该计划的完整真实范围。"
_DEFAULT_ORDER_MESSAGE = "时间范围必须起点早于终点。"


def parse_local_time(
    value: object,
    *,
    status: int = 400,
    format_message: str = _DEFAULT_FORMAT_MESSAGE,
    nonexistent_message: str = _DEFAULT_NONEXISTENT_MESSAGE,
) -> datetime:
    if type(value) is not str or _LOCAL_TIME_PATTERN.fullmatch(value) is None:
        raise WorkbenchCommandRejected("invalid_input", format_message, status)
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError("Noncanonical local time")
    except ValueError as exc:
        raise WorkbenchCommandRejected("invalid_input", nonexistent_message, status) from exc
    return parsed


def request_window(
    range_start: object,
    range_end: object,
    *,
    status: int = 400,
    missing_message: str = _DEFAULT_MISSING_MESSAGE,
    order_message: str = _DEFAULT_ORDER_MESSAGE,
    format_message: str = _DEFAULT_FORMAT_MESSAGE,
    nonexistent_message: str = _DEFAULT_NONEXISTENT_MESSAGE,
) -> Optional[LocalWindow]:
    """请求里成对给出的起止时间，准入成半开时间窗；都不给时为 None，读取该计划的完整真实范围。"""
    if (range_start is None) != (range_end is None):
        raise WorkbenchCommandRejected("invalid_input", missing_message, status)
    if range_start is None:
        return None
    start = parse_local_time(
        range_start,
        status=status,
        format_message=format_message,
        nonexistent_message=nonexistent_message,
    )
    end = parse_local_time(
        range_end,
        status=status,
        format_message=format_message,
        nonexistent_message=nonexistent_message,
    )
    if start >= end:
        raise WorkbenchCommandRejected("invalid_input", order_message, status)
    return LocalWindow(start, end, end_inclusive=False)


@dataclass(frozen=True)
class PlanCatalogScope:
    collection: str = "history"
    size: int = 20

    def __post_init__(self):
        if self.collection != "history":
            invalid_scope("计划列表只支持历史版本。")
        if type(self.size) is not int or not 1 <= self.size <= 50:
            invalid_scope("计划列表每页只能是 1 至 50 条。")

    def scope(self):
        return {"source": "production", "kind": "plan_catalog", "collection": self.collection, "size": self.size}


@dataclass(frozen=True)
class PlanReadScope:
    plan_ref: str
    range_start: Optional[str] = None
    range_end: Optional[str] = None
    # 准入时解析好的请求时间窗：读取条件、按窗筛选与日历投影都直接用它，不再二次解析字符串。
    window: Optional[LocalWindow] = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        plan_reference(self.plan_ref)
        object.__setattr__(self, "window", request_window(self.range_start, self.range_end))

    def scope(self):
        return {
            "source": "production",
            "kind": "plan_workspace",
            "plan_ref": self.plan_ref,
            "range_start": self.range_start,
            "range_end": self.range_end,
        }

    def time_scope(self, span):
        return {
            "range_start": self.range_start or span["start"],
            "range_end": self.range_end or span["end"],
            "selection": "overlap",
            "boundary": "half_open",
            "time_basis": "factory_local",
        }
