"""日历日位（``BIT_CALENDAR_DAYS``）的宿主侧：在一帧里登记策略查询与投影查询，帧跑完后按查询顺序一次切出逐日结果。

策略查询给出主体在若干策略日上的日期键配置（日类型、效率、许可、时段集下标、按配置分钟截断的班次窗），要时再附归属工时；
投影查询给出主体在一个窗口上逐自然日的投影（6 项容量、停机两项，要明细时还有本日班段与停机）。内核不回传日期与起止，
自然日由窗口按零点切分推出；时长一律是整数微秒，有效量是微秒 × 效率万分比，跨资源、跨日合计都在这里用任意精度整数做，
公开出口才换成小时。
"""

from __future__ import annotations

from datetime import date
from fractions import Fraction
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple

from core.infrastructure.kernel_session import KernelProtocolError
from core.infrastructure.wire_codec import (
    BIT_CALENDAR_DAYS,
    CAL_PROV_DOMAIN_DEFAULT,
    CAL_PROV_DOMAIN_DEFAULT_SHIFT,
    CAL_PROV_PERSONAL,
    CAL_PROV_WORK_CALENDAR,
    CAL_PROV_WORK_CALENDAR_SHIFT,
    CAL_SUBJECT_GLOBAL,
    CAL_SUBJECT_MACHINE,
    CAL_SUBJECT_OPERATOR,
    CalDayPolicyQueryRow,
    CalDayProjectionQueryRow,
    ProjectResponse,
)
from core.models.duration import DAY_US, EFFICIENCY_BP_SCALE, HOUR_US, bp_to_ratio, us_to_hours
from core.models.workbench_capacity_issues import issue
from core.shared.local_datetime import us_to_datetime, us_to_iso

from .project_frame import ProjectFrame

_EPOCH_ORDINAL = date(1970, 1, 1).toordinal()
_KINDS = {"global": CAL_SUBJECT_GLOBAL, "machine": CAL_SUBJECT_MACHINE, "operator": CAL_SUBJECT_OPERATOR}
PROVENANCES = {
    CAL_PROV_WORK_CALENDAR: "work_calendar",
    CAL_PROV_DOMAIN_DEFAULT: "domain_default",
    CAL_PROV_WORK_CALENDAR_SHIFT: "work_calendar_operator_shift",
    CAL_PROV_DOMAIN_DEFAULT_SHIFT: "domain_default_operator_shift",
    CAL_PROV_PERSONAL: "personal_calendar",
}
MEASURES = (
    "available_hours",
    "effective_hours",
    "normal_available_hours",
    "normal_effective_hours",
    "urgent_available_hours",
    "urgent_effective_hours",
)
BASES = {
    "global": "global_calendar",
    "machine": "global_calendar_machine_availability",
    "operator": "personal_or_operator_shift_calendar",
}


def epoch_day(day: date) -> int:
    return day.toordinal() - _EPOCH_ORDINAL


def epoch_date(day: int) -> date:
    return date.fromordinal(day + _EPOCH_ORDINAL)


def scaled_hours(scaled: int) -> float:
    """微秒 × 效率万分比的公开小时数：最接近精确值的 ``float``。"""
    return float(Fraction(scaled, HOUR_US * EFFICIENCY_BP_SCALE))


class Capacity(NamedTuple):
    """可用量（微秒）与有效量（微秒 × 万分比）：任一许可、普通件许可、急件许可各一对。"""

    available_us: int = 0
    effective_scaled: int = 0
    normal_available_us: int = 0
    normal_effective_scaled: int = 0
    urgent_available_us: int = 0
    urgent_effective_scaled: int = 0

    def hours(self) -> Dict[str, float]:
        """六项公开容量（小时）。"""
        return {
            "available_hours": us_to_hours(self.available_us),
            "effective_hours": scaled_hours(self.effective_scaled),
            "normal_available_hours": us_to_hours(self.normal_available_us),
            "normal_effective_hours": scaled_hours(self.normal_effective_scaled),
            "urgent_available_hours": us_to_hours(self.urgent_available_us),
            "urgent_effective_hours": scaled_hours(self.urgent_effective_scaled),
        }


