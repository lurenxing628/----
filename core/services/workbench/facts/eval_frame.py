"""一帧 ``CMD_EVALUATE``：试调拖动顺延、净调重放与草稿/候选核对共用的机人目录、日历视界与内核调用。

机台、人员与工种目录按永久键升序编号（与 ``ProjectFrame`` 同一口径），调用方经 ``machine_ref`` / ``operator_ref`` /
``work_type_ref`` 填各表的资源与工种字段；资质表由 ``qualification_fields`` 按同一目录从预检资料编出。日历上下文在
``run`` 时按本帧目录从调用方的日历来源（``EvalCalendar``）一次编出：视界覆盖每个按日历推算的起点（起点前一日至起点后
``MAX_CALENDAR_DATES - 1`` 日，与排产日历引擎单次推算看的自然日相同）与每段要落在视界里的区间（停机查询）；带顺延行的
拖动帧里后道会被推到哪一天事先不知道，视界从拖动起点取内核允许的最长跨度。只有真按日历推算的帧才读工作日历与班次，
其余帧只带目录里设备人员的在岗状态。停机只在本帧真有停机查询时由调用方读出交来，其余帧不读停机表。目录、视界与日历
编码是 ``KernelFrame``，``CMD_PREFLIGHT`` 的帧（``preflight_frame.PreflightFrame``）同用它。
"""

from __future__ import annotations

from functools import cached_property
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Sequence, Tuple

from core.infrastructure import wire_codec
from core.infrastructure.kernel_session import default_kernel_session
from core.infrastructure.wire_codec import (
    EvalRequest,
    EvalResponse,
    RcAuthorizationInputRow,
    RcMachineTypeInputRow,
    RcOperatorInputRow,
    RcSkillInputRow,
)
from core.models.calendar_periods import PeriodFactsCache
from core.models.duration import DAY_US
from core.models.workbench_load_limits import MAX_CALENDAR_DATES

from .calendar_inputs import CalendarContextEncoder, CalendarRows, horizon_downtimes
from .preflight_checks import PreflightChecks, resource_issue

#: 内核 ``calendar.AdmitEval`` 允许的最长视界跨度（含首尾两日）。
MAX_EVAL_HORIZON_DAYS = 10675

# 内核资质与身份判定码对应的预检问题码（``preflight_checks.resource_issue``）。
_QUAL_ISSUE_CODES = {
    wire_codec.VIOLATION_MACHINE_MISSING: "machine_missing",
    wire_codec.VIOLATION_OPERATOR_MISSING: "operator_missing",
    wire_codec.VIOLATION_OPERATOR_SKILL_MISSING: "operator_skill_missing",
    wire_codec.VIOLATION_MACHINE_AUTHORIZATION_MISSING: "machine_authorization_missing",
    wire_codec.VIOLATION_MACHINE_IDENTITY_MISSING: "machine_identity_missing",
    wire_codec.VIOLATION_OPERATOR_IDENTITY_MISSING: "operator_identity_missing",
}


def qual_issue(code: int) -> Dict[str, Any]:
    """内核计划资质或受保护身份判定码 ``code`` 的预检问题，与 ``PreflightChecks.resources`` /
    ``protected_resources`` 报的同码同文案。"""
    return resource_issue(_QUAL_ISSUE_CODES[code])


