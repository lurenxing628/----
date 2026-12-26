"""Factory wall-clock presentation; unknown values are not zero measurements."""

from datetime import datetime
from fractions import Fraction
from typing import Any, Dict, Optional, Tuple, Union

from core.shared.local_datetime import datetime_to_us, parse_local_datetime

MINUTE_US = 60_000_000
LATE_TOLERANCE_US = 10 * MINUTE_US
HOUR_US = 60 * MINUTE_US
DAY_US = 24 * HOUR_US


def local_dt(value) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo is None else None
    parsed = parse_local_datetime(value)
    if parsed is None or parsed.tzinfo is not None:
        return None
    return parsed


def delta_us_between(planned_dt: Optional[datetime], actual_dt: Optional[datetime]) -> Optional[int]:
    """两个本地时刻的精确整数微秒差（``actual - planned``），任一缺失返回 None。"""
    if planned_dt is None or actual_dt is None:
        return None
    return datetime_to_us(actual_dt) - datetime_to_us(planned_dt)


def delta_us(planned, actual) -> Optional[int]:
    if planned is None or actual is None:
        return None
    return delta_us_between(local_dt(planned), local_dt(actual))


def rounded_minutes(value_us: Union[int, Fraction]) -> float:
    """精确微秒（或微秒均值有理数）仅在公开展示出口按有理数舍入一次为两位小数分钟。"""
    return float(round(Fraction(value_us, MINUTE_US), 2))


def execution_deviation_with_raw(
    planned_end_us: int,
    confirmed_finish_us: Optional[int],
    execution_state: str,
    as_of_us: int,
    as_of_iso: str,
) -> Tuple[Dict[str, Any], Optional[int], Optional[int]]:
    """按原始微秒差判定晚完工与超期未结（严格 ``> 600`` 秒），公开字典仅在展示出口保留两位小数分钟；
    同时返回原始 ``(finish_us, elapsed_us)`` 供内部排序、分桶与聚合使用。"""
    complete = execution_state == "complete"
    due = planned_end_us <= as_of_us
    finish_us = None if not complete or confirmed_finish_us is None else confirmed_finish_us - planned_end_us
    elapsed_us = as_of_us - planned_end_us if due and not complete else None
    public = {
        "state": "available",
        "as_of": as_of_iso,
        "finish_deviation_minutes": None if finish_us is None else rounded_minutes(finish_us),
        "elapsed_since_planned_minutes": None if elapsed_us is None else rounded_minutes(elapsed_us),
        "due": due,
        "complete": complete,
        "unclosed": due and not complete,
        "late_open": elapsed_us is not None and elapsed_us > LATE_TOLERANCE_US,
        "finish_late": finish_us is not None and finish_us > LATE_TOLERANCE_US,
    }
    return public, finish_us, elapsed_us