def capacity_sum(items: Sequence[Capacity]) -> Capacity:
    return Capacity(*(sum(values) for values in zip(Capacity(), *items)))


class DayPolicy(NamedTuple):
    """策略日的日期键配置；失效日只有 ``state``。``period_set`` 是本帧日历上下文的时段集下标，周末领域默认没有。"""

    day: int
    state: int
    day_type: int
    eff_bp: int
    allow_normal: bool
    allow_urgent: bool
    period_set: Optional[int]
    windows: Tuple[Tuple[int, int], ...]


class Piece(NamedTuple):
    """跨夜覆盖后的一段有效班段（含两类许可都关的段），``policy_day`` 是它所属的策略日。"""

    start_us: int
    end_us: int
    policy_day: int
    eff_bp: int
    allow_normal: bool
    allow_urgent: bool
    provenance: str


class NaturalDay(NamedTuple):
    """窗口裁到自然日 ``day`` 的一段 ``[start_us, end_us)``（点窗口是一个零长日）。``piece_count``/``downtime_count`` 恒是
    本日班段与停机段的真实段数，``pieces``/``downtimes`` 只在要明细的帧里有（``CalendarDayResult.detailed``）。
    ``known`` 只管整日：未知日（当日策略失效或资源缺失）的容量为零、不作数，但前一日有效班次跨入当日的尾段仍是已证
    班段，照样计入段数与明细。"""

    day: int
    start_us: int
    end_us: int
    known: bool
    piece_count: int
    downtime_count: int
    capacity: Capacity
    downtime_scope_us: int
    downtime_available_us: int
    pieces: Tuple[Piece, ...]
    downtimes: Tuple[Tuple[int, int], ...]


class WindowProjection(NamedTuple):
    """一个主体在一个窗口上的逐自然日投影；明细只在要明细的帧里有。"""

    days: Tuple[NaturalDay, ...]

    @property
    def complete(self) -> bool:
        return all(day.known for day in self.days)

    def first_unknown(self) -> Optional[NaturalDay]:
        return next((day for day in self.days if not day.known), None)

    def totals(self) -> Capacity:
        """已知日的容量合计。"""
        return capacity_sum([day.capacity for day in self.days if day.known])

    def downtime_totals(self) -> Tuple[int, int]:
        """已知日停机两项的合计：停机覆盖时长、停机扣掉的可用时长。"""
        known = [day for day in self.days if day.known]
        return sum(day.downtime_scope_us for day in known), sum(day.downtime_available_us for day in known)

    def merged_pieces(self) -> List[Piece]:
        """全部自然日的已证班段（含未知日上前一日跨入的尾段），跨零点拆开的同策略日相接段拼回一段。"""
        merged: List[Piece] = []
        for day in self.days:
            for piece in day.pieces:
                if merged and merged[-1].end_us == piece.start_us and merged[-1].policy_day == piece.policy_day:
                    merged[-1] = merged[-1]._replace(end_us=piece.end_us)
                else:
                    merged.append(piece)
        return merged

    def merged_downtimes(self) -> List[Tuple[int, int]]:
        """全部自然日回传的停机段，跨零点拆开的相接段拼回一段。"""
        merged: List[Tuple[int, int]] = []
        for day in self.days:
            for low, high in day.downtimes:
                if merged and merged[-1][1] == low:
                    merged[-1] = (merged[-1][0], high)
                else:
                    merged.append((low, high))
        return merged


def natural_day_bounds(start_us: int, end_excl_us: int) -> List[Tuple[int, int, int]]:
    """窗口 ``[start_us, end_excl_us)`` 按零点切成的 ``(纪元日, 起, 止)``；点窗口给一个零长日。"""
    bounds = []
    day, low = start_us // DAY_US, start_us
    while True:
        high = min(end_excl_us, (day + 1) * DAY_US)
        bounds.append((day, low, high))
        if high == end_excl_us:
            return bounds
        day, low = day + 1, high


