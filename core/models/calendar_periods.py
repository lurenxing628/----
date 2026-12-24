"""Structured work periods. Clock text is only a label; offsets own night shifts.

本模块是工作时段与休息日规则的领域实现，报错只用中立字段名（periods / allowNormal / allowUrgent）；
工作台表单、默认工作时间接口、班次档、日历文件各自把它映射到自己的路径，各只映射一次。
"""

import json
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from core.errors import ValidationError
from core.models.content import StoredJsonCorrupt, read_stored_json
from core.shared.key_sets import keys_conform

MAX_WORK_PERIODS = 8
DEFAULT_WORK_PERIODS = [
    {"start": "08:30", "end": "11:50", "day_offset": 0},
    {"start": "13:30", "end": "17:30", "day_offset": 0},
]

_CLOCK_RE = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]\Z")


@dataclass(frozen=True)
class PeriodFacts:
    """不可变工作时段定型事实：只读时段元组、整数分钟半开区间、总分钟数与存储文本。"""

    periods: Tuple[Mapping[str, Any], ...]
    offsets: Tuple[Tuple[int, int], ...]
    work_minutes: int
    periods_json: str

    @property
    def hours(self) -> float:
        return self.work_minutes / 60

    def period_dicts(self) -> List[Dict[str, Any]]:
        return [dict(item) for item in self.periods]


_EMPTY_PERIOD_FACTS = PeriodFacts((), (), 0, "[]")


def empty_period_facts() -> PeriodFacts:
    return _EMPTY_PERIOD_FACTS


def parse_clock(value: Any) -> Tuple[str, int]:
    if not isinstance(value, str) or not _CLOCK_RE.fullmatch(value):
        raise ValidationError("工作时段请填写小时和分钟，例如 08:00。", field="periods")
    return value, _clock_minutes(value)


def _append_period_step(
    result: List[Dict[str, Any]],
    bounds: List[Tuple[int, int]],
    item: Dict[str, Any],
    start_minutes: int,
    end_minutes: int,
    day_offset: int,
    first_start: Any,
) -> int:
    low, high = _interval_bounds(start_minutes, end_minutes, day_offset)
    anchor = low if first_start is None else first_start
    if bounds and low < bounds[-1][1]:
        raise ValidationError("工作时段应按时间先后填写，不能重叠。", field="periods")
    if high > anchor + 1440:
        raise ValidationError("一天的全部工作时段不能跨越超过 24 小时。", field="periods")
    result.append(item)
    bounds.append((low, high))
    return anchor


def normalize_periods_with_bounds(value: Any) -> Tuple[List[Dict[str, Any]], Tuple[Tuple[int, int], ...]]:
    """[] explicitly means no work. Never sort invalid input."""
    if not isinstance(value, list):
        raise ValidationError("工作时段必须按列表提交。", field="periods")
    if len(value) > MAX_WORK_PERIODS:
        raise ValidationError("工作时段必须逐段填写，每天最多 8 段。", field="periods")
    result: List[Dict[str, Any]] = []
    bounds: List[Tuple[int, int]] = []
    first_start = None
    for raw_item in value:
        item, start_min, end_min, offset = _parse_period_item(raw_item, first=not result)
        first_start = _append_period_step(result, bounds, item, start_min, end_min, offset, first_start)
    return result, tuple(bounds)


def admit_periods(value: Any) -> PeriodFacts:
    """单次准入时段输入并生成定型 PeriodFacts（含紧凑 JSON 文本，零二次解析与编码）。"""
    periods, offsets = normalize_periods_with_bounds(value)
    if not periods:
        return _EMPTY_PERIOD_FACTS
    return PeriodFacts(
        periods=tuple(MappingProxyType(item) for item in periods),
        offsets=offsets,
        work_minutes=bounds_minutes(offsets),
        periods_json=encode_periods(periods),
    )


def admit_clocked_periods(slots: Sequence[Tuple[str, str, int, int, int]]) -> PeriodFacts:
    """由已单次校验过 HH:MM 与分钟数的时段槽位直接构造 PeriodFacts，不再二次正则校验或切分字符串。"""
    if not slots:
        return _EMPTY_PERIOD_FACTS
    result: List[Dict[str, Any]] = []
    bounds: List[Tuple[int, int]] = []
    first_start = None
    for start_text, end_text, start_min, end_min, offset in slots:
        item = {"start": start_text, "end": end_text, "day_offset": offset}
        first_start = _append_period_step(result, bounds, item, start_min, end_min, offset, first_start)
    offsets = tuple(bounds)
    return PeriodFacts(
        periods=tuple(MappingProxyType(item) for item in result),
        offsets=offsets,
        work_minutes=bounds_minutes(offsets),
        periods_json=encode_periods(result),
    )


def _interval_bounds(start_minutes: int, end_minutes: int, day_offset: int) -> Tuple[int, int]:
    low = start_minutes + day_offset * 1440
    high = end_minutes + day_offset * 1440 + (1440 if end_minutes <= start_minutes else 0)
    return low, high


