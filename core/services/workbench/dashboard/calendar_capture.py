"""Capture dashboard calendar facts without a resource-by-date DTO grid.

The dashboard's read snapshot supplies one bounded set of calendar sources (``capture_resource_calendar``); after the
snapshot closes, ``project_resource_pressure`` checks the window's in-use rows and reads every resource's window
calendar and occupancy through the solver kernel: one frame for the task feasibility checks and the global calendar,
the resource calendars and the occupancy windows in as few more as the frame budget allows. Only states and compact
pressure metrics survive; a later analysis read of one resource's days measures only the days of its page. Without
the calendar sources (over a read limit) every resource is read against one ``UnreadCalendar``: a window of any length
measures one cell per resource and lists no natural day it is not asked for.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import (
    AbstractSet,
    Any,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from core.infrastructure.connection_guards import query_only
from core.models.workbench_capacity_issues import issue
from core.models.workbench_load_limits import MAX_CALENDAR_DATES, MAX_OCCUPANCY_FRAME_CELLS
from core.services.workbench.facts.calendar_days import CalendarDayQueries
from core.services.workbench.facts.calendar_facts import CalendarFacts, ProjectionLimit, calendar_read_span
from core.services.workbench.facts.current_resource_calendar import calendar_from_sources
from core.services.workbench.facts.project_frame import ProjectFrame
from core.services.workbench.facts.resource_calendar import ResourceCalendar, natural_day_page
from core.services.workbench.facts.resource_frames import (
    FrameCalendar,
    UnreadCalendar,
    natural_day_count,
)
from core.services.workbench.facts.resource_intervals import OccupancyKey, resource_cohort, resource_identity_issues
from core.services.workbench.facts.resource_pressure import pressure_from_window
from core.services.workbench.facts.resource_projection import DayCalendar, ResourceTaskIndex
from core.services.workbench.facts.resource_streaming import measure_streamed
from core.services.workbench.plan.calendar_context import public_resource
from core.services.workbench.plan.occupancy import (
    VersionOccupancy,
    merge_occupancy_resources,
    occupancy_resource_ids,
    planned_in_window,
)
from core.services.workbench.plan.occupancy_constraints import RowConstraints, recorded_op_type_refs
from core.shared.local_datetime import LocalWindow, datetime_to_us, row_interval, us_to_datetime
from data.repositories.calendar_facts_repo import CalendarFactsRepository
from data.repositories.workbench_dashboard_source_repo import DashboardSourceRepository
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository

from .compact_rows import DashboardTask


def _state(states):
    return (
        "available"
        if all(value == "available" for value in states)
        else "unavailable"
        if all(value == "unavailable" for value in states)
        else "partial"
    )


def _keyed_pressure(index, resource, calendar):
    """One resource's compact pressure facts (``pressure_from_window``) under its ``(kind, ref)``."""
    return (resource["kind"], resource["ref"]), pressure_from_window(index.window(resource, calendar))


def _named(values, resource):
    """One cohort resource's pressure facts as the dashboard publishes them: its window cell carries the snapshot's
    saved resource name, while the facts kept for later reads of this snapshot stay as measured."""
    return dict(values, window_metrics=dict(values["window_metrics"], label=resource["label"]))


def _capture(conn, ids, checked_rows, first, last, start, end, machine_rows, operator_rows, downtimes):
    """The calendar sources of the window's resources: the snapshot's own machine, operator and downtime rows, the rest read.

    Work types are those the ``checked_rows`` task feasibility checks recorded. Downtimes are the selected machines'
    active rows overlapping [start, end), the condition the calendar repository reads them under.
    """
    reader = CalendarFacts(conn)
    reader.calendar(first.isoformat(), last.isoformat(), ids["operator"])
    selected = set(ids["machine"])
    reader.captured("machines", machine_rows)
    reader.captured("operators", operator_rows)
    reader.assignments(ids["machine"], ids["operator"], recorded_op_type_refs(checked_rows))
    start_us, end_us = datetime_to_us(start), datetime_to_us(end)
    reader.captured(
        "downtimes",
        [
            row
            for row in downtimes
            if row["machine_id"] in selected and row["start_us"] < end_us and row["end_us"] > start_us
        ],
    )
    return reader


