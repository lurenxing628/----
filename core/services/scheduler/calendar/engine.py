from __future__ import annotations

import heapq
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from fractions import Fraction
from functools import lru_cache
from typing import Any, Collection, Dict, List, Mapping, NoReturn, Optional, Sequence, Tuple, Union

from core.algorithm_runtime.checkpoint_calendar import register_checkpoint_calendar
from core.errors import BusinessError, ErrorCode, ValidationError
from core.models.calendar import OperatorCalendar, WorkCalendar
from core.models.calendar_periods import (
    BUILTIN_DEFAULT_PERIOD_FACTS,
    PeriodFacts,
    decode_period_facts,
)
from core.models.enums import BatchPriority, CalendarDayType, YesNo

from . import checkpoint_certificate
from .day_policy import DayPolicy, priority_class
from .defaults import validate_default_periods
from .operator_shift import OperatorShiftCalendar
from .working_hours import WorkingHoursPrefix

MAX_CALENDAR_DATES = 3660

_NORMAL_PRIORITY = BatchPriority.NORMAL.value
_ONE_MICROSECOND = timedelta(microseconds=1)
_MICROSECONDS_PER_HOUR = 3_600_000_000
PRIORITY_NORMAL_BIT = 1
PRIORITY_URGENT_BIT = 2
OpDaySegments = Tuple[Tuple[datetime, datetime, float, int], ...]


def _round_half_even_div(num: int, den: int) -> int:
    q, r = divmod(num, den)
    two_r = r << 1
    return q + 1 if two_r > den or (two_r == den and (q & 1)) else q


