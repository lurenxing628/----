"""工作日历的管理侧：全局与个人日历的领域行装配（新建时省略项的默认推导），以及装配要用的已读配置。

类型与许可只收存储代号（workday/holiday、yes/no），界面和文件的叫法由各自入口先翻成代号；工作时段由入口准入成
``PeriodFacts`` 后以存储文本 ``periods_json`` 交进来，这里不再解析时段。排产怎样消费日历归求解内核，不在这里。
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property
from typing import Any, Dict, Optional

from core.models.calendar import OperatorCalendar, WorkCalendar
from core.models.calendar_periods import PeriodFacts
from core.models.duration import EFFICIENCY_BP_SCALE
from core.models.enums import CalendarDayType, YesNo
from core.services.scheduler.config.config_field_spec import coerce_config_field
from data.repositories.calendar_repo import CalendarRepository
from data.repositories.config_repo import ConfigRepository
from data.repositories.operator_calendar_repo import OperatorCalendarRepository

HOLIDAY_EFFICIENCY_KEY = "holiday_default_efficiency_bp"


def read_holiday_efficiency_value(conn, logger) -> Optional[str]:
    """在调用方的读事务里读出假期默认效率的存储原值；归一化上下文拿着它构造，归一化期间不再查库。"""
    return ConfigRepository(conn, logger=logger).get_value(HOLIDAY_EFFICIENCY_KEY)


@dataclass(frozen=True)
class CalendarNormalizationContext:
    """日历归一化要用的已读配置。假期默认效率保留存储原值，在新建假期没填效率、第一次要用它时解析一次：
    这项配置缺失或无效，只拒绝真正要用它的那一天。"""

    holiday_efficiency_value: Optional[str]

    @cached_property
    def holiday_efficiency_bp(self) -> int:
        value = self.holiday_efficiency_value
        efficiency_bp: int = coerce_config_field(HOLIDAY_EFFICIENCY_KEY, value, missing=(value is None))
        return efficiency_bp


@dataclass(frozen=True)
class WorkCalendarNormalizationContext(CalendarNormalizationContext):
    """全局工作日历归一化另要全局默认工作时段：``default_periods`` 是读取时已解码并校验的默认时段
    （``CalendarDefaultsSnapshot.facts``，库里没有这行时是内置默认时段），新建工作日没给时段时取用。"""

    default_periods: PeriodFacts


class CalendarAdmin:
    """全局与个人日历的领域行装配，并持有两份日历仓储供写入方落库。

    ``calendar_payload`` 是入口已准入、已映射成日历领域列的字段，必带类型 ``day_type``：没给的效率与许可按新建默认
    推导；时段只认 ``periods_json``（个人日历必有，全局日历没给时新建工作日取默认时段、假期为空）。"""

    def __init__(self, conn, logger):
        self.repo = CalendarRepository(conn, logger=logger)
        self.operator_calendar_repo = OperatorCalendarRepository(conn, logger=logger)

    @staticmethod
    def _common_fields(calendar_payload: Dict[str, Any], context: CalendarNormalizationContext) -> Dict[str, Any]:
        """全局与个人日历共用的字段装配：消费已准入字段并补齐新建省略项默认推导。"""
        day_type = calendar_payload["day_type"]
        raw_efficiency_bp = calendar_payload.get("efficiency_bp")
        if raw_efficiency_bp is None:
            efficiency_bp = (EFFICIENCY_BP_SCALE if day_type == CalendarDayType.WORKDAY.value
                             else context.holiday_efficiency_bp)
        else:
            efficiency_bp = raw_efficiency_bp
        raw_allow_normal = calendar_payload.get("allow_normal")
        raw_allow_urgent = calendar_payload.get("allow_urgent")
        return {
            "date": calendar_payload["date"],
            "day_type": day_type,
            "efficiency_bp": efficiency_bp,
            "allow_normal": YesNo.YES.value if raw_allow_normal is None else raw_allow_normal,
            "allow_urgent": YesNo.YES.value if raw_allow_urgent is None else raw_allow_urgent,
            "remark": calendar_payload.get("remark"),
        }

    def build_work_calendar_from_payload(
        self,
        calendar_payload: Dict[str, Any],
        *,
        context: WorkCalendarNormalizationContext,
    ) -> WorkCalendar:
        fields = self._common_fields(calendar_payload, context)
        if "periods_json" in calendar_payload:
            periods_json = calendar_payload["periods_json"]
        elif fields["day_type"] == CalendarDayType.WORKDAY.value:
            periods_json = context.default_periods.periods_json
        else:
            periods_json = "[]"
        return WorkCalendar(periods_json=periods_json, **fields)

    def build_operator_calendar_from_payload(
        self,
        calendar_payload: Dict[str, Any],
        *,
        context: CalendarNormalizationContext,
    ) -> OperatorCalendar:
        fields = self._common_fields(calendar_payload, context)
        return OperatorCalendar(operator_id=calendar_payload["operator_id"],
                                periods_json=calendar_payload["periods_json"], **fields)
