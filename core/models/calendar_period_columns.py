"""One date per spreadsheet row, with separate readable columns per work period."""

from typing import Any, Mapping, Optional, Tuple

from core.errors import ValidationError

from .calendar_periods import MAX_WORK_PERIODS, PeriodFacts, admit_clocked_periods

PERIOD_COLUMNS = ("period_count",) + tuple(
    f"period_{index}_{field}" for index in range(2, MAX_WORK_PERIODS + 1) for field in ("start", "end", "day")
)
PERIOD_CLOCKS = tuple(key for key in PERIOD_COLUMNS if key.endswith(("_start", "_end")))
PERIOD_DAYS = tuple(key for key in PERIOD_COLUMNS if key.endswith("_day"))


def period_column_label(key):
    if key == "period_count":
        return "工作时段数"
    _, index, field = key.split("_")
    return "第" + index + "段" + {"start": "开始", "end": "结束", "day": "开始日期"}[field]


def _resolved_clock(values: Mapping[str, Any], key: str, clock_minutes: Mapping[str, int]) -> Tuple[str, int]:
    if key not in values:
        raise ValidationError("工作时段请填写小时和分钟，例如 08:00。", field=key)
    return values[key], clock_minutes[key]


def admit_period_columns(values: Mapping[str, Any], clock_minutes: Mapping[str, int]) -> Optional[PeriodFacts]:
    """Single-shift start/end or explicit period_count columns produce one PeriodFacts (or None when omitted).

    时段本身不合规时报领域的中立字段 ``periods``，由文件服务按这一行实际填的列映射一次。
    """
    if set(values) & set(PERIOD_COLUMNS):
        count_text = str(values.get("period_count", ""))
        stripped = count_text.lstrip("0") or "0"
        if (
            not count_text.isascii()
            or not count_text.isdigit()
            or len(stripped) > len(str(MAX_WORK_PERIODS))
            or int(stripped) > MAX_WORK_PERIODS
        ):
            raise ValidationError(
                f"分段时间须同时填写工作时段数（0 至 {MAX_WORK_PERIODS}）；0 表示没有工作时段。", field="period_count"
            )
        count, slots = int(stripped), []
        for index in range(1, MAX_WORK_PERIODS + 1):
            start, end, day = (
                ("shift_start", "shift_end", None)
                if index == 1
                else (f"period_{index}_start", f"period_{index}_end", f"period_{index}_day")
            )
            if index <= count:
                is_next_day = bool(day and values.get(day) == "次日")
                start_text, start_min = _resolved_clock(values, start, clock_minutes)
                end_text, end_min = _resolved_clock(values, end, clock_minutes)
                slots.append((start_text, end_text, start_min, end_min, int(is_next_day)))
            elif any(key in values for key in (start, end, day) if key):
                raise ValidationError("填写的分段时间超过工作时段数，请核对。", field="period_count")
        return admit_clocked_periods(slots)
    if "shift_start" in values or "shift_end" in values:
        if "shift_start" not in values:
            raise ValidationError("班次开始必须填写。", field="shift_start")
        if "shift_end" not in values:
            raise ValidationError("班次结束必须填写。", field="shift_end")
        return admit_clocked_periods(
            [(values["shift_start"], values["shift_end"], clock_minutes["shift_start"], clock_minutes["shift_end"], 0)]
        )
    return None


def export_period_columns(periods):
    result = dict.fromkeys(PERIOD_COLUMNS, "")
    result["period_count"] = str(len(periods))
    result["shift_start"] = periods[0]["start"] if periods else ""
    result["shift_end"] = periods[0]["end"] if periods else ""
    for index, period in enumerate(periods[1:], 2):
        result.update(
            {
                f"period_{index}_start": period["start"],
                f"period_{index}_end": period["end"],
                f"period_{index}_day": "次日" if period["day_offset"] else "当天",
            }
        )
    return result
