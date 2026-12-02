"""Capture dashboard calendar facts without a resource-by-date DTO grid.

The current transaction supplies one bounded source snapshot. Task feasibility
and later resource analysis project that snapshot with the same calendar factory;
only interval indexes, states and compact pressure metrics survive each streamed projection.
"""

from datetime import datetime
from itertools import repeat
from typing import FrozenSet, cast

from core.services.capacity.plan_calendar_io import CalendarFacts, ProjectionLimit
from core.services.capacity.plan_calendar_issues import issue
from core.services.capacity.plan_calendar_limits import MAX_CALENDAR_DATES
from core.services.workbench.facts.current_resource_calendar import calendar_from_sources
from core.services.workbench.facts.resource_calendar import ResourceCalendar, natural_days
from core.services.workbench.facts.resource_intervals import OccupancyKey, resource_identity_issues
from core.services.workbench.facts.resource_pressure import pressure_from_index
from core.services.workbench.facts.resource_projection import ResourceTaskIndex, resource_cohort
from core.services.workbench.plan.calendar_context import public_resource
from core.services.workbench.plan.occupancy import SeedSegmentsRead, merge_seed_resources, occupancy_resource_ids
from core.services.workbench.plan.occupancy_constraints import TaskConstraints
from core.shared.local_datetime import datetime_to_us, row_interval


def _state(states):
    return "available" if all(value == "available" for value in states) else "unavailable" if all(
        value == "unavailable" for value in states) else "partial"


def _check_tasks(rows, start, end, constraints):
    for row in rows:
        if row["source"] == "external":
            continue
        row_start, row_end = row_interval(row)
        constraints.check(row, max(start, row_start), min(end, row_end), row_start=row_start, row_end=row_end)


def _unknown_calendar(start, end, reason):
    """Every natural day of the window unknown for the snapshot's reason: its calendar sources were not read."""
    issues = [issue(reason)]
    return ResourceCalendar([{"date": low.date().isoformat(), "start": low, "end": high, "state": "unavailable",
                              "windows": None, "issues": issues} for low, high in natural_days(start, end)])


def _named(values, resource):
    """One cohort resource's pressure facts as the dashboard publishes them: its window and day cells carry the
    snapshot's saved resource name, while the facts kept for later reads of this snapshot stay as measured."""
    label = resource["label"]
    return dict(values, window_metrics=dict(values["window_metrics"], label=label),
                days=[dict(day, label=label) for day in values["days"]])


def _capture(conn, ids, rows, first, last, start, end, machines, downtimes):
    """The calendar sources of the window's resources: the snapshot's own machine and downtime rows, the rest read.

    Downtimes are the selected machines' active rows overlapping [start, end), the condition the
    calendar repository reads them under.
    """
    reader = CalendarFacts(conn)
    reader.calendar(first.isoformat(), last.isoformat(), ids["operator"])
    selected = set(ids["machine"])
    reader.captured("machines", [row for row in machines if row["machine_id"] in selected])
    reader.assignments(ids["machine"], ids["operator"], [row["op_id"] for row in rows])
    start_us, end_us = datetime_to_us(start), datetime_to_us(end)
    reader.captured("downtimes", [row for row in downtimes if row["machine_id"] in selected
                                  and row["start_us"] < end_us and row["end_us"] > start_us])
    return reader


