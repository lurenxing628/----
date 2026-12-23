"""Calendar raw rows as the calendar context of one ``CMD_PROJECT``, ``CMD_EVALUATE``, ``CMD_PREFLIGHT`` or
``CMD_SOLVE`` frame (``CalendarContextEncoder``), and the captured calendar tables those frames are built from.

The encoder and the downtime rows (``directory_downtimes``, ``horizon_downtimes``) are the single place a calendar's raw
rows become wire fields: dates become epoch days (a stored date that names no day applies to none), rows outside the
frame's horizon (a ``CMD_PREFLIGHT`` frame sends its directory machines' downtimes whole) and resources outside its
directory are left out,
stored periods are decoded once per text (``PeriodFactsCache``; a corrupt one is a 500), and a shift binding that
cannot be applied (profile missing or inactive, anchor unreadable, rotation days incomplete) is sent as
``CAL_SHIFT_INVALID`` rather than as a partial profile.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from typing import Any, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from core.infrastructure.wire_codec import (
    CAL_RESOURCE_ACTIVE,
    CAL_RESOURCE_INACTIVE,
    CAL_RESOURCE_MISSING,
    CAL_SHIFT_INVALID,
    CAL_SHIFT_NONE,
    CAL_SHIFT_PROFILE,
    CalGlobalDayRow,
    CalMachineRow,
    CalOperatorRow,
    CalPeriodRow,
    CalPeriodSetRow,
    CalPersonalDayRow,
    CalShiftDayRow,
    CalShiftProfileRow,
    DowntimeInputRow,
)
from core.models.calendar_periods import BUILTIN_DEFAULT_PERIOD_FACTS, PeriodFacts, PeriodFactsCache
from core.models.duration import DAY_US
from core.models.enums import CalendarDayType, YesNo
from core.shared.stored_dates import stored_day

from .calendar_days import epoch_day
from .project_frame import CalendarEncoder

#: 日历上下文从捕获读的表：读事务里先读完它们，封存后的捕获照样能为任一帧编日历上下文。
CAPTURE_CALENDAR_TABLES = (
    "WorkbenchCalendarDefaults",
    "WorkCalendar",
    "OperatorCalendar",
    "WorkbenchOperatorProfiles",
    "WorkbenchShiftProfiles",
    "WorkbenchShiftPatternDays",
)


class CalendarRows(NamedTuple):
    """One calendar context's raw rows. ``operator_shifts`` maps an operator to its bound shift profile id (or None);
    ``machines``/``operators`` are the resource records by id; ``downtimes`` may include cancelled rows."""

    defaults: Sequence[Mapping[str, Any]]
    global_days: Sequence[Mapping[str, Any]]
    personal_days: Sequence[Mapping[str, Any]]
    operator_shifts: Mapping[str, Optional[str]]
    shift_profiles: Mapping[str, Mapping[str, Any]]
    shift_patterns: Sequence[Mapping[str, Any]]
    machines: Mapping[str, Mapping[str, Any]]
    operators: Mapping[str, Mapping[str, Any]]
    downtimes: Sequence[Mapping[str, Any]]


def _resource_state(record: Optional[Mapping[str, Any]]) -> int:
    if record is None:
        return CAL_RESOURCE_MISSING
    return CAL_RESOURCE_ACTIVE if record["status"] == "active" else CAL_RESOURCE_INACTIVE


def _operator_row(record: Optional[Mapping[str, Any]], binding: int, profile_index: int) -> CalOperatorRow:
    if record is None:
        return CalOperatorRow(CAL_RESOURCE_MISSING, binding, profile_index, 0)
    state = CAL_RESOURCE_ACTIVE if record["status"] == "active" else CAL_RESOURCE_INACTIVE
    return CalOperatorRow(state, binding, profile_index, record["max_concurrent_machines"])


def static_operator_row(record: Optional[Mapping[str, Any]]) -> CalOperatorRow:
    """静态人员目录行（不绑班次）：存在时带状态与同时看机上限，缺失为 Missing/0。"""
    return _operator_row(record, CAL_SHIFT_NONE, 0)


def _day_flags(row: Mapping[str, Any]) -> Tuple[bool, bool, bool, int]:
    return (
        row["day_type"] == CalendarDayType.HOLIDAY.value,
        row["allow_normal"] == YesNo.YES.value,
        row["allow_urgent"] == YesNo.YES.value,
        row["efficiency_bp"],
    )


class CalendarContextEncoder:
    """``rows`` as the calendar context of the frames it encodes: a ``CMD_PROJECT`` frame's ``CalendarEncoder`` on its
    key tables, a ``CMD_EVALUATE`` / ``CMD_PREFLIGHT`` frame's ``encode`` on its own directories (that frame encodes its
    downtimes with ``horizon_downtimes`` / ``directory_downtimes``). What no frame changes is
    read once here, so one encoder serves every frame of its rows: each day row's epoch day and each applicable shift
    profile's anchor and rotation days. Stored periods are decoded through ``periods`` when a frame first needs them
    (a corrupt one fails that frame), a cache the caller may share across frames and with the periods it admits
    itself. After a call ``period_sets`` are the period facts behind each period set index that frame's policy rows
    name."""

    def __init__(self, rows: CalendarRows, periods: PeriodFactsCache) -> None:
        self.rows = rows
        self.periods = periods
        self.period_sets: List[PeriodFacts] = []
        self._global_days = _dated(rows.global_days)
        self._personal_days = _dated(rows.personal_days)
        pattern_days: Dict[str, Dict[int, Mapping[str, Any]]] = defaultdict(dict)
        for row in rows.shift_patterns:
            pattern_days[row["profile_id"]][row["day_offset"]] = row
        # 能套用的班次档：轮换表头与按偏移排好的班次日行；停用、锚日读不出或轮换日不齐的档不在其中，绑它的人员按失效处理。
        self._shifts: Dict[str, Tuple[CalShiftProfileRow, List[Mapping[str, Any]]]] = {}
        for profile_id, profile in rows.shift_profiles.items():
            days = pattern_days[profile_id]
            anchor = _shift_anchor(profile, days)
            if anchor is not None:
                self._shifts[profile_id] = (
                    CalShiftProfileRow(epoch_day(anchor), profile["cycle_days"]),
                    [days[offset] for offset in range(profile["cycle_days"])],
                )

    def __call__(
        self, first_day: int, last_day: int, machine_keys: Sequence[str], operator_keys: Sequence[str]
    ) -> Dict[str, Any]:
        """``CalendarEncoder``：按永久键表的顺序编号，停机取 ``rows`` 自带的、与视界相交的行（``horizon_downtimes``）。"""
        machines = _directory(machine_keys)
        return {
            **self.encode(first_day, last_day, machines, _directory(operator_keys)),
            "downtimes": horizon_downtimes(self.rows.downtimes, machines, first_day, last_day),
        }

    def encode(
        self, first_day: int, last_day: int, machines: Mapping[str, int], operators: Mapping[str, int]
    ) -> Dict[str, Any]:
        """视界 ``[first_day, last_day]`` 上的日历上下文，不含停机（停机由 ``directory_downtimes`` /
        ``horizon_downtimes`` 编）。``machines`` / ``operators`` 是调用方已编好的目录（永久键 → 下标，按下标序排列）。"""
        rows, indexes = self.rows, {}
        self.period_sets = []

        def period_set(facts: PeriodFacts) -> int:
            if facts.periods_json not in indexes:
                indexes[facts.periods_json] = len(self.period_sets)
                self.period_sets.append(facts)
            return indexes[facts.periods_json]

        def stored(row: Mapping[str, Any]) -> int:
            return period_set(self.periods.get(row["periods_json"]))

        default = next(iter(rows.defaults), None)
        default_set = period_set(
            BUILTIN_DEFAULT_PERIOD_FACTS if default is None else self.periods.get(default["periods_json"])
        )
        global_days = []
        for day, row in self._global_days:
            if first_day <= day <= last_day:
                global_days.append(CalGlobalDayRow(day, *_day_flags(row), stored(row)))
        global_days.sort()
        personal_days = []
        for day, row in self._personal_days:
            if row["operator_id"] in operators and first_day <= day <= last_day:
                personal_days.append(
                    CalPersonalDayRow(operators[row["operator_id"]], day, *_day_flags(row), stored(row))
                )
        personal_days.sort()
        profiles: Dict[str, int] = {}
        shift_profiles: List[CalShiftProfileRow] = []
        shift_days: List[CalShiftDayRow] = []
        calendar_operators = []
        for key in operators:
            profile_id = rows.operator_shifts.get(key)
            binding, profile_index = CAL_SHIFT_NONE, 0
            if profile_id is not None:
                binding = CAL_SHIFT_INVALID
                shift = self._shifts.get(profile_id)
                if shift is not None:
                    if profile_id not in profiles:
                        header, pattern = shift
                        profiles[profile_id] = len(shift_profiles)
                        shift_profiles.append(header)
                        shift_days.extend(CalShiftDayRow(stored(row)) for row in pattern)
                    binding, profile_index = CAL_SHIFT_PROFILE, profiles[profile_id]
            calendar_operators.append(_operator_row(rows.operators.get(key), binding, profile_index))
        return {
            "cal_first_day": first_day,
            "cal_last_day": last_day,
            "cal_default_period_set": default_set,
            "cal_period_sets": [CalPeriodSetRow(len(facts.offsets)) for facts in self.period_sets],
            "cal_periods": [CalPeriodRow(lo, hi) for facts in self.period_sets for lo, hi in facts.offsets],
            "cal_global_days": global_days,
            "cal_personal_days": personal_days,
            "cal_shift_profiles": shift_profiles,
            "cal_shift_days": shift_days,
            "cal_machines": [CalMachineRow(_resource_state(rows.machines.get(key))) for key in machines],
            "cal_operators": calendar_operators,
        }


def _directory(keys: Sequence[str]) -> Dict[str, int]:
    return {key: index for index, key in enumerate(keys)}


def directory_downtimes(rows: Iterable[Mapping[str, Any]], machines: Mapping[str, int]) -> List[DowntimeInputRow]:
    """有效停机里落在目录机台上的行，按目录下标编成线上行（不裁剪）。"""
    return [
        DowntimeInputRow(machines[row["machine_id"]], row["start_us"], row["end_us"], 0)
        for row in rows
        if row["status"] == "active" and row["machine_id"] in machines
    ]


def horizon_downtimes(
    rows: Iterable[Mapping[str, Any]], machines: Mapping[str, int], first_day: int, last_day: int
) -> List[DowntimeInputRow]:
    """``directory_downtimes`` 只取与视界 ``[first_day, last_day]`` 相交的行（不裁剪）。"""
    low, high = first_day * DAY_US, (last_day + 1) * DAY_US
    return directory_downtimes((row for row in rows if row["start_us"] < high and row["end_us"] > low), machines)


def _dated(rows: Sequence[Mapping[str, Any]]) -> List[Tuple[int, Mapping[str, Any]]]:
    """Calendar day rows with the epoch day each one's stored ``date`` text names. Live reads and saved archives both
    hand the column as stored; ``stored_day`` reads it by the stored-day rule the data overview reports 日历日期无效 by,
    and a row whose date names no day applies to no day, as in the scheduling engine."""
    dated = []
    for row in rows:
        day = stored_day(row["date"])
        if day is not None:
            dated.append((epoch_day(day), row))
    return dated


def _shift_anchor(profile: Mapping[str, Any], days: Mapping[int, Mapping[str, Any]]) -> Optional[date]:
    """The anchor day of an existing bound shift profile the calendar can apply, or None: it must be active, its anchor
    must be a stored day, and it must have exactly one pattern day for each rotation offset."""
    if profile["status"] != "active" or sorted(days) != list(range(profile["cycle_days"])):
        return None
    return stored_day(profile["anchor_date"])


def unread_calendar_encoder(
    machines: Mapping[str, Mapping[str, Any]],
    operators: Mapping[str, Mapping[str, Any]],
) -> CalendarEncoder:
    """未读日历上下文编码器：动态日历字段留空，按静态设备/人员目录顺序带出状态与人员最大同时看机数。"""

    def encode(
        _first_day: int, _last_day: int, machine_keys: Sequence[str], operator_keys: Sequence[str]
    ) -> Dict[str, Any]:
        return {
            "cal_unread": True,
            "cal_machines": [CalMachineRow(_resource_state(machines.get(key))) for key in machine_keys],
            "cal_operators": [static_operator_row(operators.get(key)) for key in operator_keys],
        }

    return encode


def facts_calendar_encoder(
    sources: Mapping[str, Any],
    *,
    machines: Optional[Mapping[str, Mapping[str, Any]]] = None,
    operators: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> CalendarContextEncoder:
    """The calendar context of read ``CalendarFacts`` rows (``calendar`` plus ``resources`` or ``resource_states``);
    callers that already indexed ``machines``/``operators`` by id pass them to avoid rebuilding the dicts."""
    return CalendarContextEncoder(
        CalendarRows(
            defaults=sources["defaults"],
            global_days=sources["global"],
            personal_days=sources["personal"],
            operator_shifts={row["operator_id"]: row["shift_profile_id"] for row in sources["profiles"]},
            shift_profiles={row["profile_id"]: row for row in sources["shift_profiles"]},
            shift_patterns=sources["patterns"],
            machines=machines if machines is not None else {row["machine_id"]: row for row in sources["machines"]},
            operators=operators if operators is not None else {row["operator_id"]: row for row in sources["operators"]},
            downtimes=sources["downtimes"],
        ),
        PeriodFactsCache(),
    )
