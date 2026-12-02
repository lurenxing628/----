"""Bounded resource calendars using the workbench's exact policy projection.

Two steps: ``read_resource_calendars`` reads the raw rows inside the caller's read snapshot, and
``ResourceCalendarFacts.project`` builds each resource's calendar in memory once that snapshot is released."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Mapping, Optional, Tuple

from core.services.capacity.plan_calendar_io import CalendarFacts, ProjectionLimit
from core.services.capacity.plan_calendar_limits import MAX_CALENDAR_DATES, MAX_POLICY_CELLS
from core.services.capacity.plan_calendar_windows import project_resource_calendars, unavailable
from core.services.scheduler.calendar.engine import CalendarEngine
from core.services.workbench.facts.calendar_inputs import calendar_inputs_from_facts


def resource_ids_from_groups(groups):
    return {"machine": sorted(key for kind, key in groups if kind == "machine"),
            "operator": sorted(key for kind, key in groups if kind == "operator")}


@dataclass(frozen=True)
class ResourceCalendarFacts:
    """The raw rows read for ``ids`` over [start, end), projected over the dates ``first`` to ``last``.

    ``unavailable`` is why no projection can be made: too many dates or cells (decided before reading) or too many
    fact rows (found while reading). ``rows`` is None then, and also when there is no resource to project."""

    ids: Mapping[str, List[str]]
    start: datetime
    end: datetime
    first: date
    last: date
    rows: Optional[Dict[str, Any]] = None
    unavailable: Optional[str] = None

    def project(self) -> Dict[Tuple[str, str], Dict[str, Any]]:
        """Each resource's calendar from the rows already read; memory only."""
        if self.unavailable is not None:
            return _unavailable(self.ids, self.unavailable)
        if self.rows is None:
            return {}
        return _project_resources(self.ids, self.rows, self.first, self.last, self.start, self.end)


def read_resource_calendars(conn, ids, start, end) -> ResourceCalendarFacts:
    """Read, in the caller's snapshot, the calendar, resource-state and downtime rows the projection needs."""
    first, last = _projection_dates(start, end)
    if not ids["machine"] and not ids["operator"]:
        return ResourceCalendarFacts(ids, start, end, first, last)
    limit = _projection_limit_reason(ids, first, last)
    if limit is not None:
        return ResourceCalendarFacts(ids, start, end, first, last, unavailable=limit)
    reader = CalendarFacts(conn)
    try:
        _read_calendar_facts(reader, ids, first, last, start, end)
    except ProjectionLimit as exc:
        return ResourceCalendarFacts(ids, start, end, first, last, unavailable=str(exc))
    return ResourceCalendarFacts(ids, start, end, first, last, rows=reader.rows)


def _projection_dates(start, end):
    """Dates to project: the day before the window through the last day it covers."""
    first = start.date() - timedelta(days=1)
    last = (end - timedelta(microseconds=1)).date()
    return first, last


def _projection_limit_reason(ids, first, last):
    """Why the projection is refused before reading, or None when it fits the size limits."""
    dates = (last - first).days + 1
    if dates > MAX_CALENDAR_DATES:
        return "calendar_range_limit"
    if dates * (1 + sum(len(keys) for keys in ids.values())) > MAX_POLICY_CELLS:
        return "calendar_cell_limit"
    return None


def _read_calendar_facts(reader, ids, first, last, start, end):
    """Load calendar, resource and machine downtime facts for the projected dates into ``reader``."""
    reader.calendar(first.isoformat(), last.isoformat(), ids["operator"])
    reader.resource_states(ids["machine"], ids["operator"], start, end)


def _project_resources(ids, facts, first, last, start, end):
    """Per-resource calendars: build the global projection on demand when a machine or unoverridden operator needs it."""
    engine = CalendarEngine(calendar_inputs_from_facts(facts))
    return {
        (kind, key): item
        for kind, key, _raw, item in project_resource_calendars(engine, facts, ids, first, last, start, end)
    }


def _unavailable(ids, reason):
    return {(kind, key): unavailable("resource_calendar", reason) for kind, keys in ids.items() for key in keys}