class ResourcePressureMetrics:
    """One official plan window's resource-pressure facts, each projected once per snapshot.

    Normalized tasks, the resource cohort and the window index are built on first use.
    Capture records each streamed resource's compact metrics; analysis projects only the
    resources capture could not stream, plus the daily rows of one requested resource.
    """

    def __init__(self, plan_tasks, start: datetime, end: datetime, factory, *, seed_segments, resources,
                 calendar_reason):
        # Projected official tasks paired one-to-one with their stored rows.
        self._plan_tasks = plan_tasks
        self.start, self.end = start, end
        self.factory = factory
        self._seed_segments = seed_segments
        self._resources = resources
        self._calendar_reason = calendar_reason
        self.summaries = {}
        self._tasks = self._intervals = self._cohort = self._index = None
        self._actual_refs: FrozenSet[OccupancyKey] = frozenset()

    @property
    def work_available(self) -> bool:
        return self._seed_segments is not None

    def _normalized(self):
        if self._tasks is None:
            if self._seed_segments is None:
                self._tasks, self._intervals, self._actual_refs = [], {}, frozenset()
                return self._tasks, self._intervals, self._actual_refs
            tasks, rows = self._plan_tasks
            normalized = []
            intervals = {}
            actual_refs = set()
            by_op = self._seed_segments.by_operation
            seg_labels = self._seed_segments.labels
            for task, raw in zip(tasks, rows):
                row_ref = task["task_ref"]
                if raw["source"] == "internal" and raw["basis_kind"] == "execution_seed":
                    for index, (seg_start, seg_end, machine_id, operator_id) in enumerate(by_op[raw["operation_ref"]]):
                        seg_resources = {
                            kind: {
                                "ref": self._resources[kind][key].ref,
                                "label": seg_labels[kind, key],
                            }
                            for kind, key in (("machine", machine_id), ("operator", operator_id))
                        }
                        normalized.append(
                            dict(
                                task,
                                row_ref=row_ref,
                                segment_index=index,
                                source=raw["source"],
                                start=seg_start.isoformat(),
                                end=seg_end.isoformat(),
                                **seg_resources,
                            )
                        )
                        intervals[row_ref, index] = (seg_start, seg_end)
                        actual_refs.add((row_ref, index))
                else:
                    normalized.append(
                        dict(
                            task,
                            row_ref=row_ref,
                            segment_index=None,
                            source=raw["source"],
                            **{
                                kind: {"ref": task[kind + "_ref"], "label": raw[kind + "_name"]}
                                if task[kind + "_ref"] is not None
                                else None
                                for kind in ("machine", "operator")
                            },
                        )
                    )
                    intervals[row_ref, None] = row_interval(raw)
            self._tasks, self._intervals, self._actual_refs = normalized, intervals, frozenset(actual_refs)
        return self._tasks, self._intervals, self._actual_refs

    def _cohort_members(self):
        if self._cohort is None:
            tasks, intervals, _ = self._normalized()
            cohort = resource_cohort([tasks], task_intervals=[intervals])
            self._cohort = cohort, {(resource["kind"], resource["ref"]): resource for resource in cohort}
        return self._cohort

    @property
    def cohort(self):
        return self._cohort_members()[0]

    @property
    def index(self):
        if self._index is None:
            tasks, intervals, actual_refs = self._normalized()
            self._index = ResourceTaskIndex(
                tasks,
                self.start,
                self.end,
                work_available=self._seed_segments is not None,
                source="current_transaction_snapshot",
                retain_statistics_values=False,
                task_intervals=intervals,
                actual_occupancy_refs=actual_refs,
            )
        return self._index

    @property
    def identity_issues(self):
        # Identity gaps need no calendar geometry: a window too wide for the index stays readable
        # when no internal resource has to be projected, and reports the same gaps either way.
        if self._index is not None:
            return self._index.identity_issues
        tasks, intervals, _ = self._normalized()
        return resource_identity_issues(tasks, self.start, self.end, task_intervals=intervals)

    def record(self, kind, ref, calendar):
        """Keep one streamed cohort resource's compact metrics; its calendar geometry is released at once."""
        resource = self._cohort_members()[1].get((kind, ref))
        if resource is not None:
            self.summaries[kind, ref] = pressure_from_index(
                self.index, resource, ResourceCalendar(calendar["days"]), include_days=False
            )
            self.index.release(resource)

    def resource_values(self, days_ref=None):
        """Each cohort resource with its metrics; ``days_ref`` also projects that resource's days."""
        summaries, detailed = self.summaries, {}
        needed = [resource for resource in self.cohort
                  if (resource["kind"], resource["ref"]) not in summaries or resource["ref"] == days_ref]
        if needed:
            index, factory = self.index, self.factory
            if factory is not None:
                calendars = (ResourceCalendar(saved["days"]) for _, saved in factory.iter_resources(
                    [dict(row, saved_id=factory.bindings.get((row["kind"], row["ref"]))) for row in needed],
                    self.start,
                    self.end,
                ))
            else:
                calendars = repeat(_unknown_calendar(self.start, self.end, cast(str, self._calendar_reason)))
            for resource, calendar in zip(needed, calendars):
                key = resource["kind"], resource["ref"]
                if resource["ref"] != days_ref:
                    summaries[key] = pressure_from_index(index, resource, calendar, include_days=False)
                elif key in summaries:
                    detailed[key] = dict(summaries[key], days=index.day_cells(resource, calendar))
                else:
                    detailed[key] = pressure_from_index(index, resource, calendar)
                    summaries[key] = dict(detailed[key], days=[])
                index.release(resource)
        result = []
        for resource in self.cohort:
            key = resource["kind"], resource["ref"]
            result.append((resource, _named(detailed[key] if key in detailed else summaries[key], resource)))
        return result


