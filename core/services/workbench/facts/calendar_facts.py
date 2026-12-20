"""Bounded snapshot-local calendar and resource fact reads; no per-resource/date SQL and no schema writes.

``calendar_read_span`` is the one policy-day span a calendar read over a window covers, and ``calendar_read_limit``
the one range/cell check the official plan page and the utilization report apply before reading; the dashboard checks
only the natural-day count (and the running ``MAX_FACT_ROWS`` budget).
"""

from datetime import date, timedelta
from typing import Collection, Mapping, NamedTuple, Optional

from core.models.workbench_load_limits import MAX_CALENDAR_DATES, MAX_POLICY_CELLS
from core.shared.local_datetime import LocalWindow
from data.repositories.calendar_facts_repo import CalendarFactsRepository

MAX_FACT_ROWS = 50000


class ProjectionLimit(ValueError):
    pass


class CalendarFacts:
    """Named fact collections under one running row budget.

    Collections are read through the repository, or handed over as rows the caller's snapshot
    has already read (``captured``); both count against the same budget.
    """

    def __init__(self, conn):
        self.repo = CalendarFactsRepository(conn)
        self.rows = {}
        self.count = 0

    def _read(self, fetch, *params):
        remaining = MAX_FACT_ROWS - self.count
        rows = fetch(*params, limit=remaining + 1)
        if len(rows) > remaining:
            raise ProjectionLimit("calendar_fact_limit")
        self.count += len(rows)
        return rows

    def select(self, name, fetch, *params):
        self.rows[name] = self._read(fetch, *params)
        return self.rows[name]

    def keyed(self, name, fetch, keys, extra=()):
        result = self._read(fetch, keys, *extra) if keys else []
        self.rows[name] = result
        return result

    def captured(self, name, rows):
        """Rows this snapshot already read for ``name``; they count against the budget like a repository read."""
        if len(rows) > MAX_FACT_ROWS - self.count:
            raise ProjectionLimit("calendar_fact_limit")
        self.count += len(rows)
        self.rows[name] = rows

    def calendar(self, first, last, operators):
        self.select("defaults", self.repo.defaults)
        self.select("global", self.repo.global_calendar, first, last)
        self.keyed("personal", self.repo.personal_calendar, operators, (first, last))
        self.keyed("profiles", self.repo.operator_profiles, operators)
        shift_profiles = {}
        for row in self.rows["profiles"]:
            profile_id = row["profile_id"]
            if profile_id not in shift_profiles:
                shift_profiles[profile_id] = {
                    "profile_id": profile_id,
                    "anchor_date": row["anchor_date"],
                    "cycle_days": row["cycle_days"],
                    "status": row["status"],
                }
        self.rows["shift_profiles"] = list(shift_profiles.values())
        self.keyed("patterns", self.repo.shift_patterns, shift_profiles)

    def assignments(self, machine_ids, operator_ids, op_type_refs):
        """Work types and authorizations that task feasibility checks against (callers already captured ``operators``);
        ``op_type_refs`` are the work-type refs the plan rows recorded."""
        self.keyed("machine_capabilities", self.repo.machine_capabilities, machine_ids)
        self.keyed("operation_types", self.repo.operation_types, op_type_refs)
        # 设备能做的工种只在 MachineOpTypes；外协工序可以不带工种。
        types = {row["op_type_id"] for name in ("operation_types", "machine_capabilities") for row in self.rows[name]}
        self.keyed("work_types", self.repo.work_types, types)
        self.keyed("authorizations", self.repo.authorizations, operator_ids)
        self.keyed("skill_profiles", self.repo.skill_profiles, operator_ids)
        self.keyed("skills", self.repo.skills, operator_ids)

    def resources(self, machine_ids, operator_ids, op_type_refs, start, end):
        """Task feasibility sources plus overlapping downtimes (callers already captured ``machines``/``operators``)."""
        self.assignments(machine_ids, operator_ids, op_type_refs)
        self.keyed("downtimes", self.repo.downtimes, machine_ids, (end, start))

    def resource_states(self, machine_ids, operator_ids, start, end):
        """Status-only machine/operator rows plus overlapping downtimes, for utilization calendars."""
        self.keyed("machines", self.repo.machines, machine_ids)
        self.keyed("operators", self.repo.operators, operator_ids)
        self.keyed("downtimes", self.repo.downtimes, machine_ids, (end, start))


class CalendarReadSpan(NamedTuple):
    """The policy dates a calendar read over a window covers: from the day before its start (a night shift may run
    into it) to the date of its last moment; ``natural_days`` are the window's queryable natural days."""

    first_policy_date: date
    last_policy_date: date
    policy_days: int
    natural_days: int


def calendar_read_span(window: LocalWindow) -> CalendarReadSpan:
    first = window.start.date() - timedelta(days=1)
    last = window.last_date
    policy_days = (last - first).days + 1
    return CalendarReadSpan(first, last, policy_days, policy_days - 1)


def calendar_read_limit(natural_days: int, policy_days: int, ids: Mapping[str, Collection[str]]) -> Optional[str]:
    """The read limit a calendar over ``natural_days`` natural (``policy_days`` policy) days for the resources ``ids``
    (by kind) exceeds, or None."""
    if natural_days > MAX_CALENDAR_DATES:
        return "calendar_range_limit"
    if policy_days * (1 + sum(len(keys) for keys in ids.values())) > MAX_POLICY_CELLS:
        return "calendar_cell_limit"
    return None
