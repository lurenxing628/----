"""Real selected-plan calendars, read under the caller's SQLite read snapshot and projected by the solver after it closes.

Machine basis is global_calendar_machine_availability: global shift windows,
machine state and machine downtime only. It is NOT a staffed scheduling promise.
Personnel use personal calendar overrides and their shift profile. Work-type,
skill and authorization checks belong to occupancy task issues, never to machine
capacity. All windows are intersected with the exact half-open Scope, including
yesterday's night tail. Normal/urgent permissions and efficiency remain explicit;
no assumed 20-hour capacity.

``read_plan_calendar`` reads the bounded raw facts inside the snapshot. The plan read's frame owner then lists the
read's resources in its ``ProjectFrame``, sets ``facts_calendar_encoder(read.rows)`` as its calendar, registers the
global and resource projections with ``plan_calendar_queries`` and, after its single kernel call,
``plan_calendar_dto`` returns (public DTO, private snapshot facts) without SQL. Only the DTO may be serialized.
No transaction ownership, plan selection, identity allocation or database writes.
Dense evaluation is capped at 3660 dates / 40000 resource-date cells / 50000 raw
facts; sparse enormous spans return explicit unavailable, never a shortened range.
"""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from core.models.duration import us_to_hours
from core.services.workbench.facts.calendar_days import (
    BASES,
    CalendarDayQueries,
    CalendarDayResult,
    WindowProjection,
    epoch_date,
    public_piece,
    public_span,
    unavailable,
)
from core.services.workbench.facts.calendar_facts import (
    CalendarFacts,
    ProjectionLimit,
    calendar_read_limit,
    calendar_read_span,
)
from data.repositories.calendar_facts_repo import CalendarFactsRepository

from .calendar_context import SelectedPlanContext, public_resource
from .occupancy import VersionOccupancy, merge_occupancy_resources, occupancy_resource_ids
from .occupancy_constraints import recorded_op_type_refs


@dataclass(frozen=True)
class PlanCalendarRead:
    """The calendar facts one selection read: the resources it covers, either the raw fact rows or the limit
    code that made the calendar unavailable, and the static machine/operator directory read under the same snapshot."""

    ids: Dict[str, List[str]]
    limit: Optional[str]
    rows: Optional[Dict[str, List[Dict[str, Any]]]]
    machines: Dict[str, Dict[str, Any]]
    operators: Dict[str, Dict[str, Any]]


def read_plan_calendar(conn, *, selected: SelectedPlanContext, occupancy: VersionOccupancy) -> PlanCalendarRead:
    """``occupancy`` is this version's frozen occupancy segments of ``selected.rows``
    (``PlanReadContext.version_occupancy``); reads the static resource directory first so unread projections still
    carry real operator capacities, and reuses those rows via ``captured()`` on the full calendar path."""
    rows = selected.rows
    start, end = selected.window.start, selected.window.end
    span = calendar_read_span(selected.window)
    ids = occupancy_resource_ids(rows, selected.window, occupancy)
    repo = CalendarFactsRepository(conn)
    machine_rows = repo.machines(ids["machine"], limit=len(ids["machine"])) if ids["machine"] else []
    operator_rows = repo.operators(ids["operator"], limit=len(ids["operator"])) if ids["operator"] else []
    machines = {row["machine_id"]: row for row in machine_rows}
    operators = {row["operator_id"]: row for row in operator_rows}
    limit = calendar_read_limit(span.natural_days, span.policy_days, ids)
    if limit is not None:
        return PlanCalendarRead(ids, limit, None, machines, operators)
    reader = CalendarFacts(conn)
    try:
        reader.calendar(span.first_policy_date.isoformat(), span.last_policy_date.isoformat(), ids["operator"])
        reader.captured("machines", machine_rows)
        reader.captured("operators", operator_rows)
        reader.resources(ids["machine"], ids["operator"], recorded_op_type_refs(rows), start, end)
    except ProjectionLimit as exc:
        return PlanCalendarRead(ids, str(exc), None, machines, operators)
    return PlanCalendarRead(ids, None, reader.rows, machines, operators)


@dataclass(frozen=True)
class PlanCalendarQueries:
    """The projections ``plan_calendar_queries`` registered: the global calendar's handle and, per resource of the
    read, its record with its projection handle (None for a resource without a record, which has no query)."""

    global_handle: int
    resources: List[Tuple[str, str, Optional[Tuple[Dict[str, Any], int]]]]


