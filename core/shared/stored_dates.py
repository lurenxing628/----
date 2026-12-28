"""Strict rules for stored factory-local calendar days and ISO timestamps."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Optional, cast

from core.errors import ValidationError

if TYPE_CHECKING:
    from core.models.exact_qty import ExactQty

_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_OPTIONAL_ISO_DATETIME_RE = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2})(?:([T ])((?:[01][0-9]|2[0-3]):[0-5][0-9])(?::([0-5][0-9])(?:\.([0-9]{1,6}))?)?)?\Z"
)
_LOCAL_DT_PATTERNS = {
    (False, False): re.compile(
        r"([0-9]{4}-[0-9]{2}-[0-9]{2}T(?:[01][0-9]|2[0-3]):[0-5][0-9]):([0-5][0-9])(?:\.([0-9]{1,6}))?\Z"
    ),
    (True, False): re.compile(
        r"([0-9]{4}-[0-9]{2}-[0-9]{2}[T ](?:[01][0-9]|2[0-3]):[0-5][0-9]):([0-5][0-9])(?:\.([0-9]{1,6}))?\Z"
    ),
    (False, True): re.compile(
        r"([0-9]{4}-[0-9]{2}-[0-9]{2}T(?:[01][0-9]|2[0-3]):[0-5][0-9])(?::([0-5][0-9])(?:\.([0-9]{1,6}))?)?\Z"
    ),
    (True, True): re.compile(
        r"([0-9]{4}-[0-9]{2}-[0-9]{2}[T ](?:[01][0-9]|2[0-3]):[0-5][0-9])(?::([0-5][0-9])(?:\.([0-9]{1,6}))?)?\Z"
    ),
}


def stored_day(text: object) -> Optional[date]:
    """The day a stored ``YYYY-MM-DD`` text names exactly, or None for any other value or spelling.

    The shape is matched here rather than left to ``date.fromisoformat``, whose accepted forms widen on
    newer Pythons (``20260520``, ``2026-W21-3``); unpadded, slashed and impossible dates all fall to None.
    """
    if type(text) is not str or _DAY.match(text) is None:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def require_optional_date(value: Any, *, field: str) -> Optional[date]:
    """可空存储日期 ``field`` 的日子：None 仍是 None，其余按 ``stored_day`` 读不出即拒绝。"""
    if value is None:
        return None
    parsed = stored_day(value)
    if parsed is None:
        raise ValidationError(f"“{field}”格式不合法（期望：YYYY-MM-DD）", field=field)
    return parsed


def require_optional_datetime(value: Any, *, field: str) -> Optional[datetime]:
    """可空存储时刻 ``field``：None 仍是 None，存储文本只认补零的 ``YYYY-MM-DD`` 或 ISO 本地日期时间，其余拒绝。"""
    if value is None:
        return None
    matched = _OPTIONAL_ISO_DATETIME_RE.match(value) if type(value) is str else None
    if matched is not None:
        day, _sep, hm, sec, frac = matched.groups()
        iso = f"{day}T{hm or '00:00'}:{sec or '00'}"
        if frac is not None:
            iso = f"{iso}.{frac.ljust(6, '0')}"
        try:
            return datetime.fromisoformat(iso)
        except ValueError as exc:
            raise ValidationError(
                f"“{field}”格式不合法（期望：YYYY-MM-DD 或 ISO 本地日期时间）",
                field=field,
            ) from exc
    raise ValidationError(f"“{field}”格式不合法（期望：YYYY-MM-DD 或 ISO 本地日期时间）", field=field)


def stored_date(value: object) -> Optional[str]:
    """The stored text itself when it is a valid ``YYYY-MM-DD`` day (``stored_day``), else None."""
    return cast(str, value) if stored_day(value) is not None else None


def accumulate_arrival_day(
    current: Optional[ExactQty], raw_date: object, qty: ExactQty, day: str
) -> Optional[ExactQty]:
    """Accumulate one arrival row's ``<= day`` quantity onto ``current``; an invalid date poisons the total to ``None``."""
    if current is None or stored_day(raw_date) is None:
        return None
    return current + qty if cast(str, raw_date) <= day else current


def stored_local_iso_datetime(
    text: object,
    *,
    allow_space: bool = False,
    allow_minutes_only: bool = False,
) -> Optional[datetime]:
    """Parse a zero-padded factory-local ISO datetime consistently across Python 3.8..3.14."""
    if type(text) is not str:
        return None
    match = _LOCAL_DT_PATTERNS[bool(allow_space), bool(allow_minutes_only)].match(text)
    if match is None:
        return None
    head, sec, frac = match.groups()
    normalized = f"{head}:{sec}.{frac.ljust(6, '0')}" if frac is not None and len(frac) < 6 else text
    try:
        return datetime.fromisoformat(normalized)
    except ValueError:
        return None
