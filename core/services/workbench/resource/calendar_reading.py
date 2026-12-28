"""全局日历日的公开读法：日历日位（``BIT_CALENDAR_DAYS``）给出的全局策略日，在这里换成月视图、周汇总、单日与预览的
逐日投影、新建行的领域默认模板与月合计。

每次读取把要看的连续日期交给 ``global_days`` 一次，日期跨度超过一个帧视界时按帧切开，每帧一个只含全局行的日历
上下文；领域默认（没配置的工作日、周末）只由内核给出。逐日投影只看这一天自己的配置；合计按排产真正可用的时段算：
跨夜尾巴和次日班次重叠的部分只算给次日一次（归属工时），用整数微秒 × 效率万分比精确相加。
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Dict, List, Mapping, NamedTuple, Sequence, Tuple

from core.infrastructure.wire_codec import CAL_STATE_WORKING, CAL_TYPE_HOLIDAY, CAL_TYPE_WEEKEND, CAL_TYPE_WORKDAY
from core.models.calendar_periods import PeriodFacts, PeriodFactsCache, empty_period_facts
from core.models.duration import DAY_US, bp_to_percent, bp_to_ratio, us_to_hours
from core.models.enums import CalendarDayType, YesNo
from core.models.workbench_load_limits import MAX_CALENDAR_DATES
from core.services.workbench.facts.calendar_days import (
    CalendarDayQueries,
    DayPolicy,
    epoch_day,
    public_span,
    scaled_hours,
)
from core.services.workbench.facts.calendar_inputs import CalendarContextEncoder, CalendarRows
from core.services.workbench.facts.project_frame import ProjectFrame
from core.shared.local_datetime import us_to_iso

from .calendar_defaults import CalendarDefaultsSnapshot

DAY_TYPES = {
    CAL_TYPE_WORKDAY: CalendarDayType.WORKDAY.value,
    CAL_TYPE_HOLIDAY: CalendarDayType.HOLIDAY.value,
    CAL_TYPE_WEEKEND: CalendarDayType.WEEKEND.value,
}


class GlobalDay(NamedTuple):
    """一个全局策略日：内核给出的日期键配置与它的工作时段（周末领域默认没有时段）。"""

    policy: DayPolicy
    periods: PeriodFacts

    @property
    def working(self) -> bool:
        return self.policy.state == CAL_STATE_WORKING

    @property
    def window_us(self) -> int:
        """这一天按配置截断的班次窗总长（微秒）。"""
        return sum(high - low for low, high in self.policy.windows)

    @property
    def envelope(self) -> Tuple[int, int]:
        """首个班次窗的起点与末个班次窗的终点；没有班次窗时两端都是当日零点。"""
        windows = self.policy.windows
        if not windows:
            return self.policy.day * DAY_US, self.policy.day * DAY_US
        return windows[0][0], windows[-1][1]


def global_days(
    defaults: CalendarDefaultsSnapshot,
    rows: Mapping[str, Mapping[str, Any]],
    first: date,
    count: int,
    *,
    periods: PeriodFactsCache,
    need_owned: bool,
) -> Tuple[List[GlobalDay], List[int]]:
    """全局日历从 ``first`` 起 ``count`` 天的策略日。``rows`` 是按 ISO 日期的全局日历行（已存或拟写），``periods`` 是这次
    读取共用的时段缓存，默认时段行用快照已解码的 ``defaults.facts``。``need_owned`` 时另给与策略日对齐的归属工时（微秒），
    这要 ``rows`` 含区间次日的行；否则为空。"""
    entries: List[GlobalDay] = []
    owned: List[int] = []
    default_rows: Sequence[Mapping[str, Any]] = ()
    if defaults.row is not None:
        periods.register(defaults.facts)
        default_rows = (defaults.row,)
    for offset in range(0, count, MAX_CALENDAR_DATES):
        start = first + timedelta(days=offset)
        size = min(MAX_CALENDAR_DATES, count - offset)
        span = [(start + timedelta(days=index)).isoformat() for index in range(size + int(need_owned))]
        encoder = CalendarContextEncoder(
            CalendarRows(
                defaults=default_rows,
                global_days=[rows[day] for day in span if day in rows],
                personal_days=(),
                operator_shifts={},
                shift_profiles={},
                shift_patterns=(),
                machines={},
                operators={},
                downtimes=(),
            ),
            periods,
        )
        frame = ProjectFrame((), ())
        frame.calendar(encoder)
        days = CalendarDayQueries(frame)
        handle = days.policy("global", None, epoch_day(start), size)
        days.submit(need_pieces=False, need_owned=need_owned)
        result = days.decode(frame.run())
        empty = empty_period_facts()
        entries.extend(
            GlobalDay(policy, empty if policy.period_set is None else encoder.period_sets[policy.period_set])
            for policy in result.policy(handle)
        )
        if need_owned:
            owned.extend(result.owned(handle))
    return entries, owned


def effective_day(entry: GlobalDay) -> Dict[str, Any]:
    """一天的生效投影，只看这一天自己的配置（零点之后的跨夜部分仍记在这一天）。没有班次窗时包络是当日零点。"""
    policy = entry.policy
    working = entry.working
    total = entry.window_us
    start_us, end_us = entry.envelope
    return {
        "day_type": DAY_TYPES[policy.day_type],
        "is_working": working,
        "is_rest": not working,
        "hours": us_to_hours(total),
        "effective_hours": scaled_hours(total * policy.eff_bp) if working else 0.0,
        "efficiency": bp_to_ratio(policy.eff_bp),
        "eff": bp_to_percent(policy.eff_bp),
        "allowNormal": YesNo.YES.value if policy.allow_normal else YesNo.NO.value,
        "allowUrgent": YesNo.YES.value if policy.allow_urgent else YesNo.NO.value,
        "periods": entry.periods.period_dicts(),
        "windows": [public_span(low, high) for low, high in policy.windows],
        "window_start": us_to_iso(start_us),
        "window_end": us_to_iso(end_us),
    }


def work_row_template(day: str, entry: GlobalDay) -> Dict[str, Any]:
    """没存行的一天按领域默认新建时的行：取内核给的这一天配置；存储只有工作日和假期，周末按假期存。"""
    policy = entry.policy
    day_type = CalendarDayType.HOLIDAY.value if policy.day_type == CAL_TYPE_WEEKEND else DAY_TYPES[policy.day_type]
    return {
        "date": day,
        "day_type": day_type,
        "periods_json": entry.periods.periods_json,
        "efficiency_bp": policy.eff_bp,
        "allow_normal": YesNo.YES.value if policy.allow_normal else YesNo.NO.value,
        "allow_urgent": YesNo.YES.value if policy.allow_urgent else YesNo.NO.value,
        "remark": None,
    }


def is_working_row(row: Mapping[str, Any], periods: Sequence[Mapping[str, Any]]) -> bool:
    """一行配置能不能排产：有工作时段（periods 是这一行已解码的时段），且普通件或急件至少一类许可。"""
    return bool(periods) and (row["allow_normal"] == "yes" or row["allow_urgent"] == "yes")


def schedulable_hours(row: Mapping[str, Any], facts: PeriodFacts) -> float:
    """「可排工时」取值（小时）：这一天能排产（``is_working_row``）才是工作时段的工时，排不了就是 0。

    日历文件与资料总览共用这一份：登记的时段照常在时段列展示，可排工时反映实际能否排产。
    """
    return facts.hours if is_working_row(row, facts.periods) else 0


def owned_effective_scaled(entry: GlobalDay, owned_us: int) -> int:
    """一天归属工时的有效量（微秒 × 万分比）。"""
    return owned_us * entry.policy.eff_bp


def month_stats(days: List[Dict[str, Any]], entries: Sequence[GlobalDay], owned: Sequence[int]) -> Dict[str, Any]:
    """Count explicit rows separately from configured capacity and default overrides; ``entries``/``owned`` are the
    month's policy days and owned microseconds in ``days`` order."""
    return {
        "work_days": sum(day["effective"]["is_working"] for day in days),
        "configured": sum(day["explicit"] for day in days),
        "configured_work_days": sum(day["explicit"] and day["effective"]["is_working"] for day in days),
        "rest_days": sum(day["effective"]["is_rest"] for day in days),
        "overrides": sum(day["explicit"] and day["is_weekend"] == day["effective"]["is_working"] for day in days),
        "weekend_rest": sum(day["is_weekend"] and day["effective"]["is_rest"] for day in days),
        "effective_hours": scaled_hours(
            sum(owned_effective_scaled(entry, owned_us) for entry, owned_us in zip(entries, owned) if entry.working)
        ),
    }
