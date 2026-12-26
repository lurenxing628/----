"""工作日历的管理侧：全局与个人日历的领域行装配（新建时省略项的默认推导）。

类型与许可只收存储代号（workday/holiday、yes/no），界面和文件的叫法由各自入口先翻成代号；工作时段由入口准入成
``PeriodFacts`` 后以存储文本 ``periods_json`` 交进来，这里不再解析时段。排产怎样消费日历归求解内核，不在这里。
"""

from __future__ import annotations

from typing import Any, Dict

from core.models.calendar import OperatorCalendar, WorkCalendar
from core.models.calendar_periods import PeriodFacts
from core.models.duration import EFFICIENCY_BP_SCALE
from core.models.enums import CalendarDayType, YesNo
from core.models.schedule_config_runtime_snapshot import HOLIDAY_DEFAULT_EFFICIENCY_BP
from data.repositories.calendar_repo import CalendarRepository
from data.repositories.operator_calendar_repo import OperatorCalendarRepository


class CalendarAdmin:
    """全局与个人日历的领域行装配，并持有两份日历仓储供写入方落库。

    ``calendar_payload`` 是入口已准入、已映射成日历领域列的字段，必带类型 ``day_type``：没给的效率与许可按新建默认
    推导（工作日默认 100%，假期默认静态值 8000 bp）；时段只认 ``periods_json``（个人日历必有，全局日历没给时新建
    工作日取默认时段、假期为空）。"""

    def __init__(self, conn, logger):
        self.repo = CalendarRepository(conn, logger=logger)
        self.operator_calendar_repo = OperatorCalendarRepository(conn, logger=logger)

    @staticmethod
    def _common_fields(calendar_payload: Dict[str, Any]) -> Dict[str, Any]:
        """全局与个人日历共用的字段装配：消费已准入字段并补齐新建省略项默认推导。"""
        day_type = calendar_payload["day_type"]
        raw_efficiency_bp = calendar_payload.get("efficiency_bp")
        if raw_efficiency_bp is None:
            efficiency_bp = (
                EFFICIENCY_BP_SCALE if day_type == CalendarDayType.WORKDAY.value else HOLIDAY_DEFAULT_EFFICIENCY_BP
            )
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
        default_periods: PeriodFacts,
    ) -> WorkCalendar:
        fields = self._common_fields(calendar_payload)
        if "periods_json" in calendar_payload:
            periods_json = calendar_payload["periods_json"]
        elif fields["day_type"] == CalendarDayType.WORKDAY.value:
            periods_json = default_periods.periods_json
        else:
            periods_json = "[]"
        return WorkCalendar(periods_json=periods_json, **fields)

    def build_operator_calendar_from_payload(self, calendar_payload: Dict[str, Any]) -> OperatorCalendar:
        fields = self._common_fields(calendar_payload)
        return OperatorCalendar(
            operator_id=calendar_payload["operator_id"], periods_json=calendar_payload["periods_json"], **fields
        )
