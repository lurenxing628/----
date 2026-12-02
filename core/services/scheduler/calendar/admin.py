from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from core.models.calendar import OperatorCalendar, WorkCalendar
from core.models.calendar_periods import encode_periods
from core.models.enums import CalendarDayType, YesNo
from core.services.scheduler.config.config_field_spec import coerce_config_field
from data.repositories.calendar_repo import CalendarRepository
from data.repositories.config_repo import ConfigRepository
from data.repositories.operator_calendar_repo import OperatorCalendarRepository


class CalendarNormalizationContext:
    """日历归一化共享上下文：在一次批量/单日归一化内缓存假期默认效率。"""

    def __init__(self, conn, logger=None):
        self._conn = conn
        self._logger = logger
        self._efficiency: Optional[float] = None

    def holiday_efficiency(self) -> float:
        if self._efficiency is None:
            key = "holiday_default_efficiency"
            raw_value = ConfigRepository(self._conn, logger=self._logger).get_value(key)
            efficiency: float = coerce_config_field(key, raw_value, missing=(raw_value is None))
            self._efficiency = efficiency
        return self._efficiency


class WorkCalendarNormalizationContext(CalendarNormalizationContext):
    """全局工作日历归一化上下文：在假期效率缓存之外，按需提供全局默认工作时段 JSON。"""

    def __init__(self, conn, logger=None, *, periods_json_reader: Callable[[], str]):
        super().__init__(conn, logger=logger)
        self._periods_json_reader = periods_json_reader
        self._workday_periods_json: Optional[str] = None

    def workday_periods_json(self) -> str:
        if self._workday_periods_json is None:
            self._workday_periods_json = self._periods_json_reader()
        return self._workday_periods_json


class CalendarAdmin:
    """
    工作日历“管理侧”能力（CRUD/导入/标准化）。

    说明：
    - 仅负责 WorkCalendar / OperatorCalendar 的读写与输入标准化
    - 类型与许可只收存储代号（workday/holiday、yes/no）；界面和文件的叫法由各自入口先翻成代号
    - 不承载排产引擎的“时间推进”逻辑（见 calendar_engine.py）
    """

    def __init__(self, conn, logger=None):
        self.conn = conn
        self.logger = logger
        self.repo = CalendarRepository(conn, logger=logger)
        self.operator_calendar_repo = OperatorCalendarRepository(conn, logger=logger)

    # -------------------------
    # 规范化与校验
    # -------------------------

    def _normalize_calendar_common_fields(
        self,
        *,
        calendar_payload: Dict[str, Any],
        context: CalendarNormalizationContext,
    ) -> Dict[str, Any]:
        """全局与个人日历共用的字段装配：消费已准入字段并补齐新建省略项默认推导。"""
        raw_day_type = calendar_payload.get("day_type")
        day_type = CalendarDayType.WORKDAY.value if raw_day_type is None else raw_day_type
        raw_efficiency = calendar_payload.get("efficiency")
        if raw_efficiency is None:
            efficiency = 1.0 if day_type == CalendarDayType.WORKDAY.value else context.holiday_efficiency()
        else:
            efficiency = raw_efficiency
        raw_allow_normal = calendar_payload.get("allow_normal")
        raw_allow_urgent = calendar_payload.get("allow_urgent")
        return {
            "date": calendar_payload["date"],
            "day_type": day_type,
            "efficiency": efficiency,
            "allow_normal": YesNo.YES.value if raw_allow_normal is None else raw_allow_normal,
            "allow_urgent": YesNo.YES.value if raw_allow_urgent is None else raw_allow_urgent,
            "remark": calendar_payload.get("remark"),
        }

    @staticmethod
    def _work_periods_json(
        payload: Dict[str, Any],
        *,
        day_type: str,
        context: WorkCalendarNormalizationContext,
    ) -> str:
        """全局日历时段：已提交时段直接编码，未改沿用既有 periods_json，新建工作日取全局默认时段，假期为空数组。"""
        if "periods" in payload:
            return encode_periods(payload["periods"])
        if "periods_json" in payload:
            return payload["periods_json"]
        return context.workday_periods_json() if day_type == CalendarDayType.WORKDAY.value else "[]"

    def build_work_calendar_from_payload(
        self,
        calendar_payload: Dict[str, Any],
        *,
        context: WorkCalendarNormalizationContext,
    ) -> WorkCalendar:
        fields = self._normalize_calendar_common_fields(
            calendar_payload=calendar_payload,
            context=context,
        )
        periods_json = self._work_periods_json(
            calendar_payload,
            day_type=fields["day_type"],
            context=context,
        )
        return WorkCalendar(periods_json=periods_json, **fields)

    def build_operator_calendar_from_payload(
        self,
        calendar_payload: Dict[str, Any],
        *,
        context: CalendarNormalizationContext,
    ) -> OperatorCalendar:
        fields = self._normalize_calendar_common_fields(
            calendar_payload=calendar_payload,
            context=context,
        )
        periods_json = (
            encode_periods(calendar_payload["periods"])
            if "periods" in calendar_payload
            else calendar_payload["periods_json"]
        )
        return OperatorCalendar(operator_id=calendar_payload["operator_id"], periods_json=periods_json, **fields)