def _parse_period_item(item, *, first):
    if not keys_conform(item, (), ("start", "end", "day_offset")):
        raise ValidationError("工作时段内容不正确。", field="periods")
    offset = item.get("day_offset", 0)
    if type(offset) is not int or offset not in (0, 1) or (first and offset != 0):
        raise ValidationError("首段须从当天开始，后续时段可选择当天或次日。", field="periods")
    start_text, start = parse_clock(item.get("start"))
    end_text, end = parse_clock(item.get("end"))
    return {"start": start_text, "end": end_text, "day_offset": offset}, start, end, offset


def apply_rest_day_rules(fields: Dict[str, Any]) -> None:
    """休息日规则的唯一实现：不上班，没有工作时段，普通件和急件都不可排产。

    全局与个人日历的单日、范围表单和个人日历文件共用；班次档只有时段，走它的时段部分 ``reject_rest_day_periods``。
    省略的项按此补齐，填了相反的值直接拒绝，不替用户改。全局日历文件按导入路线图 4.5 的裁决保留“假期加班”，不走这里。
    字段名沿用工作台日历补丁的口径（periods / allowNormal / allowUrgent），其中已准入 ``periods`` 为 ``PeriodFacts``。
    """
    for key in ("allowNormal", "allowUrgent"):
        if fields.get(key, "no") != "no":
            raise ValidationError("休息日的普通件和急件都不可排产。", field=key)
    period_facts: Optional[PeriodFacts] = fields.get("periods")
    if period_facts is not None:
        reject_rest_day_periods(period_facts.periods)
    fields.update(periods=_EMPTY_PERIOD_FACTS, allowNormal="no", allowUrgent="no")


def reject_rest_day_periods(periods: Sequence[Mapping[str, Any]]) -> None:
    """休息日没有工作时段：已规范化的时段非空就拒绝。"""
    if periods:
        raise ValidationError("休息日不能填写工作时段。", field="periods")


def decode_periods_with_bounds(raw: Any) -> Tuple[List[Dict[str, Any]], Tuple[Tuple[int, int], ...]]:
    """已保存的工作时段及其精确整数分钟区间：读不出来或内容不合规则都是存储损坏（500），不按用户填错（422）报。

    写侧只存 ``admit_periods`` / ``normalize_periods_with_bounds`` 的结果（``encode_periods``）。
    """
    periods = read_stored_json(raw, list)
    try:
        return normalize_periods_with_bounds(periods)
    except ValidationError as exc:
        raise StoredJsonCorrupt() from exc


def decode_period_facts(raw: Any) -> PeriodFacts:
    """已保存工作时段的单次解码定型入口（底层委托 ``decode_periods_with_bounds``，损坏统一报存储损坏 500）。"""
    periods, offsets = decode_periods_with_bounds(raw)
    if not periods:
        return _EMPTY_PERIOD_FACTS if raw == "[]" else PeriodFacts((), (), 0, raw)
    return PeriodFacts(
        periods=tuple(MappingProxyType(item) for item in periods),
        offsets=offsets,
        work_minutes=bounds_minutes(offsets),
        periods_json=raw,
    )


class PeriodFactsCache:
    """已保存工作时段按存储文本去重的定型缓存：同一份 ``periods_json`` 只解码一次，坏数据照常报存储损坏（500）。

    一次读取里的日历上下文编码、月视图、日历文件与人员日历共用一份；刚准入的新时段经 ``register`` 登记后同样复用。
    """

    def __init__(self) -> None:
        self._facts: Dict[str, PeriodFacts] = {}

    def get(self, periods_json: str) -> PeriodFacts:
        facts = self._facts.get(periods_json)
        if facts is None:
            facts = self._facts[periods_json] = decode_period_facts(periods_json)
        return facts

    def register(self, facts: PeriodFacts) -> PeriodFacts:
        return self._facts.setdefault(facts.periods_json, facts)


def decode_periods(raw: Any) -> List[Dict[str, Any]]:
    """已保存的工作时段（返回隔离的新鲜 ``list[dict]``）：读不出来或内容不合规则都是存储损坏（500）。"""
    return decode_periods_with_bounds(raw)[0]


def encode_periods(periods: Sequence[Dict[str, Any]]) -> str:
    """Stored text for already normalized period dicts."""
    return json.dumps(periods, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _clock_minutes(clock_text: str) -> int:
    return int(clock_text[:2]) * 60 + int(clock_text[3:])


def bounds_minutes(bounds: Sequence[Tuple[int, int]]) -> int:
    return sum(high - low for low, high in bounds)


def shift_pattern_fields(row):
    return {
        "day_offset": row["day_offset"],
        "is_rest": bool(row["is_rest"]),
        "periods": decode_periods(row["periods_json"]),
    }


BUILTIN_DEFAULT_PERIOD_FACTS: PeriodFacts = admit_periods(DEFAULT_WORK_PERIODS)
