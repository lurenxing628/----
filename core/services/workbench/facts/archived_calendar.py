"""Saved calendar facts projected by the solver's calendar kernel.

``tables`` names the rows of each of ``CALENDAR_TABLES``: a run or trial archive's own copy
(``archived_calendar_tables``) or this transaction's current reads, whose public source metadata
names the window they were read for (``coverage``). Nothing is read from a connection or
filled from a current resource/calendar directory.

A projection is part of one ``CMD_PROJECT`` frame: the frame's machine and operator directory are the archive's
entity keys (``saved_id``, ``frame_keys``), its calendar context is ``calendar_encoder()``, ``contribute`` registers
the window queries and ``handle.read`` turns the frame's calendar-day result into per-resource natural-day calendars.
``project`` runs such a frame on its own.

What a calendar carries is the frame's: a frame that asked for pieces (``CalendarDayResult.detailed``) gives every
day its six measures (unknown on an unknown day) and proven windows (``known_windows``), every known resource day its
downtime hours and windows, and the window its six measures and ``windows``/``known_windows``. One that did not, read
for day states only, gives every day and the window their states, issues and identity alone: no measure, downtime or
window key at all, never an empty list standing for a day without shifts. Day states and issues are the same either
way.
"""

from datetime import datetime, timedelta
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from core.models.calendar_periods import PeriodFactsCache
from core.models.duration import bp_to_ratio, us_to_hours
from core.models.workbench_capacity_issues import issue
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_CALENDAR_DATES
from core.shared.local_datetime import datetime_to_us, us_to_datetime

from .calendar_days import (
    BASES,
    MEASURES,
    CalendarDayQueries,
    CalendarDayResult,
    NaturalDay,
    WindowProjection,
    epoch_date,
    natural_day_bounds,
    piece_window,
    unknown_day,
)
from .calendar_inputs import CalendarContextEncoder, CalendarRows
from .production_capture import table_rows
from .project_frame import ProjectFrame
from .resource_intervals import KINDS

CALENDAR_TABLES = (
    "SchemaVersion",
    "WorkbenchEntityRefs",
    "Machines",
    "Operators",
    "MachineDowntimes",
    "WorkCalendar",
    "OperatorCalendar",
    "WorkbenchOperatorProfiles",
    "WorkbenchShiftProfiles",
    "WorkbenchShiftPatternDays",
    "WorkbenchCalendarDefaults",
)


def archived_calendar_tables(archive):
    """The calendar tables of an admitted archive, or of its saved calendar part, with named rows."""
    return {name: table_rows(archive, name) for name in CALENDAR_TABLES}


def captured_calendar_tables(capture):
    """The calendar tables of an admitted archive's decoded capture (``FactsCaptureBase.table``), the same named rows
    ``archived_calendar_tables`` reads back from the calendar part a run saved of it: its permanent refs are those of
    the resources whose calendars are read (``KINDS``)."""
    tables = {name: capture.table(name) for name in CALENDAR_TABLES}
    tables["WorkbenchEntityRefs"] = [row for row in tables["WorkbenchEntityRefs"] if row["kind"] in KINDS]
    return tables


def _bounds(low: datetime, high: datetime):
    """The window ``[low, high]`` a calendar is projected over; a point window (``low == high``) keeps its day."""
    if low > high:
        raise WorkbenchCommandRejected("invalid_input", "资源比较时段的结束不能早于开始。", 422)
    last = (high - timedelta(microseconds=1)).date() if low < high else low.date()
    if (last - low.date()).days + 1 > MAX_CALENDAR_DATES:
        raise WorkbenchCommandRejected("invalid_input", "资源比较时段超过 3660 天，请缩小时间范围。", 422)
    return low, high


def planned_machine_span(
    source: str, machine_id: Optional[str], start: datetime, end: datetime, *, completed: bool
) -> Optional[Tuple[str, datetime, datetime]]:
    """The machine span ``(machine_id, start, end)`` an arrangement plans and every check proves against downtime, or
    None: only a positive-length internal arrangement on a machine that is not a completed actual (history, not a
    plan) has one; external work and point events occupy no machine time, a point still checks its shift."""
    if completed or source != "internal" or machine_id is None or start >= end:
        return None
    return machine_id, start, end