class CalendarDayResult:
    """一帧日历日位的全部结果，按登记时拿到的句柄取。``detailed`` 是这一帧要没要班段与停机明细：没要时各自然日的
    ``pieces``/``downtimes`` 是未取，不是“当日没有”。"""

    def __init__(
        self,
        policies: List[Tuple[DayPolicy, ...]],
        owned: List[Tuple[int, ...]],
        projections: List[WindowProjection],
        *,
        detailed: bool,
    ) -> None:
        self._policies, self._owned, self._projections = policies, owned, projections
        self.detailed = detailed

    def policy(self, handle: int) -> Tuple[DayPolicy, ...]:
        return self._policies[handle]

    def owned(self, handle: int) -> Tuple[int, ...]:
        """策略查询各日的归属工时（微秒）；只在要归属工时的帧里有。"""
        return self._owned[handle]

    def projection(self, handle: int) -> WindowProjection:
        return self._projections[handle]


class CalendarDayQueries:
    """一帧日历日位的唯一贡献方：各处需求先在这里登记查询，``submit`` 一次置位，帧跑完后 ``decode`` 一次切出全部结果。

    主体用 ``"global"``（键为 None）、``"machine"``、``"operator"`` 与本帧目录里的永久键指明。
    """

    def __init__(self, frame: ProjectFrame) -> None:
        self.frame = frame
        self._subjects = {"global": {None: 0}, "machine": frame.machines, "operator": frame.operators}
        self._policies: List[CalDayPolicyQueryRow] = []
        self._projections: List[CalDayProjectionQueryRow] = []
        self._bounds: List[Tuple[int, int]] = []
        self._need_pieces = False
        self._need_owned = False

    def projection(self, kind: str, key: Optional[str], start_us: int, end_excl_us: int) -> int:
        self._projections.append(
            CalDayProjectionQueryRow(_KINDS[kind], self._subjects[kind][key], self.frame.window(start_us, end_excl_us))
        )
        self._bounds.append((start_us, end_excl_us))
        return len(self._projections) - 1

    def policy(self, kind: str, key: Optional[str], first_day: int, day_count: int) -> int:
        self._policies.append(CalDayPolicyQueryRow(_KINDS[kind], self._subjects[kind][key], first_day, day_count))
        return len(self._policies) - 1

    def submit(self, *, need_pieces: bool, need_owned: bool) -> None:
        """置日历日位；归属工时要读策略日的次日，视界随之多声明一天。"""
        self._need_pieces, self._need_owned = need_pieces, need_owned
        for query in self._policies:
            self.frame.policy_days(query.first_day, query.first_day + query.day_count - 1 + int(need_owned))
        self.frame.add(
            BIT_CALENDAR_DAYS,
            cal_day_need_pieces=need_pieces,
            cal_day_need_owned=need_owned,
            cal_day_policy_queries=self._policies,
            cal_day_projection_queries=self._projections,
        )

    def decode(self, response: ProjectResponse) -> CalendarDayResult:
        """按查询顺序切开响应，末尾核对每张表恰好用完。"""
        rows, spans, owned_rows = response.cal_day_policies, response.cal_day_policy_windows, response.cal_day_owned
        policies, owned = [], []
        row = window = 0
        for query in self._policies:
            days = []
            for day in range(query.first_day, query.first_day + query.day_count):
                item = rows[row]
                days.append(
                    DayPolicy(
                        day,
                        item.state,
                        item.day_type,
                        item.eff_bp,
                        item.allow_normal,
                        item.allow_urgent,
                        item.period_set if item.has_period_set else None,
                        tuple((s.start_us, s.end_us) for s in spans[window : window + item.window_count]),
                    )
                )
                window += item.window_count
                row += 1
            policies.append(tuple(days))
            if self._need_owned:
                owned.append(tuple(r.owned_us for r in owned_rows[row - query.day_count : row]))
        natural, pieces, downtimes = response.cal_day_natural_days, response.cal_day_pieces, response.cal_day_downtimes
        projections = []
        day_row = piece = downtime = 0
        for start_us, end_excl_us in self._bounds:
            days = []
            for day, low, high in natural_day_bounds(start_us, end_excl_us):
                item = natural[day_row]
                day_pieces: Tuple[Piece, ...] = ()
                day_downtimes: Tuple[Tuple[int, int], ...] = ()
                if self._need_pieces:
                    day_pieces = tuple(
                        Piece(
                            p.start_us,
                            p.end_us,
                            p.policy_day,
                            p.eff_bp,
                            p.allow_normal,
                            p.allow_urgent,
                            PROVENANCES[p.provenance],
                        )
                        for p in pieces[piece : piece + item.piece_count]
                    )
                    day_downtimes = tuple(
                        (s.start_us, s.end_us) for s in downtimes[downtime : downtime + item.downtime_count]
                    )
                    piece += item.piece_count
                    downtime += item.downtime_count
                days.append(
                    NaturalDay(
                        day,
                        low,
                        high,
                        item.known,
                        item.piece_count,
                        item.downtime_count,
                        Capacity(
                            item.available_us,
                            item.effective_scaled,
                            item.normal_available_us,
                            item.normal_effective_scaled,
                            item.urgent_available_us,
                            item.urgent_effective_scaled,
                        ),
                        item.downtime_scope_us,
                        item.downtime_available_us,
                        day_pieces,
                        day_downtimes,
                    )
                )
                day_row += 1
            projections.append(WindowProjection(tuple(days)))
        consumed = (
            row,
            window,
            row if self._need_owned else 0,
            day_row,
            piece if self._need_pieces else 0,
            downtime if self._need_pieces else 0,
        )
        if consumed != (len(rows), len(spans), len(owned_rows), len(natural), len(pieces), len(downtimes)):
            raise KernelProtocolError("aps-solver 的日历日响应行数与登记的查询对不上")
        return CalendarDayResult(policies, owned, projections, detailed=self._need_pieces)