def _step_effective_segment(
    cur: datetime,
    end_w: datetime,
    efficiency: float,
    rem_n: int,
    rem_d: int,
) -> Tuple[Optional[datetime], int, int]:
    """在单段班内有效工时上推进：能在该段内完成则返回 ``(完工时刻, 0, 1)``，否则返回 ``(None, 剩余分子, 剩余分母)``。"""
    avail_us = (end_w - cur) // _ONE_MICROSECOND
    en, ed = efficiency.as_integer_ratio()
    step_us = max(1, _round_half_even_div(rem_n * ed, en * rem_d))
    if step_us <= avail_us:
        return cur + timedelta(microseconds=step_us), 0, 1
    denominator = max(rem_d, ed)
    next_rem_n = rem_n * (denominator // rem_d) - avail_us * en * (denominator // ed)
    return None, next_rem_n, denominator


def advance_effective_hours_bounded(
    start: datetime,
    hours: float,
    *,
    priority_bit: int,
    calendar: CalendarEngine,
    operator_id: Optional[str],
    max_day: date,
    finish_by: Optional[datetime] = None,
) -> Tuple[Optional[datetime], Optional[datetime], Optional[str]]:
    """在统一日期预算 ``max_day`` 与固定后道闭截止 ``finish_by`` 内推进有效工时，复用 ``CalendarEngine``
    实例级班段缓存、空班段区间跳过与唯一微秒步进公式。

    返回 ``(slot_start, slot_end, stop_reason)``：
    - 成功：``(slot_start, slot_end, None)``，且满足 ``slot_end <= finish_by``（若提供）；
    - 遇到真实工作班段使其开工或预计完工越过 ``finish_by``：``(slot_start, done_dt, "deadline_exceeded")``（已在当前班段
      完整算出超界完工时刻）或 ``(None, None, "deadline_exceeded")``（开工已达/越过 ``finish_by`` 或班段耗尽跨过
      ``finish_by`` 早停）；
    - 直至 ``max_day`` 仍无足够真实工作班段且未因真实班段越过 ``finish_by``：``(None, None, "calendar_exhausted")``。
    """
    day = start.date()
    if day > max_day:
        return None, None, "calendar_exhausted"
    op_key = calendar.operator_cache_key(operator_id)
    empty_run_start: Optional[date] = None
    scanned_new_empty = False
    cur = start
    if hours == 0.0:
        while day <= max_day:
            skip_end = calendar.empty_span_end(day, op_key=op_key, priority_bit=priority_bit)
            if skip_end is not None:
                if empty_run_start is None:
                    empty_run_start = day
                day = skip_end + timedelta(days=1)
                next_midnight = datetime.combine(day, time.min)
                if next_midnight > cur:
                    cur = next_midnight
                continue
            day_has_allowed = False
            for seg_start, seg_end, _eff, avail_bits in calendar.day_segments(day, operator_id):
                if not (avail_bits & priority_bit):
                    continue
                day_has_allowed = True
                if empty_run_start is not None:
                    if scanned_new_empty:
                        calendar.record_empty_span(
                            empty_run_start, day - timedelta(days=1), op_key=op_key, priority_bit=priority_bit
                        )
                        scanned_new_empty = False
                    empty_run_start = None
                if seg_end <= cur:
                    continue
                t0 = cur if cur > seg_start else seg_start
                if finish_by is not None and t0 > finish_by:
                    return t0, t0, "deadline_exceeded"
                return t0, t0, None
            if not day_has_allowed:
                if empty_run_start is None:
                    empty_run_start = day
                scanned_new_empty = True
            day += timedelta(days=1)
            next_midnight = datetime.combine(day, time.min)
            if next_midnight > cur:
                cur = next_midnight
        if empty_run_start is not None and scanned_new_empty:
            calendar.record_empty_span(
                empty_run_start, min(day - timedelta(days=1), max_day), op_key=op_key, priority_bit=priority_bit
            )
        return None, None, "calendar_exhausted"

    rem_n, rem_d = hours.as_integer_ratio()
    rem_n *= _MICROSECONDS_PER_HOUR
    slot_start: Optional[datetime] = None
    while day <= max_day:
        skip_end = calendar.empty_span_end(day, op_key=op_key, priority_bit=priority_bit)
        if skip_end is not None:
            if empty_run_start is None:
                empty_run_start = day
            day = skip_end + timedelta(days=1)
            next_midnight = datetime.combine(day, time.min)
            if next_midnight > cur:
                cur = next_midnight
            continue
        day_has_allowed = False
        for seg_start, seg_end, eff, avail_bits in calendar.day_segments(day, operator_id):
            if not (avail_bits & priority_bit):
                continue
            day_has_allowed = True
            if empty_run_start is not None:
                if scanned_new_empty:
                    calendar.record_empty_span(
                        empty_run_start, day - timedelta(days=1), op_key=op_key, priority_bit=priority_bit
                    )
                    scanned_new_empty = False
                empty_run_start = None
            if seg_end <= cur:
                continue
            t0 = cur if cur > seg_start else seg_start
            if finish_by is not None and t0 >= finish_by:
                return None, None, "deadline_exceeded"
            if slot_start is None:
                slot_start = t0
            done_dt, rem_n, rem_d = _step_effective_segment(t0, seg_end, eff, rem_n, rem_d)
            if done_dt is not None:
                if finish_by is not None and done_dt > finish_by:
                    return slot_start, done_dt, "deadline_exceeded"
                return slot_start, done_dt, None
            if finish_by is not None and seg_end >= finish_by:
                return None, None, "deadline_exceeded"
            cur = seg_end
        if not day_has_allowed:
            if empty_run_start is None:
                empty_run_start = day
            scanned_new_empty = True
        day += timedelta(days=1)
        next_midnight = datetime.combine(day, time.min)
        if next_midnight > cur:
            cur = next_midnight
    if empty_run_start is not None and scanned_new_empty:
        calendar.record_empty_span(
            empty_run_start, min(day - timedelta(days=1), max_day), op_key=op_key, priority_bit=priority_bit
        )
    return None, None, "calendar_exhausted"


@lru_cache(maxsize=4096)
def _native_date_isoformat(value: date) -> str:
    return value.isoformat()


def overlay_overnight_tail_windows(
    windows: Sequence[Tuple[datetime, datetime, Any, Any]],
) -> List[Tuple[datetime, datetime, Any]]:
    """Clip overlapping windows into disjoint (start, end, payload) segments.

    Later entries in ``windows`` (today's policy) override earlier entries
    (yesterday's overnight tail). Adjacent segments with the same ``merge_key``
    are coalesced into one contiguous segment.
    """
    valid = [(start, end, key, payload) for start, end, key, payload in windows if start < end]
    if len(valid) <= 1:
        return [(start, end, payload) for start, end, _, payload in valid]
    if all(
        left[1] < right[0] or (left[1] == right[0] and left[2] != right[2])
        for left, right in zip(valid, valid[1:])
    ):
        return [(start, end, payload) for start, end, _, payload in valid]

    events = defaultdict(list)
    for index, (start, end, _, _) in enumerate(valid):
        events[start].append((index, True))
        events[end].append((index, False))
    live, heap, previous, chosen, result = set(), [], None, None, []
    for at, changes in sorted(events.items()):
        if previous is not None and previous < at and chosen is not None:
            _, _, key, payload = valid[chosen]
            if result and result[-1][1] == previous and result[-1][2] == key:
                prev_start, _, _, prev_payload = result[-1]
                result[-1] = (prev_start, at, key, prev_payload)
            else:
                result.append((previous, at, key, payload))
        for index, active in changes:
            if active:
                live.add(index)
                heapq.heappush(heap, -index)
            else:
                live.discard(index)
        while heap and -heap[0] not in live:
            heapq.heappop(heap)
        chosen, previous = (-heap[0] if heap else None), at
    return [(start, end, payload) for start, end, _, payload in result]


PublicCalendarRow = Union[WorkCalendar, Mapping[str, Any]]


@dataclass(frozen=True)
class CalendarInputs:
    defaults: Optional[Sequence[Dict[str, Any]]] = ()
    public_days: Optional[Collection[PublicCalendarRow]] = ()
    personal_days: Optional[Sequence[Dict[str, Any]]] = ()
    operator_profiles: Optional[Sequence[Dict[str, Any]]] = ()
    shift_profiles: Optional[Sequence[Dict[str, Any]]] = ()
    shift_patterns: Optional[Sequence[Dict[str, Any]]] = ()
    period_facts: Optional[Dict[str, PeriodFacts]] = None


_EMPTY_CALENDAR_INPUTS = CalendarInputs()


class IncompleteCalendarSnapshotError(ValidationError):
    def __init__(self, missing_fact: str, policy_date: str, operator_id: Optional[str]):
        self.missing_fact = missing_fact
        self.policy_date = policy_date
        self.operator_id = operator_id
        super().__init__(
            f"保存的日历资料缺少 {missing_fact}。",
            field=missing_fact,
            details={
                "missing_fact": missing_fact,
                "policy_date": policy_date,
                "operator_id": operator_id,
            },
        )


class CalendarEngine:
    """
    工作日历纯内存引擎（零数据库连接、零仓储依赖）。

    说明：
    - 负责 DayPolicy 推导、班次叠加与时间推进（adjust/add/efficiency/capacity）
    - 显式区分缺表（None）与空表（()），按 (operator_id, date) 惰性解析
    """

    def _bind_state(
        self,
        *,
        inputs: CalendarInputs,
        global_rows: Mapping[str, Any],
        operator_shift_calendar: OperatorShiftCalendar,
        default_rows: Tuple[Dict[str, Any], ...],
        personal_rows: Dict[Tuple[Any, str], Dict[str, Any]],
        default_facts: Optional[PeriodFacts],
        period_facts: Dict[str, PeriodFacts],
    ) -> None:
        self._inputs = inputs
        self.global_rows = global_rows
        self.operator_shift_calendar = operator_shift_calendar
        self.shift_profiles = operator_shift_calendar.facts.profiles
        self._default_rows = default_rows
        self.personal_rows = personal_rows
        self._default_facts = default_facts
        self._period_facts = period_facts
        self._public_calendar_rows: Dict[str, Any] = {}
        self._operator_calendar_rows: Dict[str, Dict[str, Any]] = {}
        self._public_policy_cache: Dict[str, DayPolicy] = {}
        self._policy_cache: Dict[Tuple[str, str], DayPolicy] = {}
        self._policy_operator_keys: Dict[str, Dict[Tuple[str, str], None]] = {}
        self._scheduling_policy_cache: Dict[Tuple[str, str], Optional[DayPolicy]] = {}
        self._scheduling_policy_operator_keys: Dict[str, Dict[Tuple[str, str], None]] = {}
        self._segment_cache: Dict[str, Dict[date, tuple]] = {}
        self._day_segments_cache: Dict[str, Dict[date, OpDaySegments]] = {}
        self._empty_day_spans: Dict[Tuple[str, int], List[Tuple[date, date]]] = {}
        self._working_hours_prefix: Dict[Tuple[str, str], WorkingHoursPrefix] = {}
        self._decode_checkpoint_signature: Optional[Tuple[str, tuple]] = None

    def __init__(self, inputs: CalendarInputs = _EMPTY_CALENDAR_INPUTS):
        global_rows: Dict[str, PublicCalendarRow] = (
            {}
            if inputs.public_days is None
            else {
                (row.date if isinstance(row, WorkCalendar) else str(row["date"])): row
                for row in inputs.public_days
            }
        )
        self._bind_state(
            inputs=inputs,
            global_rows=global_rows,
            operator_shift_calendar=OperatorShiftCalendar(
                operator_profiles=inputs.operator_profiles,
                shift_profiles=inputs.shift_profiles,
                shift_patterns=inputs.shift_patterns,
            ),
            default_rows=() if inputs.defaults is None else tuple(inputs.defaults),
            personal_rows=(
                {}
                if inputs.personal_days is None
                else {(row["operator_id"], str(row["date"])): row for row in inputs.personal_days}
            ),
            default_facts=None,
            period_facts={} if inputs.period_facts is None else inputs.period_facts,
        )

    def with_global_rows(
        self, rows: Mapping[str, PublicCalendarRow]
    ) -> CalendarEngine:
        """覆盖全局日历行并隔离日期/跨夜/前缀/断点派生缓存，共享不可变时段事实缓存。"""
        global_rows = dict(rows)
        derived = object.__new__(CalendarEngine)
        derived._bind_state(
            inputs=replace(
                self._inputs,
                public_days=global_rows.values(),
                period_facts=self._period_facts,
            ),
            global_rows=global_rows,
            operator_shift_calendar=self.operator_shift_calendar,
            default_rows=self._default_rows,
            personal_rows=self.personal_rows,
            default_facts=self._default_facts,
            period_facts=self._period_facts,
        )
        return derived

    def discard_operator_policy(self, operator_id: str) -> None:
        """Release one streamed person's policies; shared calendar/shift facts remain."""
        op_id = self._normalize_text(operator_id)
        if not op_id:
            return
        for key in self._policy_operator_keys.pop(op_id, ()):
            self._policy_cache.pop(key, None)
        for key in self._scheduling_policy_operator_keys.pop(op_id, ()):
            self._scheduling_policy_cache.pop(key, None)
        self._operator_calendar_rows.pop(op_id, None)
        self._segment_cache.pop(op_id, None)
        self._day_segments_cache.pop(op_id, None)
        self._empty_day_spans.pop((op_id, PRIORITY_NORMAL_BIT), None)
        self._empty_day_spans.pop((op_id, PRIORITY_URGENT_BIT), None)
        for priority in (_NORMAL_PRIORITY, "urgent"):
            self._working_hours_prefix.pop((op_id, priority), None)
        self.operator_shift_calendar.discard_operator(op_id)

    def _missing(self, name: str, day: str, operator_id: Optional[str] = None) -> NoReturn:
        raise IncompleteCalendarSnapshotError(name, day, operator_id)

    def provenance(self, day: str, operator_id: Optional[str]) -> str:
        if (operator_id, day) in self.personal_rows:
            return "personal_calendar"
        base = "work_calendar" if day in self.global_rows else "domain_default"
        return base + "_operator_shift" if operator_id in self.shift_profiles else base

    def certified_decode_checkpoint_snapshot(self) -> Tuple[str, tuple]:
        """Business calendar contents, unchanged by ordinary policy-cache population."""
        if self._decode_checkpoint_signature is None:
            self._decode_checkpoint_signature = checkpoint_certificate.calendar_checkpoint_signature(self._inputs)
        return self._decode_checkpoint_signature

    @staticmethod
    def _normalize_text(value: Optional[str]) -> Optional[str]:
        return value if value and value.strip() else None

    def operator_cache_key(self, operator_id: Optional[str]) -> str:
        op_id = self._normalize_text(operator_id) if operator_id is not None else None
        return op_id or ""

    def day_segments(self, day: date, operator_id: Optional[str]) -> OpDaySegments:
        """按归一化人员缓存自然日允许班段 ``(start, end, efficiency, priority_bits)``，同一实例每 ``(day, op)`` 至多投影一次。"""
        op_id = self._normalize_text(operator_id) if operator_id is not None else None
        cache = self._day_segments_cache.setdefault(op_id or "", {})
        cached = cache.get(day)
        if cached is None:
            raw = self.effective_day_segments(day, operator_id=op_id)
            cached = tuple(
                (
                    start,
                    end,
                    eff,
                    (PRIORITY_NORMAL_BIT if allow_n else 0) | (PRIORITY_URGENT_BIT if allow_u else 0),
                )
                for start, end, eff, allow_n, allow_u in raw
                if allow_n or allow_u
            )
            cache[day] = cached
        return cached

    def empty_span_end(self, day: date, *, op_key: str, priority_bit: int) -> Optional[date]:
        """若 ``day`` 落在已证实全天无该优先级可用班段的闭区间内，返回该空区间右端点；否则返回 ``None``。"""
        spans = self._empty_day_spans.get((op_key, priority_bit))
        if not spans:
            return None
        if len(spans) == 1:
            low, high = spans[0]
            return high if low <= day <= high else None
        idx = bisect_right(spans, (day, date.max)) - 1
        if idx >= 0 and spans[idx][0] <= day <= spans[idx][1]:
            return spans[idx][1]
        return None

    def record_empty_span(self, low: date, high: date, *, op_key: str, priority_bit: int) -> None:
        """记录已证实全天无该优先级可用班段的闭日期区间 ``[low, high]``，并与相邻/重叠空区间归并。"""
        spans = self._empty_day_spans.setdefault((op_key, priority_bit), [])
        prev_day = low - timedelta(days=1) if low > date.min else low
        next_day = high + timedelta(days=1) if high < date.max else high
        idx = bisect_left(spans, (low, low))
        if idx > 0 and spans[idx - 1][1] >= prev_day:
            idx -= 1
        end_idx = idx
        merged_low, merged_high = low, high
        while end_idx < len(spans) and spans[end_idx][0] <= next_day:
            if spans[end_idx][0] < merged_low:
                merged_low = spans[end_idx][0]
            if spans[end_idx][1] > merged_high:
                merged_high = spans[end_idx][1]
            end_idx += 1
        spans[idx:end_idx] = [(merged_low, merged_high)]

    def default_period_entry(self) -> PeriodFacts:
        """默认工作时段定型事实，无数据库默认行时直接复用模块级不可变常量。"""
        if self._default_facts is None:
            row = next(iter(self._default_rows), None)
            if row is None:
                facts = self.register_period_facts(BUILTIN_DEFAULT_PERIOD_FACTS)
            else:
                facts = self.period_entry_for_json(row["periods_json"])
                validate_default_periods(facts.periods)
            self._default_facts = facts
        return self._default_facts

    def default_periods(self) -> List[Dict[str, Any]]:
        """返回与引擎共享缓存隔离的新鲜默认工作时段字典列表。"""
        return self.default_period_entry().period_dicts()

    def register_period_facts(self, facts: PeriodFacts) -> PeriodFacts:
        return self._period_facts.setdefault(facts.periods_json, facts)

    def period_entry_for_json(self, periods_json: str) -> PeriodFacts:
        facts = self._period_facts.get(periods_json)
        if facts is None:
            facts = decode_period_facts(periods_json)
            self._period_facts[periods_json] = facts
        return facts

    def decoded_periods_for_json(self, periods_json: str) -> List[Dict[str, Any]]:
        return self.period_entry_for_json(periods_json).period_dicts()

    def period_facts_for_json(self, periods_json: str) -> Tuple[Tuple[Tuple[int, int], ...], int]:
        facts = self.period_entry_for_json(periods_json)
        return facts.offsets, facts.work_minutes

    def _default_for_date(self, date_str: str) -> WorkCalendar:
        if date_str in self._public_calendar_rows:
            return self._public_calendar_rows[date_str]
        d = date.fromisoformat(date_str)
        # 周末默认不排产；工作日按上午和下午两段，午休不计工时。
        if d.weekday() >= 5:
            row = WorkCalendar(
                date=date_str,
                day_type=CalendarDayType.WEEKEND.value,
                periods_json="[]",
                efficiency=1.0,
                allow_normal=YesNo.NO.value,
                allow_urgent=YesNo.NO.value,
                remark="默认周末（未配置）",
            )
        else:
            if self._inputs.defaults is None:
                self._missing("WorkbenchCalendarDefaults", date_str)
            periods_json = self.default_period_entry().periods_json
            row = WorkCalendar(
                date=date_str,
                day_type=CalendarDayType.WORKDAY.value,
                periods_json=periods_json,
                efficiency=1.0,
                allow_normal=YesNo.YES.value,
                allow_urgent=YesNo.YES.value,
                remark="默认工作日（未配置）",
            )
        self._public_calendar_rows[date_str] = row
        return row

    def _resolve_calendar_row(self, date_str: str, op_id: Optional[str]) -> Any:
        if op_id is not None:
            if self._inputs.personal_days is None:
                self._missing("OperatorCalendar", date_str, op_id)
            rows = self._operator_calendar_rows.setdefault(op_id, {})
            if date_str not in rows:
                raw = self.personal_rows.get((op_id, date_str))
                rows[date_str] = OperatorCalendar.from_row(raw) if raw is not None else None
            row_op = rows[date_str]
            if row_op is not None:
                return row_op
            if self._inputs.operator_profiles is None:
                self._missing("WorkbenchOperatorProfiles", date_str, op_id)
            if op_id in self.shift_profiles:
                if self._inputs.shift_profiles is None:
                    self._missing("WorkbenchShiftProfiles", date_str, op_id)
                if self._inputs.shift_patterns is None:
                    self._missing("WorkbenchShiftPatternDays", date_str, op_id)
        if self._inputs.public_days is None:
            self._missing("WorkCalendar", date_str, op_id)
        if date_str not in self._public_calendar_rows:
            raw = self.global_rows.get(date_str)
            self._public_calendar_rows[date_str] = (
                (raw if isinstance(raw, WorkCalendar) else WorkCalendar.from_row(raw))
                if raw is not None
                else self._default_for_date(date_str)
            )
        return self._public_calendar_rows[date_str]

    def _policy_for_date(self, date_str: str, operator_id: Optional[str] = None) -> DayPolicy:
        """获取某个“日期键”的 DayPolicy（不做跨午夜归属判断）。"""
        op_id = self._normalize_text(operator_id) if operator_id is not None else None
        if op_id is not None:
            cache_key = (op_id, date_str)
            cached = self._policy_cache.get(cache_key)
            if cached is not None:
                return cached
        elif date_str in self._public_policy_cache:
            return self._public_policy_cache[date_str]

        # Resolve personal facts first: an explicit personal day never consumes global data.
        cal = self._resolve_calendar_row(date_str, op_id)
        if isinstance(cal, OperatorCalendar):
            p = self._policy_from_calendar(cal)
        else:
            p = self._public_policy_cache.get(date_str)
            if p is None:
                p = self._policy_from_calendar(cal)
                self._public_policy_cache[date_str] = p
            if op_id is not None:
                p = self.operator_shift_calendar.apply_policy(p, op_id, prepare_periods=self.period_facts_for_json)
        if op_id is not None:
            self._policy_cache[(op_id, date_str)] = p
            self._policy_operator_keys.setdefault(op_id, {})[(op_id, date_str)] = None
        return p

    def _scheduling_policy_for_date(self, date_str: str, operator_id: Optional[str] = None) -> Optional[DayPolicy]:
        """排产班段投影用的单日策略：个人日历覆盖优先，无个人覆盖且落入停用/残缺轮班档时返回 ``None``。"""
        op_id = self._normalize_text(operator_id) if operator_id is not None else None
        if op_id is None:
            return self._policy_for_date(date_str, operator_id=None)
        cache_key = (op_id, date_str)
        if cache_key in self._scheduling_policy_cache:
            return self._scheduling_policy_cache[cache_key]
        cached_strict = self._policy_cache.get(cache_key)
        if cached_strict is not None:
            self._scheduling_policy_cache[cache_key] = cached_strict
            self._scheduling_policy_operator_keys.setdefault(op_id, {})[cache_key] = None
            return cached_strict

        cal = self._resolve_calendar_row(date_str, op_id)
        if isinstance(cal, OperatorCalendar):
            p: Optional[DayPolicy] = self._policy_from_calendar(cal)
        else:
            pub = self._public_policy_cache.get(date_str)
            if pub is None:
                pub = self._policy_from_calendar(cal)
                self._public_policy_cache[date_str] = pub
            p = self.operator_shift_calendar.apply_policy_for_scheduling(
                pub, op_id, prepare_periods=self.period_facts_for_json
            )
        self._scheduling_policy_cache[cache_key] = p
        self._scheduling_policy_operator_keys.setdefault(op_id, {})[cache_key] = None
        return p

    def _policy_from_calendar(self, cal: Any) -> DayPolicy:
        """Normalize a public date once, or one explicit personal override."""
        periods_json = cal.periods_json
        offsets, work_minutes = self.period_facts_for_json(periods_json)
        return DayPolicy(
            date_str=cal.date,
            day_type=cal.day_type,
            work_minutes=work_minutes,
            efficiency=cal.efficiency,
            allow_normal=cal.allow_normal,
            allow_urgent=cal.allow_urgent,
            periods_json=periods_json,
            _period_offsets=offsets,
        )

    def policy_for_datetime(self, dt: datetime, operator_id: Optional[str]) -> DayPolicy:
        """
        获取某时刻所属的 DayPolicy（支持跨午夜班次）。

        关键约定：
        - WorkCalendar/OperatorCalendar 以“首段工作时段开始所在日期”为键；
        - 当某日工作时段跨到次日（结束不晚于开始，或次日段）时，
          次日凌晨的时间点应归属到“前一天”的工作窗内。
        """
        today = dt.date()
        today_str = _native_date_isoformat(today)
        p_today = self._policy_for_date(today_str, operator_id=operator_id)
        if any(start <= dt < end for start, end in p_today.work_windows()):
            return p_today

        # Today's empty/rest window may start at 00:00 while yesterday's night shift is still running.
        # Yesterday's inactive/broken shift profile only means no overnight tail; never break today's personal override.
        prev_str = (today - timedelta(days=1)).isoformat()
        p_prev = self._scheduling_policy_for_date(prev_str, operator_id=operator_id)
        if p_prev is not None and any(start <= dt < end for start, end in p_prev.work_windows()):
            return p_prev

        return p_today

    def get_efficiency(self, dt: datetime, operator_id: Optional[str]) -> float:
        return self.policy_for_datetime(dt, operator_id=operator_id).efficiency

    def certified_slot_window(self, dt: datetime, *, priority: str, operator_id: Optional[str]):
        """Constant native policy span."""
        today = dt.date()
        today_str = _native_date_isoformat(today)
        policy = self._scheduling_policy_for_date(today_str, operator_id=operator_id)
        if policy is None or not policy.is_priority_allowed(priority):
            return None
        window = next(((start, end) for start, end in policy.work_windows() if start <= dt < end), None)
        if window is None:
            return None
        start, end = window
        if end.date() != today:
            end = datetime.combine(today + timedelta(days=1), datetime.min.time())
        return start, end

    def capacity_fraction_between(
        self, start: datetime, end: datetime, *, priority: str, operator_id: Optional[str],
    ) -> Fraction:
        """Efficiency-weighted exact rational capacity of the half-open span ``[start, end)``, over the same
        disjoint pieces used by scheduling.

        The span's last day holds its last microsecond, so an ``end`` at midnight never reads that midnight's day.
        """
        if start >= end:
            return Fraction(0, 1)
        day, last_day, num, den = start.date(), (end - _ONE_MICROSECOND).date(), 0, 1
        while day <= last_day:
            for low, high, policy in self._effective_segments(day, operator_id):
                low, high = max(start, low), min(end, high)
                if low < high and policy.is_priority_allowed(priority):
                    en, ed = policy.efficiency.as_integer_ratio()
                    denominator = max(den, ed)
                    num = (
                        num * (denominator // den)
                        + ((high - low) // _ONE_MICROSECOND) * en * (denominator // ed)
                    )
                    den = denominator
            day += timedelta(days=1)
        return Fraction(num, den * _MICROSECONDS_PER_HOUR)

    def _effective_segments(self, day: date, operator_id: Optional[str] = None) -> tuple:
        """Disjoint natural-day pieces; today's window overrides yesterday's tail."""
        op_id = self._normalize_text(operator_id) if operator_id is not None else None
        cache = self._segment_cache.setdefault(op_id or "", {})
        if day in cache:
            return cache[day]
        lo = datetime.combine(day, time.min)
        hi = lo + timedelta(days=1)
        prev_policy = self._scheduling_policy_for_date((day - timedelta(days=1)).isoformat(), operator_id=op_id)
        today_policy = self._scheduling_policy_for_date(day.isoformat(), operator_id=op_id)
        raw_windows = [
            (max(lo, start), min(hi, end), p.date_str, p)
            for p in (prev_policy, today_policy)
            if p is not None
            for start, end in p.work_windows()
        ]
        result = tuple(overlay_overnight_tail_windows(raw_windows))
        cache[day] = result
        return result

    def adjust_to_working_time(self, dt: datetime, *, priority: str, operator_id: Optional[str]) -> datetime:
        """Advance to the earliest allowed segment, including today's later shift."""
        op_id = self._normalize_text(operator_id) if operator_id is not None else None
        op_key = op_id or ""
        priority_bit = PRIORITY_URGENT_BIT if priority_class(priority) == "urgent" else PRIORITY_NORMAL_BIT
        day = dt.date()
        max_day = day + timedelta(days=MAX_CALENDAR_DATES - 1)
        cur = dt
        empty_run_start: Optional[date] = None
        scanned_new_empty = False
        while day <= max_day:
            skip_end = self.empty_span_end(day, op_key=op_key, priority_bit=priority_bit)
            if skip_end is not None:
                if empty_run_start is None:
                    empty_run_start = day
                day = skip_end + timedelta(days=1)
                cur = datetime.combine(day, time.min)
                continue
            segs = self._allowed_segments(day, priority=priority, operator_id=op_id)
            if not segs:
                if empty_run_start is None:
                    empty_run_start = day
                scanned_new_empty = True
            else:
                if empty_run_start is not None:
                    if scanned_new_empty:
                        self.record_empty_span(
                            empty_run_start, day - timedelta(days=1), op_key=op_key, priority_bit=priority_bit
                        )
                        scanned_new_empty = False
                    empty_run_start = None
                for start, end in segs:
                    if cur < end:
                        return max(cur, start)
            day += timedelta(days=1)
            cur = datetime.combine(day, time.min)
        if empty_run_start is not None and scanned_new_empty:
            self.record_empty_span(
                empty_run_start, min(day - timedelta(days=1), max_day), op_key=op_key, priority_bit=priority_bit
            )
        raise BusinessError(ErrorCode.CALENDAR_ERROR, "工作日历计算异常：循环次数过多，请检查日历配置。")

    def advance_effective_hours(
        self,
        start: datetime,
        hours: float,
        *,
        priority: str,
        operator_id: Optional[str],
        finish_by: Optional[datetime] = None,
    ) -> Tuple[Optional[datetime], Optional[datetime], Optional[str]]:
        """在统一 ``MAX_CALENDAR_DATES`` 视界与可选固定后道截止 ``finish_by`` 内推进有效工时。"""
        priority_bit = PRIORITY_URGENT_BIT if priority_class(priority) == "urgent" else PRIORITY_NORMAL_BIT
        max_day = start.date() + timedelta(days=MAX_CALENDAR_DATES - 1)
        return advance_effective_hours_bounded(
            start,
            hours,
            priority_bit=priority_bit,
            calendar=self,
            operator_id=operator_id,
            max_day=max_day,
            finish_by=finish_by,
        )

    def add_effective_hours(
        self,
        start: datetime,
        hours: float,
        *,
        priority: str,
        operator_id: Optional[str],
    ) -> datetime:
        """消耗有效加工工时；每个实际工作班段按其自己的效率折算。

        ``hours`` 是调用方由唯一工时公式算好的非负有限值。零工时是点事件：只落到最早可排产时刻，
        不进下面的推进（推进至少走 1 微秒）。
        """
        if hours == 0:
            return self.adjust_to_working_time(start, priority=priority, operator_id=operator_id)

        cur = self.adjust_to_working_time(start, priority=priority, operator_id=operator_id)
        rem_n, rem_d = hours.as_integer_ratio()
        rem_n *= _MICROSECONDS_PER_HOUR

        for _ in range(MAX_CALENDAR_DATES * 10):
            end_w, policy = next((end, policy) for left, end, policy in self._effective_segments(
                cur.date(), operator_id) if left <= cur < end and policy.is_priority_allowed(priority))
            done_dt, rem_n, rem_d = _step_effective_segment(cur, end_w, policy.efficiency, rem_n, rem_d)
            if done_dt is not None:
                return done_dt
            cur = self.adjust_to_working_time(end_w, priority=priority, operator_id=operator_id)

        raise BusinessError(ErrorCode.CALENDAR_ERROR, "工作日历计算异常：循环次数过多，请检查日历配置。")

    def _allowed_segments(self, day: date, *, priority: str, operator_id: Optional[str]) -> tuple:
        return tuple((start, end) for start, end, policy in self._effective_segments(day, operator_id)
                     if policy.is_priority_allowed(priority))

    def effective_day_segments(
        self, day: date, *, operator_id: Optional[str]
    ) -> Tuple[Tuple[datetime, datetime, float, bool, bool], ...]:
        """该自然日内经跨夜覆盖裁齐的不交工作班段 ``(start, end, efficiency, allow_normal, allow_urgent)``。"""
        return tuple(
            (
                start,
                end,
                policy.efficiency,
                policy.is_priority_allowed(_NORMAL_PRIORITY),
                policy.is_priority_allowed("urgent"),
            )
            for start, end, policy in self._effective_segments(day, operator_id)
        )

    def working_hours_between(
        self,
        start: datetime,
        end: datetime,
        *,
        priority: str,
        operator_id: Optional[str],
    ) -> float:
        """
        start 到 end 之间允许该优先级排产的工作小时数（end 早于 start 时为负）。

        与 add_effective_hours 同一套 DayPolicy 口径：不可排产日、不允许该优先级的日子贡献 0；
        跨午夜班次按“班次开始日”归属，最多延伸到次日。
        """
        op_id = self._normalize_text(operator_id) if operator_id is not None else None
        key = ((op_id or ""), priority_class(priority))
        prefix = self._working_hours_prefix.get(key)
        if prefix is None:
            prefix = WorkingHoursPrefix(lambda day: self._allowed_segments(day, priority=priority, operator_id=op_id))
            self._working_hours_prefix[key] = prefix
        return prefix.between(start, end)

    def add_calendar_days(self, start: datetime, days: Optional[float]) -> datetime:
        """
        自然日累加（外协周期使用）：不受工作日历影响。
        - days 支持小数；有值时由写入准入与表约束定在 (0, EXTERNAL_DAYS_MAX] 天（strict_parse.is_external_days），
          存储副本由各自读边界按同一原语准入，这里直接使用
        - 采用复核、排产检查按工序原值传周期，未单独设置周期的外协工序会传 None，这里按缺少周期拒绝。
        """
        if days is None:
            raise ValidationError("缺少周期参数", field="days")
        return start + timedelta(days=days)


register_checkpoint_calendar(CalendarEngine, CalendarEngine.certified_decode_checkpoint_snapshot)
