"""Stateless request parameter, clock, and source-stamp primitives for workbench routes."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Optional, Tuple

from flask import current_app

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench import messages
from web.runtime_host import wall_clock


def current_snapshot_time() -> datetime:
    """一次读或预览请求的“现在”：入口只取这一次，再显式交给服务和出口元数据。"""
    return wall_clock(current_app)().replace(microsecond=0)


def page_integer(
    value: str,
    *,
    max_digits: int = 6,
    message: str = "页码或每页数量填写不对，列表没有变化。请回到第 1 页重新查询。",
) -> int:
    if not value.isascii() or not value.isdigit() or len(value) > max_digits:
        raise WorkbenchCommandRejected("invalid_input", message, 400)
    number = int(value)
    if number < 1:
        raise WorkbenchCommandRejected("invalid_input", message, 400)
    return number


def format_source_stamp(
    revisions: Mapping[str, int],
    keys: Tuple[str, ...],
    *,
    material_day: Optional[str] = None,
) -> str:
    """紧凑定序明文版本戳：无日期维 '3,12,34'；含核料日 '2026-12-28|12,4,9'。"""
    joined = ",".join(str(revisions[key]) for key in keys)
    return joined if material_day is None else f"{material_day}|{joined}"


def parse_source_stamp(raw: Any, *, missing_message: str, missing_status: int = 400) -> str:
    """校验非空 ASCII 且 len <= 256；缺失抛 invalid_input(missing_status)，格式错抛 409 snapshot_stale。"""
    if raw is None or raw == "":
        raise WorkbenchCommandRejected("invalid_input", missing_message, missing_status)
    if type(raw) is not str or len(raw) > 256 or not raw.isascii():
        raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)
    return raw


def verify_source_stamp(
    revisions: Mapping[str, int],
    keys: Tuple[str, ...],
    provided: str,
    *,
    material_day: Optional[str] = None,
    stale_message: str = messages.STALE,
) -> str:
    """O(1) 比对当前源表修订（+核料日）；不符或键数错配立即抛 409 snapshot_stale。"""
    current = format_source_stamp(revisions, keys, material_day=material_day)
    if provided != current:
        raise WorkbenchCommandRejected("snapshot_stale", stale_message)
    return current


def parse_as_of(raw: Any) -> Tuple[datetime, str]:
    """严格解析 'YYYY-MM-DDTHH:MM:SS'（len==19 且 roundtrip 一致），错抛 400 invalid_input。"""
    if type(raw) is not str or len(raw) != 19:
        raise WorkbenchCommandRejected("invalid_input", "数据截至时间格式不正确，请刷新后重试。", 400)
    try:
        parsed = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        raise WorkbenchCommandRejected("invalid_input", "数据截至时间格式不正确，请刷新后重试。", 400) from None
    if parsed.strftime("%Y-%m-%dT%H:%M:%S") != raw:
        raise WorkbenchCommandRejected("invalid_input", "数据截至时间格式不正确，请刷新后重试。", 400)
    return parsed, raw