def _calendar_chunks(resources, start: datetime, end: datetime):
    """``resources`` split so each frame's natural-day calendar rows stay within the frame budget."""
    size = max(1, MAX_OCCUPANCY_FRAME_CELLS // natural_day_count(datetime_to_us(start), datetime_to_us(end)))
    return [resources[offset : offset + size] for offset in range(0, len(resources), size)]


def _project_resource_calendars(
    calendar: FrameCalendar,
    resources: Sequence[Mapping[str, Any]],
    start: datetime,
    end: datetime,
) -> Iterator[Tuple[Mapping[str, Any], DayCalendar]]:
    if isinstance(calendar, UnreadCalendar):
        yield from ((resource, calendar) for resource in resources)
        return
    specs = [dict(row, saved_id=calendar.bindings.get((row["kind"], row["ref"]))) for row in resources]
    for chunk in _calendar_chunks(specs, start, end):
        for resource, projected in calendar.project(chunk, start, end, need_pieces=False).resources:
            yield resource, ResourceCalendar(projected["days"])


@dataclass(frozen=True)
class ResourceDaysNarrowPlan:
    """Single-pass request-local narrow-read plan for ``section="resource_days"`` (never cached)."""

    kind: str
    resource_ref: str
    label: str
    page_low: datetime
    page_high: datetime
    effective_low: datetime
    effective_high: datetime
    plan_ref: str
    unread_reason: Optional[str]
    has_actual_segment: bool
    occ_tasks: List[Dict[str, Any]]
    intervals: Dict[OccupancyKey, Tuple[datetime, datetime]]
    actual_refs: FrozenSet[OccupancyKey]


@dataclass(frozen=True)
class ResourceDaysNarrowCapture:
    """Single-resource, single-page calendar capture for on-demand ``section="resource_days"``."""

    plan: ResourceDaysNarrowPlan
    schema_version: List[Dict[str, Any]]
    binding_key: Optional[str]
    sources: Optional[Dict[str, Any]]
    unread_machine: Optional[Dict[str, Any]]
    unread_operator: Optional[Dict[str, Any]]


def prepare_resource_days_narrow(
    tasks: Sequence[DashboardTask],
    *,
    kind: str,
    resource_ref: str,
    label: str,
    window_start: datetime,
    window_end: datetime,
    first: int,
    last: int,
    plan_ref: str,
    unread_reason: Optional[str],
) -> ResourceDaysNarrowPlan:
    """Single pass over ``tasks`` outside the read slot: build occupancy rows and evidence window ``E``."""
    page_low, page_high = natural_day_page(window_start, window_end, first, last)
    page_low_us = datetime_to_us(page_low)
    page_high_us = datetime_to_us(page_high)
    is_machine = kind == "machine"

    occ_tasks: List[Dict[str, Any]] = []
    intervals: Dict[OccupancyKey, Tuple[datetime, datetime]] = {}
    actual_refs = set()
    has_actual_segment = False
    overlapping_planned: List[Tuple[datetime, datetime]] = []

    def append_row(
        task: DashboardTask,
        segment_index: Optional[int],
        start_dt: datetime,
        end_dt: datetime,
        machine_ref: Optional[str],
        machine_label: Optional[str],
        operator_ref: Optional[str],
        operator_label: Optional[str],
        *,
        actual: bool,
    ) -> None:
        occ_key: OccupancyKey = (task.task_ref, segment_index)
        occ_tasks.append(
            {
                "row_ref": task.task_ref,
                "segment_index": segment_index,
                "operation_ref": task.operation_ref,
                "source": "internal",
                "machine": None if machine_ref is None else {"ref": machine_ref, "label": machine_label},
                "operator": None if operator_ref is None else {"ref": operator_ref, "label": operator_label},
            }
        )
        intervals[occ_key] = (start_dt, end_dt)
        if actual:
            actual_refs.add(occ_key)

    for task in tasks:
        if task.source != "internal":
            continue
        if task.occupied_segments:
            actual_index = 0
            for seg in task.occupied_segments:
                if seg.role != "actual":
                    continue
                seg_idx = actual_index
                actual_index += 1
                if (seg.machine_ref if is_machine else seg.operator_ref) != resource_ref:
                    continue
                has_actual_segment = True
                start_dt, end_dt = datetime.fromisoformat(seg.start), datetime.fromisoformat(seg.end)
                if start_dt < end_dt and start_dt < page_high and end_dt > page_low:
                    append_row(
                        task,
                        seg_idx,
                        start_dt,
                        end_dt,
                        seg.machine_ref,
                        seg.machine_label,
                        seg.operator_ref,
                        seg.operator_label,
                        actual=True,
                    )
        # 表级 CHECK 约束保证 execution_seed 恰好对应 report_protected：其余自制正时长计划行统一按任务归属入行。
        if (
            task.retention_reason != "report_protected"
            and task.start_us < task.end_us
            and (task.machine_ref if is_machine else task.operator_ref) == resource_ref
            and task.start_us < page_high_us
            and task.end_us > page_low_us
        ):
            start_dt, end_dt = us_to_datetime(task.start_us), us_to_datetime(task.end_us)
            append_row(
                task,
                None,
                start_dt,
                end_dt,
                task.machine_ref,
                task.machine_label,
                task.operator_ref,
                task.operator_label,
                actual=False,
            )
            overlapping_planned.append((start_dt, end_dt))

    if overlapping_planned:
        effective_low = max(window_start, min(page_low, *(r_start for r_start, _ in overlapping_planned)))
        effective_high = min(window_end, max(page_high, *(r_end for _, r_end in overlapping_planned)))
    else:
        effective_low, effective_high = page_low, page_high

    return ResourceDaysNarrowPlan(
        kind=kind,
        resource_ref=resource_ref,
        label=label,
        page_low=page_low,
        page_high=page_high,
        effective_low=effective_low,
        effective_high=effective_high,
        plan_ref=plan_ref,
        unread_reason=unread_reason,
        has_actual_segment=has_actual_segment,
        occ_tasks=occ_tasks,
        intervals=intervals,
        actual_refs=frozenset(actual_refs),
    )


def capture_resource_days_narrow(
    conn,
    plan: ResourceDaysNarrowPlan,
) -> ResourceDaysNarrowCapture:
    """Read only the selected resource's calendar facts over its evidence window ``E`` inside a caller snapshot."""
    with query_only(conn):
        identity = WorkbenchIdentityRepository(conn).get(plan.resource_ref)
        if identity is not None and identity.active and identity.kind == plan.kind:
            entity_key: Optional[str] = identity.entity_key
            binding_key: Optional[str] = entity_key
        else:
            entity_key = None
            binding_key = plan.resource_ref if plan.has_actual_segment else None

        if plan.unread_reason is not None:
            cal_repo = CalendarFactsRepository(conn)
            unread_machine: Optional[Dict[str, Any]] = None
            unread_operator: Optional[Dict[str, Any]] = None
            if entity_key is not None:
                if plan.kind == "machine":
                    rows = cal_repo.machines([entity_key], limit=1)
                    unread_machine = rows[0] if rows else None
                else:
                    rows = cal_repo.operators([entity_key], limit=1)
                    unread_operator = rows[0] if rows else None
            return ResourceDaysNarrowCapture(
                plan=plan,
                schema_version=[],
                binding_key=binding_key,
                sources=None,
                unread_machine=unread_machine,
                unread_operator=unread_operator,
            )

        schema_version = DashboardSourceRepository(conn).table("SchemaVersion")
        evidence_window = LocalWindow(
            plan.effective_low,
            plan.effective_high,
            end_inclusive=plan.effective_low == plan.effective_high,
        )
        span = calendar_read_span(evidence_window)
        machine_ids = [entity_key] if plan.kind == "machine" and entity_key is not None else []
        operator_ids = [entity_key] if plan.kind == "operator" and entity_key is not None else []
        reader = CalendarFacts(conn)
        reader.calendar(span.first_policy_date.isoformat(), span.last_policy_date.isoformat(), operator_ids)
        reader.resource_states(machine_ids, operator_ids, plan.effective_low, plan.effective_high)
    return ResourceDaysNarrowCapture(
        plan=plan,
        schema_version=schema_version,
        binding_key=binding_key,
        sources=reader.rows,
        unread_machine=None,
        unread_operator=None,
    )


def project_resource_days_narrow(capture: ResourceDaysNarrowCapture) -> List[Dict[str, Any]]:
    """Project one resource's natural-day cells over its requested page outside SQLite."""
    plan = capture.plan
    if capture.sources is not None:
        identities: Dict[str, List[Tuple[str, str]]] = {"machine": [], "operator": []}
        if capture.binding_key is not None:
            identities[plan.kind].append((capture.binding_key, plan.resource_ref))
        frame_calendar: FrameCalendar = calendar_from_sources(
            capture.sources,
            schema_version=capture.schema_version,
            identities=identities,
            plan_ref=plan.plan_ref,
            start=plan.effective_low,
            end=plan.effective_high,
        )
    else:
        assert plan.unread_reason is not None
        unread_machines = (
            {plan.resource_ref: capture.unread_machine}
            if plan.kind == "machine" and capture.unread_machine is not None
            else {}
        )
        unread_operators = (
            {plan.resource_ref: capture.unread_operator}
            if plan.kind == "operator" and capture.unread_operator is not None
            else {}
        )
        frame_calendar = UnreadCalendar(
            [issue(plan.unread_reason)],
            machines=unread_machines,
            operators=unread_operators,
        )
    resource_base = {"kind": plan.kind, "ref": plan.resource_ref, "label": plan.label}
    ((resource, day_calendar),) = _project_resource_calendars(
        frame_calendar, [resource_base], plan.page_low, plan.page_high
    )
    index = ResourceTaskIndex(
        plan.occ_tasks,
        plan.effective_low,
        plan.effective_high,
        calendar=frame_calendar,
        cross_window=False,
        work_available=True,
        source="current_transaction_snapshot",
        task_intervals=plan.intervals,
        actual_occupancy_refs=plan.actual_refs,
    )
    (days,) = measure_streamed(
        [
            (
                index,
                resource,
                index.day_cells_needs(resource, day_calendar, start=plan.page_low, end=plan.page_high),
                day_calendar,
            )
        ],
        lambda idx, res, cal: idx.day_cells(res, cal, start=plan.page_low, end=plan.page_high),
    )
    return [dict(day, label=resource["label"]) for day in days]


class ResourcePressureMetrics:
    """One official plan window's resource-pressure facts, each measured once per snapshot.

    ``calendar`` is the window's calendar context: the captured sources' (``ArchivedCalendar``), or the
    ``UnreadCalendar`` every resource is read against when they were not read. Normalized tasks, the resource cohort
    and the window index are built on first use. ``measure_calendars`` keeps the compact metrics of the cohort
    resources among the calendars ``project_resource_pressure`` reads, and ``measure_cohort`` those of the rest, both
    in streamed batches (``measure_streamed``); ``resource_days`` measures one requested resource's days of one page.
    """

    def __init__(
        self, plan_tasks, start: datetime, end: datetime, calendar: FrameCalendar, *, occupancy: VersionOccupancy
    ):
        # Projected official tasks paired one-to-one with their stored rows.
        self._plan_tasks = plan_tasks
        self.start, self.end = start, end
        self.calendar = calendar
        self._occupancy = occupancy
        self.summaries = {}
        self._tasks = self._intervals = self._cohort = self._index = None
        self._actual_refs: FrozenSet[OccupancyKey] = frozenset()

    def _normalized(self):
        if self._tasks is None:
            tasks, rows = self._plan_tasks
            normalized = []
            intervals = {}
            actual_refs = set()
            for task, raw in zip(tasks, rows):
                row_ref = task["task_ref"]
                for index, seg in enumerate(self._occupancy.actual_segments(raw)):
                    normalized.append(
                        dict(
                            task,
                            row_ref=row_ref,
                            segment_index=index,
                            source=raw["source"],
                            start=seg.start.isoformat(),
                            end=seg.end.isoformat(),
                            machine={"ref": seg.machine_ref, "label": seg.machine_label},
                            operator={"ref": seg.operator_ref, "label": seg.operator_label},
                        )
                    )
                    intervals[row_ref, index] = (seg.start, seg.end)
                    actual_refs.add((row_ref, index))
                if raw["source"] == "external" or raw["basis_kind"] != "execution_seed":
                    normalized.append(
                        dict(
                            task,
                            row_ref=row_ref,
                            segment_index=None,
                            source=raw["source"],
                            **{
                                kind: {"ref": task[kind + "_ref"], "label": raw[kind + "_label"]}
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
                calendar=self.calendar,
                cross_window=False,
                work_available=True,
                source="current_transaction_snapshot",
                task_intervals=intervals,
                actual_occupancy_refs=actual_refs,
            )
        return self._index

    @property
    def identity_issues(self):
        # Identity gaps need no calendar geometry: they are read from the rows without building the index,
        # and report the same gaps either way.
        if self._index is not None:
            return self._index.identity_issues
        tasks, intervals, _ = self._normalized()
        return resource_identity_issues(tasks, self.start, self.end, task_intervals=intervals)

    def _calendars(self, resources, start: datetime, end: datetime) -> Iterator[Tuple[Mapping[str, Any], DayCalendar]]:
        """``resources`` over ``[start, end]`` with their calendars, a frame budget of calendar days at a time: with
        the archived id the captured sources project their day states by, or each with the one unread calendar."""
        return _project_resource_calendars(self.calendar, resources, start, end)

    def _measure(self, calendars: Iterable[Tuple[Mapping[str, Any], DayCalendar]]) -> None:
        """Keep every resource's compact metrics of ``calendars``, measured and folded in streamed batches."""
        index = self.index
        for key, summary in measure_streamed(
            ((index, resource, index.window_needs(calendar), calendar) for resource, calendar in calendars),
            _keyed_pressure,
        ):
            self.summaries[key] = summary

    def measure_calendars(self, calendars) -> None:
        """Keep the compact metrics of the cohort resources among ``calendars`` (``(resource, ResourceCalendar)``)."""
        members = self._cohort_members()[1]
        self._measure(
            [
                (dict(members[resource["kind"], resource["ref"]], saved_id=resource["saved_id"]), calendar)
                for resource, calendar in calendars
                if (resource["kind"], resource["ref"]) in members
            ]
        )

    def measure_cohort(self) -> None:
        """Keep the compact metrics of every cohort resource not measured yet."""
        pending = [resource for resource in self.cohort if (resource["kind"], resource["ref"]) not in self.summaries]
        if pending:
            self._measure(self._calendars(pending, self.start, self.end))

    def resource_values(self):
        """Each cohort resource with its compact metrics."""
        self.measure_cohort()
        return [
            (resource, _named(self.summaries[resource["kind"], resource["ref"]], resource)) for resource in self.cohort
        ]

    @property
    def day_count(self) -> int:
        """The window's natural days, each resource's day rows."""
        return natural_day_count(datetime_to_us(self.start), datetime_to_us(self.end))

    def resource_days(self, kind, ref, first: int, last: int) -> List[Dict[str, Any]]:
        """Cohort resource ``(kind, ref)``'s natural-day cells ``first``..``last`` (0-based, ``last`` exclusive) of the
        window, named by its saved name: only those days are projected, and measured unless their cells stayed."""
        low, high = natural_day_page(self.start, self.end, first, last)
        ((resource, calendar),) = self._calendars([self._cohort_members()[1][kind, ref]], low, high)
        index = self.index
        (days,) = measure_streamed(
            [(index, resource, index.day_cells_needs(resource, calendar, start=low, end=high), calendar)],
            lambda index, resource, calendar: index.day_cells(resource, calendar, start=low, end=high),
        )
        return [dict(day, label=resource["label"]) for day in days]


def _constraint_frame(captured, factory):
    """One frame of the task feasibility checks of the captured checked rows that are the window's plan arrangements
    (``planned_in_window``, as the plan page checks them) and the global calendar's window state; returns (issues,
    global state). Without the calendar sources there is nothing to check against and no frame: every such operation
    counts as calendar unavailable (``RowConstraints.unread_issues``) and the global state is None."""
    window = captured.selected.window
    rows = [row for row in captured.checked_rows if planned_in_window(row, window)]
    if factory is None:
        return RowConstraints.unread_issues(row["operation_ref"] for row in rows), None
    frame = ProjectFrame(captured.ids["machine"], captured.ids["operator"])
    frame.calendar(factory.calendar_encoder())
    constraints = RowConstraints(frame, captured.sources, window)
    operations = {ref: index for index, ref in enumerate(dict.fromkeys(row["operation_ref"] for row in rows))}
    for row in rows:
        constraints.row(
            row,
            frame.arrangement(
                row["start_us"], row["end_us"], operations[row["operation_ref"]], row["machine_id"], row["operator_id"]
            ),
        )
    constraints.submit()
    days = CalendarDayQueries(frame)
    handle = factory.contribute(days, [], window.start, window.end, include_global=True)
    days.submit(need_pieces=False, need_owned=False)
    response = frame.run()
    return RowConstraints.issues(response), handle.read(days.decode(response)).global_calendar["state"]


@dataclass(frozen=True)
class ResourceCalendarCapture:
    """One official plan window's calendar sources and the plan facts they are projected against, read under the
    dashboard snapshot (``capture_resource_calendar``); ``project_resource_pressure`` needs no SQLite.

    ``sources`` are None with the ``reason`` the calendar was not read; ``checked_rows`` are the window's in-use rows
    whose feasibility is checked, ``ids`` the window's resources by kind."""

    selected: Any
    plan_ref: str
    resources: Mapping[str, Any]
    ids: Mapping[str, Sequence[str]]
    checked_rows: List[Dict[str, Any]]
    sources: Optional[Dict[str, Any]]
    reason: Optional[str]
    schema_version: Any
    plan_tasks: Tuple[Any, Any]
    occupancy: VersionOccupancy
    machines: Mapping[str, Mapping[str, Any]]
    operators: Mapping[str, Mapping[str, Any]]


def capture_resource_calendar(
    conn,
    *,
    selected,
    scope,
    resources,
    machines,
    downtimes,
    schema_version,
    plan_tasks,
    occupancy: VersionOccupancy,
    exited_task_refs: AbstractSet[str],
) -> ResourceCalendarCapture:
    """Read the window's calendar sources under the caller's snapshot. ``machines``/``downtimes``/``schema_version``
    are the rows this dashboard snapshot already read and ``occupancy`` this version's frozen history segments.

    Occupancy and pressure cover every row of the window, the plan's archive; the current personnel and machine
    feasibility issues only check the plan's in-use tasks, not those that ``exited_task_refs`` names."""
    rows = selected.rows
    checked_rows = [row for row in rows if row["task_ref"] not in exited_task_refs] if exited_task_refs else rows
    start, end = selected.window.start, selected.window.end
    span = calendar_read_span(selected.window)
    ids = occupancy_resource_ids(rows, selected.window, occupancy)
    selected_machines = set(ids["machine"])
    machine_rows = [row for row in machines if row["machine_id"] in selected_machines]
    operator_rows = (
        CalendarFactsRepository(conn).operators(ids["operator"], limit=len(ids["operator"])) if ids["operator"] else []
    )
    sources, reason = None, None
    try:
        if span.natural_days > MAX_CALENDAR_DATES:
            raise ProjectionLimit("calendar_range_limit")
        sources = _capture(
            conn,
            ids,
            checked_rows,
            span.first_policy_date,
            span.last_policy_date,
            start,
            end,
            machine_rows,
            operator_rows,
            downtimes,
        ).rows
    except ProjectionLimit as exc:
        reason = str(exc)
    machine_dir = {row["machine_id"]: row for row in machine_rows} if sources is None else {}
    operator_dir = {row["operator_id"]: row for row in operator_rows} if sources is None else {}
    return ResourceCalendarCapture(
        selected,
        scope.plan_ref,
        resources,
        ids,
        checked_rows,
        sources,
        reason,
        schema_version,
        plan_tasks,
        occupancy,
        machine_dir,
        operator_dir,
    )


def project_resource_pressure(captured: ResourceCalendarCapture):
    """The window's public pressure facts and its resource metrics, projected from the captured sources."""
    start, end = captured.selected.window.start, captured.selected.window.end
    effective_resources = merge_occupancy_resources(captured.resources, captured.occupancy)
    factory = None
    if captured.reason is None:
        identities = {
            kind: [(key, value.ref) for key, value in sorted(effective_resources[kind].items())]
            for kind in ("machine", "operator")
        }
        factory = calendar_from_sources(
            captured.sources,
            schema_version=captured.schema_version,
            identities=identities,
            plan_ref=captured.plan_ref,
            start=start,
            end=end,
        )
    constraint_issues, global_state = _constraint_frame(captured, factory)
    if factory is not None:
        frame_calendar: FrameCalendar = factory
    else:
        unread_machines = {
            value.ref: captured.machines[key]
            for key, value in effective_resources["machine"].items()
            if value.active and key in captured.machines
        }
        unread_operators = {
            value.ref: captured.operators[key]
            for key, value in effective_resources["operator"].items()
            if value.active and key in captured.operators
        }
        frame_calendar = UnreadCalendar([issue(captured.reason)], machines=unread_machines, operators=unread_operators)
    metrics = ResourcePressureMetrics(captured.plan_tasks, start, end, frame_calendar, occupancy=captured.occupancy)
    calendar_state = "unavailable"
    if factory is not None:
        specs = [
            {
                "kind": kind,
                "saved_id": key,
                "ref": public_resource(kind, key, effective_resources, None)["resource_ref"],
            }
            for kind in ("machine", "operator")
            for key in captured.ids[kind]
        ]
        states = []
        for chunk in _calendar_chunks(specs, start, end):
            projected = factory.project(chunk, start, end, need_pieces=False).resources
            states.extend(value["state"] for _resource, value in projected)
            metrics.measure_calendars([(resource, ResourceCalendar(value["days"])) for resource, value in projected])
        # 全局日历与资源同按自然日投影：坏政策只让它自己那几天未知。
        calendar_state = _state([global_state] + states)
        metrics.measure_cohort()
    issues = constraint_issues if captured.reason is None else [issue(captured.reason)] + constraint_issues
    dto = {"time_scope": captured.selected.time_scope, "issues": issues, "calendar_state": calendar_state}
    return dto, metrics