def _constraint_projection(
    calendar, ids, resources, identities, rows, start, end, schema_version, plan_ref, plan_tasks,
    *, seed_segments,
):
    """Task constraints, each resource's window state and the global calendar's window state; with the calendar
    unread the resource states are empty and the global state is None."""
    factory = calendar_from_sources(calendar["sources"], schema_version=schema_version, identities=identities,
                                    plan_ref=plan_ref, start=start, end=end)
    metrics = ResourcePressureMetrics(
        plan_tasks,
        start,
        end,
        factory,
        seed_segments=seed_segments,
        resources=resources,
        calendar_reason=calendar.get("reason"),
    )
    if factory is None:
        constraints = TaskConstraints(calendar)
        _check_tasks(rows, start, end, constraints)
        return constraints, [], None, metrics
    specs = {(kind, key): {"kind": kind, "saved_id": key,
                          "ref": public_resource(kind, key, resources, None)["resource_ref"]}
             for kind in ("machine", "operator") for key in ids[kind]}
    states = {}

    def lookup(kind, key):
        # Exhaust this one-resource stream so its operator policy cache is
        # released before the next operator is projected.
        projected, = (value for _, value in factory.iter_resources([specs[kind, key]], start, end))
        states[kind, key] = projected["state"]
        metrics.record(kind, specs[kind, key]["ref"], projected)
        return projected

    constraints = TaskConstraints(
        calendar,
        calendar_lookup=lookup,
        downtime_lookup=factory.downtime_index,
        point_calendar=factory.engine,
    )
    _check_tasks(rows, start, end, constraints)
    remaining = [(key, spec) for key, spec in specs.items() if key not in states]
    for (key, spec), (_, projected) in zip(remaining, factory.iter_resources(
            [spec for _, spec in remaining], start, end)):
        states[key] = projected["state"]
        metrics.record(spec["kind"], spec["ref"], projected)
    # 全局日历与资源同按自然日投影：坏政策只让它自己那几天未知。
    return constraints, list(states.values()), factory.global_summary(start, end)["state"], metrics


def capture_resource_pressure(conn, *, selected, scope, resources,
                              machines, downtimes, schema_version, plan_tasks, seed_read: SeedSegmentsRead):
    """``machines``/``downtimes``/``schema_version`` are the rows this dashboard snapshot already read and
    ``seed_read`` the execution-seed segments its tasks were projected under."""
    rows, time_scope = selected.rows, selected.time_scope
    start, end = selected.window.start, selected.window.end
    first, last, dates = selected.calendar_days
    calendar = {"state": "unavailable", "sources": None, "resources": None}
    seed_segments = seed_read.segments
    effective_resources = resources
    ids = {"machine": [], "operator": []}
    if seed_segments is None:
        calendar["reason"] = seed_read.reason
    else:
        effective_resources = merge_seed_resources(resources, seed_segments)
        ids = occupancy_resource_ids(rows, start, end, seed_segments)
        try:
            if dates > MAX_CALENDAR_DATES:
                raise ProjectionLimit("calendar_range_limit")
            calendar["sources"] = _capture(conn, ids, rows, first, last, start, end, machines, downtimes).rows
        except ProjectionLimit as exc:
            calendar["reason"] = str(exc)
    effective_identities = (
        {
            kind: [(key, value.ref) for key, value in sorted(effective_resources[kind].items())]
            for kind in ("machine", "operator")
        }
        if seed_segments is not None and "reason" not in calendar
        else {"machine": [], "operator": []}
    )
    constraints, states, global_state, metrics = _constraint_projection(
        calendar, ids, effective_resources, effective_identities, rows, start, end,
        schema_version, scope.plan_ref, plan_tasks,
        seed_segments=seed_segments,
    )
    if global_state is not None:
        calendar["state"] = _state([global_state] + states)
    issues = constraints.public()
    if calendar.get("reason"):
        issues = [issue(calendar["reason"])] + issues
    dto = {"time_scope": time_scope, "issues": issues, "calendar_state": calendar["state"]}
    return dto, metrics
