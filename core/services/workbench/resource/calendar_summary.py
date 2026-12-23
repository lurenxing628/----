"""Factory-local global shifts, never a resource-specific scheduling preflight.

读快照里只做有界读取（``read_resource_calendar``）：本周至次周一的全局日历行、默认时段与假期默认效率的存储原值；
逐日策略与归属工时在读事务外由日历日位一次给出（``resource_calendar_summary``），周合计用整数精确相加。
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from core.errors import ValidationError
from core.models.calendar_periods import PeriodFactsCache
from core.models.duration import DAY_US, bp_to_ratio, us_to_hours
from core.services.scheduler.config.config_field_spec import coerce_config_field
from core.services.workbench.facts.calendar_days import public_span, scaled_hours
from core.shared.local_datetime import us_to_iso
from data.repositories.workbench_resource_summary_repo import WorkbenchResourceSummaryRepository

from .calendar_admin import HOLIDAY_EFFICIENCY_KEY, read_holiday_efficiency_value
from .calendar_defaults import CalendarDefaultsSnapshot, WorkbenchCalendarDefaultsService
from .calendar_reading import DAY_TYPES, GlobalDay, global_days, owned_effective_scaled


@dataclass(frozen=True)
class ResourceCalendarReading:
    """资源周汇总在读快照里读出的原始事实：请求的读取时刻、本周至次周一的全局日历行（按日期）、默认时段，
    以及假期默认效率的存储原值。"""

    as_of: datetime
    rows: Dict[str, Dict[str, Any]]
    defaults: CalendarDefaultsSnapshot
    holiday_efficiency_value: Optional[str]


def _week(as_of: datetime) -> Tuple[date, date]:
    """``as_of`` 的工厂本地日期所在那一周的周一与周日。"""
    today = as_of.date()
    first = today - timedelta(days=today.weekday())
    return first, first + timedelta(days=6)


def read_resource_calendar(conn, logger=None, *, as_of: datetime) -> ResourceCalendarReading:
    """在调用方的读快照里只读周汇总要用的几行，不做计算。次周一那一行用来定周日跨夜部分的归属。"""
    first, last = _week(as_of)
    rows = WorkbenchResourceSummaryRepository(conn, logger=logger).calendar_rows(
        first.isoformat(), (last + timedelta(days=1)).isoformat()
    )
    return ResourceCalendarReading(
        as_of, rows, WorkbenchCalendarDefaultsService(conn).snapshot(), read_holiday_efficiency_value(conn, logger)
    )


def _holiday_efficiency(raw_value: Optional[str]) -> Dict[str, Any]:
    """假期默认效率的公开口径是比值（``bp_to_ratio``）；没配置与读不懂分别报状态，不拿默认值充数。"""
    result = {
        "status": "not_configured",
        "value": None,
        "source": "ScheduleConfig." + HOLIDAY_EFFICIENCY_KEY,
        "basis": "假期未填写效率时使用此值。",
        "issues": [],
    }
    if raw_value is None:
        return result
    try:
        efficiency_bp = coerce_config_field(HOLIDAY_EFFICIENCY_KEY, raw_value)
    except ValidationError as exc:
        result.update(status="unavailable", issues=[{"code": "calendar_config_unavailable", "message": str(exc)}])
    else:
        result.update(status="known", value=bp_to_ratio(efficiency_bp))
    return result


def _effective(entry: GlobalDay, owned_us: int) -> Dict[str, Any]:
    """一天的班次：时长按这一天自己的配置，有效工时按归属这一天的工时 × 效率，普通件和急件按许可分别算。"""
    policy = entry.policy
    working = entry.working
    start_us, end_us = entry.envelope
    hours = scaled_hours(owned_effective_scaled(entry, owned_us))
    return {
        "day_type": DAY_TYPES[policy.day_type],
        "hours": us_to_hours(entry.window_us),
        "efficiency": bp_to_ratio(policy.eff_bp),
        "effective_hours": hours if working else 0.0,
        "normal_effective_hours": hours if policy.allow_normal else 0.0,
        "urgent_effective_hours": hours if policy.allow_urgent else 0.0,
        "allow_normal": policy.allow_normal,
        "allow_urgent": policy.allow_urgent,
        "is_working": working,
        "is_rest": not working,
        "window_start": us_to_iso(start_us),
        "window_end": us_to_iso(end_us),
        "windows": [public_span(low, high) for low, high in policy.windows],
        "crosses_midnight": end_us // DAY_US > start_us // DAY_US,
        "rest_reason": None if working else "zero_hours" if entry.window_us == 0 else "priorities_disabled",
    }


def _day_summary(day: date, row, today: date, entry: GlobalDay, owned_us: int) -> Dict[str, Any]:
    # 班次按起始日期归到那一天（零点后的跨夜部分仍属这一天），日期键配置由内核给出。
    return {
        "date": day.isoformat(),
        "weekday": day.weekday(),
        "is_today": day == today,
        "explicit": row is not None,
        "source": "explicit" if row is not None else "service_default",
        "status": "known",
        "effective": _effective(entry, owned_us),
        "issues": [],
    }


def _week_stats(days: List[Dict[str, Any]], entries: Sequence[GlobalDay], owned: Sequence[int]) -> Dict[str, Any]:
    scaled = [owned_effective_scaled(entry, owned_us) for entry, owned_us in zip(entries, owned)]
    return {
        "known_days": len(days),
        "unavailable_days": 0,
        "configured_days": sum(day["explicit"] for day in days),
        "default_days": sum(not day["explicit"] for day in days),
        "work_days": sum(entry.working for entry in entries),
        "rest_days": sum(not entry.working for entry in entries),
        "effective_hours": scaled_hours(sum(value for entry, value in zip(entries, scaled) if entry.working)),
        "normal_effective_hours": scaled_hours(
            sum(value for entry, value in zip(entries, scaled) if entry.policy.allow_normal)
        ),
        "urgent_effective_hours": scaled_hours(
            sum(value for entry, value in zip(entries, scaled) if entry.policy.allow_urgent)
        ),
        "known_rest_dates": [day["date"] for day, entry in zip(days, entries) if not entry.working],
    }


def resource_calendar_summary(reading: ResourceCalendarReading) -> Dict[str, Any]:
    """读事务外按 ``read_resource_calendar`` 读出的事实算本周逐日班次与周合计；``as_of`` 的工厂本地日期是本周的“今天”。"""
    as_of = reading.as_of
    today = as_of.date()
    first, last = _week(as_of)
    entries, owned = global_days(reading.defaults, reading.rows, first, 7, periods=PeriodFactsCache(), need_owned=True)
    days = [
        _day_summary(
            first + timedelta(days=index),
            reading.rows.get((first + timedelta(days=index)).isoformat()),
            today,
            entry,
            owned_us,
        )
        for index, (entry, owned_us) in enumerate(zip(entries, owned))
    ]
    default_facts = reading.defaults.facts
    return {
        "status": "known",
        "factory_today": today.isoformat(),
        "as_of": as_of.isoformat(timespec="seconds"),
        "time_basis": "factory_local",
        "week_start": first.isoformat(),
        "week_end": last.isoformat(),
        "basis": "全局班次按起始日期归到那一天；有效工时 = 班次时长 × 效率，普通件和急件按许可分别算。"
        "跨夜不拆成两天，但与次日班次重叠的部分归次日，不重复计算；"
        "不算人员专属班表、班次、设备停机和当前占用；外协周期仍按自然日算。",
        "standard_hours": {
            "status": "known",
            "value": default_facts.hours,
            "source": "factory_default_calendar",
            "message": "未单独设置的工作日按默认工作时段计算。",
        },
        "default_periods": default_facts.period_dicts(),
        "holiday_default_efficiency": _holiday_efficiency(reading.holiday_efficiency_value),
        "days": days,
        "stats": _week_stats(days, entries, owned),
    }
