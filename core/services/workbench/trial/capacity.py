"""Trial occupancy from its saved origin's calendar and permanent resource IDs."""

from typing import AbstractSet, Any, Dict, FrozenSet, List, Tuple

from core.services.capacity.plan_calendar_windows import public_archived_calendar
from core.services.workbench.facts.archived_calendar import ArchivedCalendar
from core.services.workbench.facts.resource_calendar import ResourceCalendar
from core.services.workbench.facts.resource_intervals import OccupancyKey
from core.services.workbench.facts.resource_projection import (
    RESOURCE_METRIC_VERSION,
    ResourceTaskIndex,
    resource_cohort,
    resource_summary,
)


def _resource(ref):
    """An occupancy row's resource identity: occupancy reads only its ref (``resource_cohort``)."""
    return {"ref": ref} if ref is not None else None


def capacity_tasks(
    rows,
    field,
    *,
    intervals_by_row,
    occupancy_by_row,
    actual_rows: AbstractSet[str],
) -> Tuple[List[Dict[str, Any]], Dict[OccupancyKey, Any], FrozenSet[OccupancyKey]]:
    """One side's resource occupancy rows (``resource_intervals``), their intervals, and the rows carrying actual
    occupancy.

    An actual-occupancy row yields one occupancy row per real report segment (0-based ``segment_index``); every
    planned reservation occupies as a whole (``segment_index`` None).
    """
    tasks, intervals, actual_refs = [], {}, set()
    for row in rows:
        original = row["original"]
        current = row["current"] if field == "current" else original["arrangement"]
        orig_row_ref = row["row_ref"]
        common = {"task_ref": row["task_ref"], "operation_ref": row["operation_ref"], "source": original["operation"]["source"]}
        if orig_row_ref in actual_rows:
            for index, (start, end, machine_ref, operator_ref) in enumerate(occupancy_by_row[orig_row_ref]):
                tasks.append({"row_ref": orig_row_ref, "segment_index": index, **common, "start": start.isoformat(),
                              "end": end.isoformat(), "machine": _resource(machine_ref), "operator": _resource(operator_ref)})
                intervals[orig_row_ref, index] = start, end
                actual_refs.add((orig_row_ref, index))
            continue
        task = {"row_ref": orig_row_ref, "segment_index": None, **common, "start": current["start"], "end": current["end"],
                **{kind: _resource(current[kind + "_ref"]) for kind in ("machine", "operator")}}
        tasks.append(task)
        intervals[orig_row_ref, None] = intervals_by_row[orig_row_ref]
    return tasks, intervals, frozenset(actual_refs)


def active_trial_rows(rows, validation_issues):
    """The trial rows whose source operation is still the live one: a row reported as deleted or replaced since
    (``operation_identity_changed``) left the live constraints (``TrialEvaluation.active_rows``), so
    its stale arrangement claims no resource either. ``validation_issues`` name the rows by the same task refs: a
    draft's own check, or a saved scenario's validation under the scenario's refs."""
    retired = {item.get("task_ref") for item in validation_issues if item["code"] == "operation_identity_changed"}
    return [row for row in rows if row["task_ref"] not in retired]


def trial_capacity(rows, calendar_tables, *, source_ref, trial_intervals, active_rows):
    """The trial's resource occupancy: the current side counts only ``active_rows`` (``active_trial_rows``), the
    rows its live constraints checked; the original side and the window keep every row. The window is the rows'
    ``trial_intervals["current_bounds"]``, a point event's instant included."""
    tasks, current_intervals, current_actual_refs = capacity_tasks(
        active_rows,
        "current",
        intervals_by_row=trial_intervals["current_by_row"],
        occupancy_by_row=trial_intervals["current_occupancy_by_row"],
        actual_rows=trial_intervals["current_actual_rows"],
    )
    original, original_intervals, _original_actual_refs = capacity_tasks(
        rows,
        "original",
        intervals_by_row=trial_intervals["original_by_row"],
        occupancy_by_row=trial_intervals["original_occupancy_by_row"],
        actual_rows=trial_intervals["original_actual_rows"],
    )
    start, end = trial_intervals["current_bounds"]
    scope = {"start": start.isoformat(), "end": end.isoformat(), "basis": "selected_trial_only",
             "source": "archived_resource_calendar",
             "metric_version": RESOURCE_METRIC_VERSION, "time_basis": "factory_local"}
    factory = ArchivedCalendar(calendar_tables, source_ref=source_ref)
    cohort = resource_cohort([original, tasks], task_intervals=[original_intervals, current_intervals])
    specs = [dict(row, saved_id=factory.bindings.get((row["kind"], row["ref"]))) for row in cohort]
    index = ResourceTaskIndex(
        tasks,
        start,
        end,
        task_intervals=current_intervals,
        actual_occupancy_refs=current_actual_refs,
    )
    output = []
    for resource, (_, calendar) in zip(cohort, factory.iter_resources(specs, start, end)):
        value = index.window(resource, ResourceCalendar(calendar["days"]))
        # Established aliases keep wall-clock span and concurrent-span meanings.
        output.append({"resource_type": resource["kind"], "resource_ref": resource["ref"],
                       "state": calendar["state"], "calendar": public_archived_calendar(calendar), "window_metrics": value,
                       "arranged_hours": value["span_summed_hours"], "occupied_hours": value["span_occupied_hours"],
                       "overlap_hours": value["overlap_span_hours"], "available_hours": value["available_hours"],
                       "available_occupied_hours": value["occupied_hours"], "outside_available_hours": value["outside_calendar_hours"],
                       "utilization": value["utilization_ratio"], "segments": index.segments(resource)})
    common = {**scope, "cohort_basis": "trial_original_and_current", "cohort": cohort,
              **{kind: resource_summary([row["window_metrics"] for row in output], kind=kind,
                                        identity_issues=index.identity_issues) for kind in ("machine", "operator")}}
    state = "available" if all(row["window_metrics"]["state"] == "complete" for row in output) else "partial"
    return {**scope, "state": state, "resources": output, "resource_common": common}