def _unknown_day(basis: str, code: str, *, detailed: bool, **fields) -> Dict[str, Any]:
    """An unknown natural day with its one issue: a detailed one has its six measures unknown (``unknown_day``), one
    read for day states only has no measure key, as no day of such a read has."""
    if detailed:
        return unknown_day(basis, code, **fields)
    return {"state": "unavailable", "basis": basis, "issues": [issue(code, **fields)]}


def _aggregate(days, basis, source, projection: Optional[WindowProjection], *, detailed: bool):
    """A window's natural days as one calendar. A detailed one has its six measures, the exact sums of the known days
    given only when every day is known, and every day's proven windows in order (``known_windows``, an unknown day's
    included) with, only when every day is known, the window's ``windows``."""
    known = sum(day["state"] == "available" for day in days)
    complete = known == len(days)
    result = {
        "state": "available" if complete else "partial" if known else "unavailable",
        "basis": basis,
        "days": days,
        "known_days": known,
        "unknown_days": len(days) - known,
        "source": source,
    }
    if detailed:
        known_windows = [window for day in days for window in day["known_windows"]]
        result.update(windows=known_windows if complete else None, known_windows=known_windows)
        result.update(projection.totals().hours() if complete and projection is not None else dict.fromkeys(MEASURES))
    issues, seen = [], set()
    for day in days:
        for item in day["issues"]:
            key = (item["code"], item.get("policy_date"), item.get("missing_fact"))
            if key not in seen:
                issues.append(item)
                seen.add(key)
    result["issues"] = issues
    return result


def _day_fields(day: NaturalDay, basis: str, *, detailed: bool) -> Dict[str, Any]:
    """A known natural day, or an unknown day's ``calendar_invalid``; a detailed day also has its measures and proven
    windows (an unknown day's are the pieces a previous day's valid shift carries into it)."""
    if day.known:
        fields: Dict[str, Any] = {"state": "available", "basis": basis, "issues": []}
    else:
        fields = _unknown_day(basis, "calendar_invalid", detailed=detailed, policy_date=epoch_date(day.day).isoformat())
    if detailed:
        if day.known:
            fields.update(day.capacity.hours())
        fields["known_windows"] = [piece_window(piece) for piece in day.pieces]
    return fields


class ArchivedProjection(NamedTuple):
    """One ``contribute``'s calendars: ``resources`` pairs each contributed resource with its window calendar (in
    contribution order); ``global_calendar`` is the global calendar's, when it was asked for."""

    resources: List[Tuple[Mapping[str, Any], Dict[str, Any]]]
    global_calendar: Optional[Dict[str, Any]]


class ArchivedCalendarHandle:
    """The queries one ``contribute`` registered: a projection handle per resource (None when its saved identity or
    record is missing, which needs no kernel) and the global calendar's, if asked for."""

    def __init__(self, calendar: "ArchivedCalendar", resources, handles, global_handle, bounds: Tuple[int, int]):
        self.calendar, self.resources, self.handles = calendar, list(resources), handles
        self.global_handle, self.bounds = global_handle, bounds

    @property
    def queried(self) -> bool:
        return self.global_handle is not None or any(handle is not None for handle in self.handles)

    def read(self, result: CalendarDayResult) -> ArchivedProjection:
        """The contributed calendars from the frame's calendar-day result, with measures and windows when it is
        ``detailed``."""
        owner, natural, detailed = self.calendar, natural_day_bounds(*self.bounds), result.detailed
        calendars = []
        for resource, handle in zip(self.resources, self.handles):
            kind, ref, basis = resource["kind"], resource["ref"], BASES[resource["kind"]]
            if handle is None:
                missing = owner.missing_day(resource, detailed=detailed)
                if detailed:
                    missing["known_windows"] = []
                days = [{**missing, **owner.day_place(low, high)} for _day, low, high in natural]
                projection = None
            else:
                projection = result.projection(handle)
                status = owner.records[kind][resource["saved_id"]]["status"]
                days = []
                for day in projection.days:
                    fields = {**_day_fields(day, basis, detailed=detailed), "status": status}
                    if day.known and detailed:
                        fields.update(
                            downtime_scope_hours=us_to_hours(day.downtime_scope_us),
                            downtime_available_hours=us_to_hours(day.downtime_available_us),
                            downtime_windows=[
                                {"start": us_to_datetime(low), "end": us_to_datetime(high)}
                                for low, high in day.downtimes
                            ],
                        )
                    days.append({**fields, **owner.day_place(day.start_us, day.end_us)})
            calendars.append(
                (
                    resource,
                    {
                        **_aggregate(days, basis, owner.source, projection, detailed=detailed),
                        "resource_ref": ref,
                        "resource_type": kind,
                    },
                )
            )
        global_calendar = None
        if self.global_handle is not None:
            projection = result.projection(self.global_handle)
            days = [
                {**_day_fields(day, "global_calendar", detailed=detailed), **owner.day_place(day.start_us, day.end_us)}
                for day in projection.days
            ]
            global_calendar = _aggregate(days, "global_calendar", owner.source, projection, detailed=detailed)
        return ArchivedProjection(calendars, global_calendar)