def unknown_day(basis: str, code: str, **fields) -> Dict[str, object]:
    """不可用的一天：六项容量未知，带一条问题；它有哪些已证班段由读取方另给。"""
    return dict(state="unavailable", basis=basis, issues=[issue(code, **fields)], **dict.fromkeys(MEASURES))


def unavailable(basis: str, code: str, **fields) -> Dict[str, object]:
    """整窗口不可用的日历：没有窗口，六项容量未知，带一条问题。"""
    return dict(unknown_day(basis, code, **fields), windows=None)


def public_piece(piece: Piece) -> Dict[str, object]:
    """班段对外：起止写成本地时刻文本，效率按比值给出。"""
    return {
        "start": us_to_iso(piece.start_us),
        "end": us_to_iso(piece.end_us),
        "policy_date": epoch_date(piece.policy_day).isoformat(),
        "allow_normal": piece.allow_normal,
        "allow_urgent": piece.allow_urgent,
        "provenance": piece.provenance,
        "efficiency": bp_to_ratio(piece.eff_bp),
    }


def piece_window(piece: Piece) -> Dict[str, object]:
    """班段的内部窗口行：起止是本地时刻，效率是万分比。"""
    return {
        "start": us_to_datetime(piece.start_us),
        "end": us_to_datetime(piece.end_us),
        "policy_date": epoch_date(piece.policy_day).isoformat(),
        "allow_normal": piece.allow_normal,
        "allow_urgent": piece.allow_urgent,
        "efficiency_bp": piece.eff_bp,
        "provenance": piece.provenance,
    }


def public_span(low: int, high: int) -> Dict[str, str]:
    return {"start": us_to_iso(low), "end": us_to_iso(high)}