class EvalCalendar:
    """一次核对的日历来源，同一来源的各帧共用：``table`` 按表名读出调用方读阶段那份日历表，只在某帧真按日历推算时才读；
    ``catalogs`` 是同一份资料的设备、人员目录（``PreflightChecks.catalogs``），决定线上的资源状态。停机不进编码器，由
    ``EvalFrame.run`` 按帧交来。"""

    def __init__(
        self,
        table: Callable[[str], Sequence[Mapping[str, Any]]],
        catalogs: Mapping[str, Mapping[str, Mapping[str, Any]]],
    ) -> None:
        self._table = table
        self._catalogs = catalogs

    @cached_property
    def work(self) -> CalendarContextEncoder:
        """按日历推算的帧的日历上下文：工作日历、个人日历与班次。"""
        table, catalogs = self._table, self._catalogs
        return CalendarContextEncoder(
            CalendarRows(
                defaults=table("WorkbenchCalendarDefaults"),
                global_days=table("WorkCalendar"),
                personal_days=table("OperatorCalendar"),
                operator_shifts={
                    row["operator_id"]: row["shift_profile_id"] for row in table("WorkbenchOperatorProfiles")
                },
                shift_profiles={row["profile_id"]: row for row in table("WorkbenchShiftProfiles")},
                shift_patterns=table("WorkbenchShiftPatternDays"),
                machines=catalogs["machine"],
                operators=catalogs["operator"],
                downtimes=(),
            ),
            PeriodFactsCache(),
        )

    @cached_property
    def resources(self) -> CalendarContextEncoder:
        """不按日历推算的帧的日历上下文：内置默认时段，没有日历日与班次，只带目录里设备人员的在岗状态。"""
        catalogs = self._catalogs
        return CalendarContextEncoder(
            CalendarRows(
                defaults=(),
                global_days=(),
                personal_days=(),
                operator_shifts={},
                shift_profiles={},
                shift_patterns=(),
                machines=catalogs["machine"],
                operators=catalogs["operator"],
                downtimes=(),
            ),
            PeriodFactsCache(),
        )


