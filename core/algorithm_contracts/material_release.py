"""Optional per-operation material, execution and fixed-topology time bounds."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional, cast

from .types import OpForScheduleAlgo


def released_start(op: OpForScheduleAlgo, earliest: datetime) -> datetime:
    """``material_ready_date`` is the release day's midnight, ``execution_release_at`` is a paused operation's
    earliest reschedule moment, and ``fixed_release_at`` is the latest effective finish of fixed predecessors."""
    result = earliest
    if op.material_ready_date is not None and op.material_ready_date > result:
        result = op.material_ready_date
    if op.execution_release_at is not None and op.execution_release_at > result:
        result = op.execution_release_at
    if op.fixed_release_at is not None and op.fixed_release_at > result:
        result = op.fixed_release_at
    return result


SCHEDULE_WINDOW_EXCEEDED = "schedule_window_exceeded"
FIXED_SUCCESSOR_DEADLINE_EXCEEDED = "fixed_successor_deadline_exceeded"


def bound_violation_code(
    start_time: datetime,
    end_time: datetime,
    *,
    end_dt_exclusive: Optional[datetime],
    finish_by: Optional[datetime],
) -> Optional[str]:
    """统一半开排产区间 ``[W_start, end_dt_exclusive)`` 与固定后道闭截止 ``finish_by`` 的唯一越界判定。

    - 对未按窗口裁剪的最早槽 ``(start_time, end_time)``：只要 ``finish_by is not None and end_time > finish_by``，
      证明扩窗也绝无可能赶上固定后道，直接独立归因 ``fixed_successor_deadline_exceeded``；
    - 否则正时长工序允许恰在 ``end_dt_exclusive`` 完工（仅 ``end_time > end_dt_exclusive`` 判超窗），
      起点或零工时点满足 ``start_time >= end_dt_exclusive`` 判超窗，报 ``schedule_window_exceeded``。
    """
    if finish_by is not None and end_time > finish_by:
        return FIXED_SUCCESSOR_DEADLINE_EXCEEDED
    if end_dt_exclusive is not None and (start_time >= end_dt_exclusive or end_time > end_dt_exclusive):
        return SCHEDULE_WINDOW_EXCEEDED
    return None


def end_exceeds_bounds(
    start_time: datetime,
    end_time: datetime,
    *,
    end_dt_exclusive: Optional[datetime],
    finish_by: Optional[datetime],
) -> bool:
    """区间是否超出排产半开截止或固定后道拓扑上限。"""
    return (
        bound_violation_code(
            start_time, end_time, end_dt_exclusive=end_dt_exclusive, finish_by=finish_by
        )
        is not None
    )


def window_deadline_label(
    code: str,
    *,
    end_dt_exclusive: Optional[datetime],
    finish_by: Optional[datetime],
) -> str:
    """按 ``bound_violation_code`` 返回的越界原因码生成对应截止标签。"""
    if code == FIXED_SUCCESSOR_DEADLINE_EXCEEDED:
        return cast(datetime, finish_by).strftime("%Y-%m-%d %H:%M")
    return (cast(datetime, end_dt_exclusive) - timedelta(seconds=1)).strftime("%Y-%m-%d")
