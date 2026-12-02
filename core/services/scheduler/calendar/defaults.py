"""Factory defaults shared by live calendars, forms and archived projections."""

from typing import Any, Mapping, Sequence

from core.errors import ValidationError


def validate_default_periods(periods: Sequence[Mapping[str, Any]]) -> None:
    if not periods:
        raise ValidationError("默认工作时间至少需要一个工作时段，请重新维护。", field="periods")