def plan_calendar_queries(
    days: CalendarDayQueries, read: PlanCalendarRead, *, selected: SelectedPlanContext
) -> Optional[PlanCalendarQueries]:
    """Register the global calendar and each recorded resource of ``read`` over the selected window in the frame of
    ``days``; nothing when the calendar was not read."""
    if read.rows is None:
        return None
    bounds = selected.window.bounds_us
    global_handle = days.projection("global", None, *bounds)
    resources = []
    for kind, records in (("machine", read.machines), ("operator", read.operators)):
        for key in read.ids[kind]:
            raw = records.get(key)
            resources.append((kind, key, None if raw is None else (raw, days.projection(kind, key, *bounds))))
    return PlanCalendarQueries(global_handle, resources)


def _projected(basis: str, projection: WindowProjection, *, include_windows: bool) -> Dict[str, Any]:
    """A whole-window calendar: available with exact measures when every natural day is known, its windows (a midnight
    split rejoined) listed only when ``include_windows``; otherwise unavailable at the first unknown day."""
    unknown = projection.first_unknown()
    if unknown is not None:
        return unavailable(basis, "calendar_invalid", policy_date=epoch_date(unknown.day).isoformat())
    windows = [public_piece(piece) for piece in projection.merged_pieces()] if include_windows else []
    return {"state": "available", "basis": basis, "windows": windows, "issues": [], **projection.totals().hours()}


def _has_windows(projection: WindowProjection) -> bool:
    """Whether a known window calendar has any shift piece or downtime (counted even when pieces were not asked for)."""
    return projection.complete and any(day.piece_count or day.downtime_count for day in projection.days)


def _unavailable_result(scope, time_scope, code, *, merged_resources):
    global_cal = unavailable("global_calendar", code)
    dto = {
        "state": "unavailable",
        "plan_ref": scope.plan_ref,
        "time_scope": time_scope,
        "global": global_cal,
        "resources": None,
        "issues": global_cal["issues"],
        "windows_complete": False,
    }
    return dto, {"reason": code, "resources": None, "merged_resources": merged_resources}


def plan_calendar_dto(
    read: PlanCalendarRead,
    queries: Optional[PlanCalendarQueries],
    result: CalendarDayResult,
    *,
    scope,
    resources,
    selected: SelectedPlanContext,
    occupancy: VersionOccupancy,
    include_windows: bool,
):
    """``queries`` are ``plan_calendar_queries`` of the same ``read``/``selected`` and ``result`` the frame's calendar-day
    result (``CalendarDayQueries.decode`` of its response), its pieces requested exactly when ``include_windows``.
    Resources must already belong to the plan selected in that snapshot. Returns (public DTO, private facts): the
    facts name each resource's public calendar row by its lookup key, for the occupancy of the same frame."""
    time_scope = selected.time_scope
    merged_resources = merge_occupancy_resources(resources, occupancy)
    if queries is None:
        return _unavailable_result(scope, time_scope, read.limit, merged_resources=merged_resources)
    projection = result.projection(queries.global_handle)
    global_dto = _projected(BASES["global"], projection, include_windows=include_windows)
    has_windows = _has_windows(projection)
    by_key: Dict[str, Dict[str, Any]] = {"machine": {}, "operator": {}}
    public = []
    for kind, key, recorded in queries.resources:
        raw: Optional[Dict[str, Any]] = None
        if recorded is None:
            item = unavailable(BASES[kind], "resource_missing")
        else:
            raw, handle = recorded
            projection = result.projection(handle)
            item = {**_projected(BASES[kind], projection, include_windows=include_windows), "status": raw["status"]}
            if item["state"] == "available":
                scope_us, available_us = projection.downtime_totals()
                item.update(
                    downtime_windows=[public_span(low, high) for low, high in projection.merged_downtimes()]
                    if include_windows
                    else [],
                    downtime_scope_hours=us_to_hours(scope_us),
                    downtime_available_hours=us_to_hours(available_us),
                )
            has_windows = has_windows or _has_windows(projection)
        item.update(public_resource(kind, key, merged_resources, raw))
        by_key[kind][key] = item
        public.append(item)
    states = [global_dto["state"]] + [item["state"] for item in public]
    state = (
        "available"
        if all(item == "available" for item in states)
        else "unavailable"
        if all(item == "unavailable" for item in states)
        else "partial"
    )
    windows_complete = state != "unavailable" and (include_windows or not has_windows)
    dto = {
        "state": state,
        "plan_ref": scope.plan_ref,
        "time_scope": time_scope,
        "global": global_dto,
        "resources": public,
        "issues": [],
        "windows_complete": windows_complete,
    }
    return dto, {"reason": None, "resources": by_key, "merged_resources": merged_resources}