class KernelFrame:
    """一帧内核请求的机人、工种目录与日历视界（``CMD_EVALUATE`` / ``CMD_PREFLIGHT`` 共用）。"""

    def __init__(
        self,
        machine_keys: Iterable[str],
        operator_keys: Iterable[str],
        work_type_keys: Iterable[str] = (),
    ) -> None:
        """``work_type_keys`` 是本帧资质查询问到的工种，只有带资质查询的帧才给。"""
        self.machines: Dict[str, int] = {key: idx for idx, key in enumerate(sorted(set(machine_keys)))}
        self.operators: Dict[str, int] = {key: idx for idx, key in enumerate(sorted(set(operator_keys)))}
        self.work_types: Dict[str, int] = {key: idx for idx, key in enumerate(sorted(set(work_type_keys)))}
        #: 本帧有按日历推算的起点（``forward_from``），日历上下文要带工作日历与班次。
        self.needs_work_calendar = False
        # 视界要覆盖的最早日与最晚日，登记查询时逐条累计（``_extend``）。
        self._needs_horizon = False
        self._low_day = self._high_day = 0

    def machine_ref(self, key: Optional[str]) -> Tuple[bool, int]:
        """线上行的 ``(has_machine, machine_idx)``：没有设备是 ``(False, 0)``。"""
        return (False, 0) if key is None else (True, self.machines[key])

    def operator_ref(self, key: Optional[str]) -> Tuple[bool, int]:
        """线上行的 ``(has_operator, operator_idx)``：没有人员是 ``(False, 0)``。"""
        return (False, 0) if key is None else (True, self.operators[key])

    def work_type_ref(self, key: Optional[str]) -> Tuple[bool, int]:
        """资质查询的 ``(has_work_type, work_type_idx)``：没有工种是 ``(False, 0)``。"""
        return (False, 0) if key is None else (True, self.work_types[key])

    def forward_from(self, start_us: int) -> None:
        """声明本帧要从 ``start_us`` 起按日历推算。"""
        day = start_us // DAY_US
        self._extend(day, day + MAX_CALENDAR_DATES - 1)
        self.needs_work_calendar = True

    def cover(self, start_us: int, end_us: int) -> None:
        """声明区间 ``[start_us, end_us)`` 要落在日历视界内（停机查询）；只打开视界，不要工作日历。"""
        self._extend(start_us // DAY_US, (end_us - 1) // DAY_US)

    def _extend(self, low_day: int, high_day: int) -> None:
        if self._needs_horizon:
            self._low_day, self._high_day = min(self._low_day, low_day), max(self._high_day, high_day)
        else:
            self._needs_horizon, self._low_day, self._high_day = True, low_day, high_day

    def _horizon(self) -> Tuple[int, int]:
        """首日是最早的推算起点或区间首日的前一日，末日到最晚起点后 ``MAX_CALENDAR_DATES - 1`` 日与最晚区间末日为止。
        本帧不按日历推算、也没有区间时，日历上下文只占纪元首日。"""
        if not self._needs_horizon:
            return 0, 0
        return self._low_day - 1, self._high_day

    def calendar_fields(self, calendar: EvalCalendar) -> Dict[str, Any]:
        """按本帧目录从 ``calendar`` 编出的机人数与日历上下文（本帧按日历推算时带工作日历与班次），不含停机。"""
        first_day, last_day = self._horizon()
        encoder = calendar.work if self.needs_work_calendar else calendar.resources
        return {
            "machine_count": len(self.machines),
            "operator_count": len(self.operators),
            **encoder.encode(first_day, last_day, self.machines, self.operators),
        }


class EvalFrame(KernelFrame):
    def __init__(
        self,
        mode: int,
        machine_keys: Iterable[str],
        operator_keys: Iterable[str],
        work_type_keys: Iterable[str] = (),
    ) -> None:
        super().__init__(machine_keys, operator_keys, work_type_keys)
        self.mode = mode
        self._cascading = False

    def cascade_from(self, start_us: int) -> None:
        """声明本帧带顺延行、拖动行从 ``start_us`` 起估时：同批后道的推算都不早于拖动行的完工，被推到哪一天事先不知道，
        视界从这里取内核允许的最长跨度。"""
        self.forward_from(start_us)
        self._cascading = True

    def _horizon(self) -> Tuple[int, int]:
        """带顺延行的帧从首日取最长跨度，其余帧同 ``KernelFrame``。"""
        first_day, last_day = super()._horizon()
        if self._cascading:
            return first_day, first_day + MAX_EVAL_HORIZON_DAYS - 1
        return first_day, last_day

    def run(
        self, calendar: EvalCalendar, *, downtimes: Sequence[Mapping[str, Any]] = (), **fields: Any
    ) -> EvalResponse:
        """按本帧目录从 ``calendar`` 编出日历上下文与视界里的 ``downtimes``（停机原始行，只有带停机查询的帧才交），
        连同 ``fields`` 一次调内核。"""
        downtime_rows = horizon_downtimes(downtimes, self.machines, *self._horizon())
        return default_kernel_session().evaluate(
            EvalRequest(mode=self.mode, **self.calendar_fields(calendar), downtimes=downtime_rows, **fields)
        )


def qualification_fields(checks: PreflightChecks, frame: KernelFrame, *, planned_qual: bool) -> Dict[str, Any]:
    """本帧目录内的资质四表，按线上要求严格升序：设备能做的工种与人员技能只编本帧工种目录里的工种（资质查询只问这些），
    人员设备授权只编两端都在目录里的；人员技能声明逐个目录人员一行，不在资料里的人员（已删除）记未声明，内核先按其不在岗
    判定。``CMD_EVALUATE`` 只有计划资质查询读三表与技能声明：``planned_qual`` 为假（本帧没有计划资质查询）时不读资料、
    三表为空，技能声明仍逐个目录人员一行（内核要它与人员目录等长）；``CMD_PREFLIGHT`` 建候选池恒要完整四表。"""
    if not planned_qual:
        return {
            "qual_machine_types": [],
            "qual_authorizations": [],
            "qual_operators": [RcOperatorInputRow(False) for _ in frame.operators],
            "qual_skills": [],
        }
    work_types = frame.work_types
    qualifications = checks.qualifications
    return {
        "qual_machine_types": sorted(
            RcMachineTypeInputRow(idx, work_types[op_type_id])
            for key, idx in frame.machines.items()
            for op_type_id in checks.machine_types.get(key, ())
            if op_type_id in work_types
        ),
        "qual_authorizations": sorted(
            RcAuthorizationInputRow(frame.operators[operator_id], frame.machines[machine_id])
            for operator_id, machine_id in checks.links
            if operator_id in frame.operators and machine_id in frame.machines
        ),
        "qual_operators": [RcOperatorInputRow(qualifications.get(key) is not None) for key in frame.operators],
        "qual_skills": sorted(
            RcSkillInputRow(idx, work_types[op_type_id])
            for key, idx in frame.operators.items()
            for op_type_id in qualifications.get(key) or ()
            if op_type_id in work_types
        ),
    }
