"""Factory-local schedule instants with lossless microsecond storage."""

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import cached_property
from typing import Any, Mapping, Optional, Tuple

_EPOCH = datetime(1970, 1, 1)
_FORMATS = ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d")
# 库里绝大多数时间都是这种标准写法；整串吻合时 fromisoformat 与上面的 strptime 结果相同，
# 却快一个数量级（整份计划读取要解析十几万次）。其余写法、以及 fromisoformat 不收的小数位数仍走 strptime。
_CANONICAL = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2} (?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](?:\.[0-9]{1,6})?")


def _canonical(text: str) -> Optional[datetime]:
    if _CANONICAL.fullmatch(text) is None:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None  # 例如 2 月 30 日：交给 strptime 按原口径判定


def parse_local_datetime(value: Any) -> Optional[datetime]:
    """Keep legacy local formats; never coerce timezone or excess precision."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is None else None
    text = str(value).strip().replace("/", "-").replace("T", " ").replace("：", ":")
    parsed = _canonical(text)
    if parsed is not None:
        return parsed
    formats = _FORMATS if "." in text else _FORMATS[1:]
    for fmt in formats:
        try:
            return datetime.strptime(text, fmt)
        except (ValueError, TypeError):
            continue
    return None


def format_local_datetime(value: datetime) -> str:
    """Preserve old whole-second strings and all six digits when needed."""
    if value.tzinfo is not None:
        raise ValueError("Expected factory-local datetime")
    return value.isoformat(sep=" ")


def datetime_to_us(dt: datetime) -> int:
    delta = dt - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def us_to_datetime(us: int) -> datetime:
    return _EPOCH + timedelta(microseconds=us)


@dataclass(frozen=True)
class LocalWindow:
    """工厂当地时间的一段时间窗：两个已解析好的端点。请求给出的时间窗是半开窗 [start, end)；计划跨度止于一个点事件时
    终点本身也在跨度内，``end_inclusive`` 为真。"""

    start: datetime
    end: datetime
    end_inclusive: bool

    @cached_property
    def bounds_us(self) -> Tuple[int, int]:
        """两个端点的微秒值：仓储按它下推读取条件，已读行按它就地比较；同一个时间窗只算一次。"""
        return datetime_to_us(self.start), datetime_to_us(self.end)

    @property
    def last_date(self) -> date:
        """范围最后一刻所在的日期；计划跨度止于点事件时含终点那一天。"""
        return self.end.date() if self.end_inclusive else (self.end - timedelta(microseconds=1)).date()


def plan_finish_bounds_us(start: date, end: date) -> Tuple[int, int]:
    """工厂当地计划完工日范围（含起止两天）的闭区间微秒上下界；起止日是准入时已解析好的日期。"""
    return (
        datetime_to_us(datetime(start.year, start.month, start.day)),
        datetime_to_us(datetime(end.year, end.month, end.day, 23, 59, 59, 999999)),
    )


def row_interval(row: Mapping[str, Any]) -> Tuple[datetime, datetime]:
    """A stored row's own ``start_us``/``end_us`` as local datetimes; a point event's two are equal."""
    return us_to_datetime(row["start_us"]), us_to_datetime(row["end_us"])


def format_local_iso(dt: datetime) -> str:
    """A factory-local instant as ISO text: whole seconds, or all six digits when it has microseconds."""
    return dt.isoformat(timespec="microseconds" if dt.microsecond else "seconds")


def us_to_iso(us: int) -> str:
    return format_local_iso(us_to_datetime(us))