class ArchivedCalendar:
    """One saved calendar table set projected over windows through the solver's calendar kernel.

    ``resources`` contain ``kind``, permanent ``ref`` and the archive's ``saved_id``. Every natural day is available
    (including true zero) or unavailable; an unavailable day still keeps the proven pieces a previous day's valid
    shift carries into it. A partial whole window retains its known days and every proven window; its total
    capacity and its ``windows`` remain unknown.
    """

    def __init__(
        self,
        tables,
        *,
        source_ref=None,
        coverage: Optional[Tuple[datetime, datetime]] = None,
        metadata_basis="saved_archive",
    ):
        coverage = _bounds(*coverage) if coverage is not None else None
        self.source = {
            "source_ref": source_ref,
            "schema_version": tables["SchemaVersion"][0]["version"],
            "time_basis": "factory_local",
            "metadata_basis": metadata_basis,
            "coverage": {"start": coverage[0].isoformat(), "end": coverage[1].isoformat()}
            if coverage is not None
            else None,
        }
        # 身份表只有有效身份：归档与当前事务读取都出自已绑定活跃闭包的捕获（``bind_scope``），看板适配器只列它读到的有效身份。
        self.bindings = {(row["kind"], row["ref"]): row["entity_key"] for row in tables["WorkbenchEntityRefs"]}
        self.records = {
            kind: {row[kind + "_id"]: row for row in tables[name]}
            for kind, name in (("machine", "Machines"), ("operator", "Operators"))
        }
        # 日历行在编码日历上下文时一处定型：坏时段响亮失败，记的日期不是日子的行不作用于任何一天（``CalendarContextEncoder``）。
        # 归档准入（production_capture.validate_production_archive）负责结构、列集、行宽与修订，班次轮换日偏移等字段值域
        # 由表 CHECK 约束在写侧保证、原值在读快照捕获。
        self._encoder = CalendarContextEncoder(
            CalendarRows(
                defaults=tables["WorkbenchCalendarDefaults"],
                global_days=tables["WorkCalendar"],
                personal_days=tables["OperatorCalendar"],
                operator_shifts={
                    row["operator_id"]: row["shift_profile_id"] for row in tables["WorkbenchOperatorProfiles"]
                },
                shift_profiles={row["profile_id"]: row for row in tables["WorkbenchShiftProfiles"]},
                shift_patterns=tables["WorkbenchShiftPatternDays"],
                machines=self.records["machine"],
                operators=self.records["operator"],
                downtimes=tables["MachineDowntimes"],
            ),
            PeriodFactsCache(),
        )

    def calendar_encoder(self) -> CalendarContextEncoder:
        """The calendar context of a frame whose directory is this archive's entity keys: one encoder for every frame
        of this archive, so its day rows' dates and stored periods are read once."""
        return self._encoder

    def _present(self, resource) -> bool:
        kind, saved_id = resource["kind"], resource["saved_id"]
        return (
            saved_id is not None
            and self.bindings.get((kind, resource["ref"])) == saved_id
            and saved_id in self.records[kind]
        )

    def frame_keys(self, resources) -> Tuple[List[str], List[str]]:
        """The machine and operator entity keys a frame must list for ``contribute`` of ``resources``."""
        present = [resource for resource in resources if self._present(resource)]
        return (
            [resource["saved_id"] for resource in present if resource["kind"] == "machine"],
            [resource["saved_id"] for resource in present if resource["kind"] == "operator"],
        )

    def missing_day(self, resource, *, detailed: bool) -> Dict[str, Any]:
        """A natural day of a resource the archive cannot project: its saved identity or its record is missing."""
        kind, basis = resource["kind"], BASES[resource["kind"]]
        if resource["saved_id"] is None or self.bindings.get((kind, resource["ref"])) != resource["saved_id"]:
            return _unknown_day(
                basis,
                "resource_missing",
                detailed=detailed,
                missing_fact="WorkbenchEntityRefs." + kind,
                resource_ref=resource["ref"],
            )
        return _unknown_day(basis, "resource_missing", detailed=detailed)

    def day_place(self, low: int, high: int) -> Dict[str, Any]:
        return {
            "date": us_to_datetime(low).date().isoformat(),
            "start": us_to_datetime(low),
            "end": us_to_datetime(high),
            "source": self.source,
        }

    def contribute(
        self,
        days: CalendarDayQueries,
        resources: Sequence[Mapping[str, Any]],
        start: datetime,
        end: datetime,
        *,
        include_global: bool,
    ) -> ArchivedCalendarHandle:
        """Register ``resources`` (and the global calendar when ``include_global``) over ``[start, end)`` in the frame
        of ``days``; the frame's directory must hold ``frame_keys(resources)`` and its calendar must be this archive's
        ``calendar_encoder()``. What the calendars read carry is the frame's ``days.submit(need_pieces=...)``."""
        low, high = _bounds(start, end)
        bounds = (datetime_to_us(low), datetime_to_us(high))
        handles = [
            days.projection(resource["kind"], resource["saved_id"], *bounds) if self._present(resource) else None
            for resource in resources
        ]
        global_handle = days.projection("global", None, *bounds) if include_global else None
        return ArchivedCalendarHandle(self, resources, handles, global_handle, bounds)

    def project(
        self,
        resources: Sequence[Mapping[str, Any]],
        start: datetime,
        end: datetime,
        *,
        include_global: bool = False,
        need_pieces: bool = True,
    ) -> ArchivedProjection:
        """``resources`` over ``[start, end)`` in a frame of their own: one kernel call, none when nothing needs one.
        ``need_pieces`` asks for the measures and windows (see the module doc); a reader of day states only passes
        False."""
        frame = ProjectFrame(*self.frame_keys(resources))
        frame.calendar(self.calendar_encoder())
        days = CalendarDayQueries(frame)
        handle = self.contribute(days, resources, start, end, include_global=include_global)
        if not handle.queried:
            return handle.read(CalendarDayResult([], [], [], detailed=need_pieces))
        days.submit(need_pieces=need_pieces, need_owned=False)
        return handle.read(days.decode(frame.run()))


