"""Candidate comparison metrics from the same verified admission capture only."""

from datetime import datetime

from core.services.workbench.facts.archived_calendar import ArchivedCalendar, archived_calendar_tables
from core.services.workbench.facts.resource_calendar import ResourceCalendar
from core.services.workbench.facts.resource_pressure import pressure_from_index
from core.services.workbench.facts.resource_projection import (
    RESOURCE_METRIC_VERSION,
    ResourceTaskIndex,
    resource_summary,
)


def scoped_rows(rows, batch_refs, low: datetime, high: datetime, *, task_intervals):
    """Select displayed task rows; changeover sequences are formed before this."""
    result = []
    for row in rows:
        if row["batch_ref"] not in batch_refs:
            continue
        first, last = task_intervals[row["row_ref"]]
        if first == last:
            if low <= first < high:
                result.append(row)
        elif first < high and last > low:
            result.append(row)
    return result


def resource_comparison(before, after, start: datetime, end: datetime, baseline_available, resources, *,
                        calendar_archive, task_intervals, reference_task_intervals,
                        actual_occupancy_refs, reference_actual_occupancy_refs):
    """Each resource's whole-window peak on both sides; the window facts only feed the cohort totals. ``resources``
    is the comparison's common resource catalog (``DecisionSource.resource_catalog``), each with its archived id."""
    factory = ArchivedCalendar(archived_calendar_tables(calendar_archive))
    indexes = [
        ResourceTaskIndex(
            tasks, start, end, work_available=enabled, task_intervals=intervals,
            retain_statistics_values=False, actual_occupancy_refs=actual_refs,
        )
        for tasks, enabled, intervals, actual_refs in (
            (before, baseline_available, reference_task_intervals, reference_actual_occupancy_refs),
            (after, True, task_intervals, actual_occupancy_refs),
        )
    ]
    result, windows = [], ([], [])
    for resource, (_, calendar) in zip(resources, factory.iter_resources(resources, start, end)):
        normalized_calendar = ResourceCalendar(calendar["days"])
        sides = [pressure_from_index(index, resource, normalized_calendar, include_days=False) for index in indexes]
        for index, side, side_windows in zip(indexes, sides, windows):
            side_windows.append(side["window_metrics"])
            index.release(resource)
        previous, current = (side["peak_utilization"] for side in sides)
        result.append({"resource_ref": resource["ref"], "kind": resource["kind"], "label": resource["label"],
                       **{name: {"state": side["state"], "peak_utilization": side["peak_utilization"]}
                          for name, side in zip(("before", "after"), sides)},
                       "delta": None if previous is None or current is None else current - previous})
    common = {"metric_version": RESOURCE_METRIC_VERSION, "source": "archived_resource_calendar",
              "start": start.isoformat(), "end": end.isoformat(), "time_basis": "factory_local", "cohort_basis": "all_saved_candidates_and_admission_official",
              **{side: {kind: resource_summary(side_windows, kind=kind, identity_issues=index.identity_issues,
                                              work_available=index.work_available) for kind in ("machine", "operator")}
                 for side, index, side_windows in zip(("before", "after"), indexes, windows)}}
    return result, common
