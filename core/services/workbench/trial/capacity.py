"""Trial occupancy from its saved origin's calendar and permanent resource IDs."""

from typing import Any, Dict, FrozenSet, List, NamedTuple, Optional, Set, Tuple

from core.services.workbench.facts.archived_calendar import ArchivedCalendar, public_archived_calendar
from core.services.workbench.facts.resource_calendar import ResourceCalendar
from core.services.workbench.facts.resource_intervals import OccupancyKey
from core.services.workbench.facts.resource_projection import RESOURCE_METRIC_VERSION, ResourceTaskIndex
from core.services.workbench.facts.resource_streaming import measure_streamed
from core.services.workbench.facts.resource_summary import resource_summary
from core.services.workbench.run.schedule_row_constraints import COMPLETED_ACTUAL

from .constraints import display_bounds
from .occupancy import UnarrangedActuals


def _resource(ref):
    """An occupancy row's resource identity: occupancy reads only its ref (``ResourceTaskIndex``)."""
    return {"ref": ref} if ref is not None else None


#: A closed-out member without a trial row has no saved row: its occupancy rows are keyed by this prefix and its
#: operation ref, a key no 48-character row ref takes, used only inside the capacity index.
_UNARRANGED_ROW = "unarranged:"


def _collect_resources(
    resources: Set[Tuple[str, str]], machine_ref: Optional[str], operator_ref: Optional[str]
) -> None:
    """Add a segment's machine and operator, those it names, to ``resources`` as ``(kind, ref)``."""
    if machine_ref is not None:
        resources.add(("machine", machine_ref))
    if operator_ref is not None:
        resources.add(("operator", operator_ref))


def _occupancy_rows(tasks, intervals, resources, row_key, operation_ref, segments, *, actual):
    """One occupancy row per segment the current side occupies (``TrialSide.segments``, only internal work has any,
    every one positive): a reservation's whole span (``segment_index`` None), or each real report segment of an
    ``actual`` (0-based ``segment_index``, carrying actual occupancy); each segment's resources join ``resources``."""
    for index, (start, end, machine_ref, operator_ref) in enumerate(segments):
        segment_index = index if actual else None
        tasks.append(
            {
                "row_ref": row_key,
                "segment_index": segment_index,
                "operation_ref": operation_ref,
                "source": "internal",
                "machine": _resource(machine_ref),
                "operator": _resource(operator_ref),
            }
        )
        intervals[row_key, segment_index] = start, end
        _collect_resources(resources, machine_ref, operator_ref)


class TrialResources(NamedTuple):
    """The trial's resource occupancy (``resource_sides``): the resources either side occupies and the current side
    the trial's resource metrics are read on."""

    #: Every machine and operator the original or the current side occupies, in ``(kind, ref)`` order, each as an
    #: occupancy reader reads it (``{"ref", "kind"}``, as ``resource_intervals.resource_cohort`` gives it).
    cohort: List[Dict[str, Any]]
    #: The current side's occupancy rows, their intervals, and the rows carrying actual occupancy.
    tasks: List[Dict[str, Any]]
    intervals: Dict[OccupancyKey, Any]
    actual_refs: FrozenSet[OccupancyKey]