def _public_window(row):
    """班次窗口对外：起止写成本地时刻文本，效率按比值给出（``bp_to_ratio``）。"""
    public = {key: value for key, value in row.items() if key != "efficiency_bp"}
    public.update(
        start=row["start"].isoformat(), end=row["end"].isoformat(), efficiency=bp_to_ratio(row["efficiency_bp"])
    )
    return public


def public_archived_calendar(calendar: Dict[str, Any]) -> Dict[str, Any]:
    """A resource's detailed archived window calendar as public: every day's proven windows (an unknown day's
    included) and a known day's downtime as local time text, the proven windows in order, and the downtime of the
    known days with the pieces a midnight split rejoined."""
    days = []
    downtime: List[Tuple[datetime, datetime]] = []
    for day in calendar["days"]:
        public = dict(
            day,
            start=day["start"].isoformat(),
            end=day["end"].isoformat(),
            known_windows=[_public_window(row) for row in day["known_windows"]],
        )
        if day["state"] == "available":
            public["downtime_windows"] = [
                {"start": row["start"].isoformat(), "end": row["end"].isoformat()} for row in day["downtime_windows"]
            ]
            for row in day["downtime_windows"]:
                if downtime and downtime[-1][1] == row["start"]:
                    downtime[-1] = (downtime[-1][0], row["end"])
                else:
                    downtime.append((row["start"], row["end"]))
        days.append(public)
    known_windows = [window for day in days for window in day["known_windows"]]
    return {
        **calendar,
        "days": days,
        "known_windows": known_windows,
        "windows": known_windows if calendar["windows"] is not None else None,
        "downtime_windows": [{"start": low.isoformat(), "end": high.isoformat()} for low, high in downtime],
    }