def resource_sides(trial_intervals, *, active_rows, closed_out: Tuple[UnarrangedActuals, ...]) -> TrialResources:
    """The trial's resource occupancy (``TrialResources``) from the rows' settled facts (``build_trial_intervals``).

    The original side only names resources across every row's ``original.history_segments`` and ``original.segments``.
    The current side occupies and names them for each of ``active_rows``: non-anchored rows contribute their
    ``history_segments`` (partial reports, paused truncated positive segments, and unanchored full reports) as actual
    occupancy alongside their positive reservation ``segments``; ``COMPLETED_ACTUAL`` rows occupy per real report
    segment; external work and point events occupy nothing. Closed-out unarranged members (``closed_out``) stay actual
    occupancy under ``_UNARRANGED_ROW``."""
    resources: Set[Tuple[str, str]] = set()
    for facts in trial_intervals.rows.values():
        for _start, _end, machine_ref, operator_ref in facts.original.history_segments:
            _collect_resources(resources, machine_ref, operator_ref)
        for _start, _end, machine_ref, operator_ref in facts.original.segments:
            _collect_resources(resources, machine_ref, operator_ref)
    tasks: List[Dict[str, Any]] = []
    intervals: Dict[OccupancyKey, Any] = {}
    for row in active_rows:
        side = trial_intervals.rows[row["operation_ref"]].current
        if side.history_segments:
            _occupancy_rows(
                tasks, intervals, resources, row["row_ref"], row["operation_ref"], side.history_segments, actual=True
            )
        _occupancy_rows(
            tasks,
            intervals,
            resources,
            row["row_ref"],
            row["operation_ref"],
            side.segments,
            actual=side.role == COMPLETED_ACTUAL,
        )
    for member in closed_out:
        _occupancy_rows(
            tasks,
            intervals,
            resources,
            _UNARRANGED_ROW + member.operation_ref,
            member.operation_ref,
            member.segments,
            actual=True,
        )
    return TrialResources(
        [{"ref": ref, "kind": kind} for kind, ref in sorted(resources)],
        tasks,
        intervals,
        # 带段索引的实际占用：涵盖有槽历史实绩段（部分报工与无完工锚报齐）、完工锚实绩与无槽结案实绩。
        frozenset(key for key in intervals if key[1] is not None),
    )


def trial_capacity(calendar_tables, *, source_ref, trial_intervals, active_rows, closed_out):
    """The trial's resource occupancy over its two sides (``resource_sides``). The capacity window is the union of
    every row's current span (point events and external rows included) and every current-side occupied interval
    produced by ``resource_sides`` (including closed-out unarranged actuals). The calendars take one kernel call; the
    windows with their segments are measured and folded in streamed batches within the frame budget
    (``measure_streamed``)."""
    occupancy = resource_sides(trial_intervals, active_rows=active_rows, closed_out=closed_out)
    cohort = occupancy.cohort
    start, end = display_bounds(trial_intervals.current_bounds, occupancy.intervals.values())
    scope = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "basis": "selected_trial_only",
        "source": "archived_resource_calendar",
        "metric_version": RESOURCE_METRIC_VERSION,
        "time_basis": "factory_local",
    }
    factory = ArchivedCalendar(calendar_tables, source_ref=source_ref)
    specs = [dict(row, saved_id=factory.bindings.get((row["kind"], row["ref"]))) for row in cohort]
    index = ResourceTaskIndex(
        occupancy.tasks,
        start,
        end,
        calendar=factory,
        cross_window=False,
        task_intervals=occupancy.intervals,
        actual_occupancy_refs=occupancy.actual_refs,
    )
    calendars = [
        (resource, calendar, ResourceCalendar(calendar["days"]))
        for resource, calendar in factory.project(specs, start, end).resources
    ]
    folds = measure_streamed(
        [
            (index, resource, index.window_needs(days) + index.segments_needs(), days)
            for resource, _calendar, days in calendars
        ],
        lambda index, resource, days: (index.window(resource, days), index.segments(resource)),
    )
    output = []
    windows = []
    for (resource, calendar, _days), (value, segs) in zip(calendars, folds):
        windows.append(value)
        # Established aliases keep wall-clock span and concurrent-span meanings.
        output.append(
            {
                "resource_type": resource["kind"],
                "resource_ref": resource["ref"],
                "state": calendar["state"],
                "calendar": public_archived_calendar(calendar),
                "window_metrics": value,
                "arranged_hours": value["span_summed_hours"],
                "occupied_hours": value["span_occupied_hours"],
                "overlap_hours": value["overlap_span_hours"],
                "available_hours": value["available_hours"],
                "available_occupied_hours": value["occupied_hours"],
                "outside_available_hours": value["outside_calendar_hours"],
                "utilization": value["utilization_ratio"],
                "segments": segs,
            }
        )
    common = {
        **scope,
        "cohort_basis": "trial_original_and_current",
        "cohort": cohort,
        **{
            kind: resource_summary(windows, kind=kind, identity_issues=index.identity_issues)
            for kind in ("machine", "operator")
        },
    }
    state = (
        "partial"
        if any(common[kind]["state"] in ("partial", "unavailable") for kind in ("machine", "operator"))
        else "available"
    )
    return {**scope, "state": state, "resources": output, "resource_common": common}
