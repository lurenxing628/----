"""Candidate comparison metrics from the same verified admission capture only."""

from datetime import datetime
from typing import Mapping

from core.services.workbench.facts.archived_calendar import ArchivedCalendar, archived_calendar_tables
from core.services.workbench.facts.arrangement_segments import occupied_segments_overlap_window
from core.services.workbench.facts.decision_read_models import (
    ALL_RESOURCE_METRIC_KEYS,
    build_resource_metrics_from_summaries,
)
from core.services.workbench.facts.resource_calendar import ResourceCalendar
from core.services.workbench.facts.resource_pressure import pressure_from_index
from core.services.workbench.facts.resource_projection import (
    RESOURCE_METRIC_VERSION,
    OccupancyBudget,
    ResourceTaskIndex,
)
from core.services.workbench.facts.resource_streaming import measure_streamed
from core.services.workbench.facts.resource_summary import resource_summary


def scoped_rows(rows, batch_refs, low: datetime, high: datetime, *, task_intervals):
    """Select displayed task rows (by interval/point or occupied historical segments); changeover sequences are formed before this."""
    result = []
    for row in rows:
        if row["batch_ref"] not in batch_refs:
            continue
        if occupied_segments_overlap_window(task_intervals[row["row_ref"]], row["occupied_segments"], low, high):
            result.append(row)
    return result


def resource_comparison(
    before,
    after,
    start: datetime,
    end: datetime,
    baseline_available,
    resources,
    *,
    calendar_archive,
    task_intervals,
    reference_task_intervals,
    actual_occupancy_refs,
    reference_actual_occupancy_refs,
    resource_business_codes: Mapping[str, str],
):
    """Each resource's whole-window peak on both sides, and each side's cohort totals with the resource metrics the
    decision page reads from the same window facts (``build_resource_metrics_from_summaries``): the per-resource
    rows, the common facts, the (reference, candidate) metric pair, and the (reference, candidate) window rows by
    resource ref those metrics were counted from. ``resources`` is the comparison's common resource catalog
    (``DecisionSource.resource_catalog``), each with its archived id. The calendars take one kernel call; both sides'
    windows are measured and folded in streamed batches within their one occupancy budget (``measure_streamed``)."""
    factory = ArchivedCalendar(archived_calendar_tables(calendar_archive))
    budget = OccupancyBudget()
    indexes = [
        ResourceTaskIndex(
            tasks,
            start,
            end,
            calendar=factory,
            cross_window=True,
            work_available=enabled,
            task_intervals=intervals,
            actual_occupancy_refs=actual_refs,
            budget=budget,
        )
        for tasks, enabled, intervals, actual_refs in (
            (before, baseline_available, reference_task_intervals, reference_actual_occupancy_refs),
            (after, True, task_intervals, actual_occupancy_refs),
        )
    ]
    calendars = [
        (resource, ResourceCalendar(calendar["days"]))
        for resource, calendar in factory.project(resources, start, end, need_pieces=False).resources
    ]
    folds = iter(
        measure_streamed(
            [
                (index, resource, index.window_needs(calendar), calendar)
                for resource, calendar in calendars
                for index in indexes
            ],
            pressure_from_index,
        )
    )
    result, windows = [], ({}, {})
    for resource, _calendar in calendars:
        sides = [next(folds) for _index in indexes]
        for side, side_windows in zip(sides, windows):
            side_windows[resource["ref"]] = side["window_metrics"]
        previous, current = (side["peak_utilization"] for side in sides)
        result.append(
            {
                "resource_ref": resource["ref"],
                "kind": resource["kind"],
                "business_code": resource_business_codes.get(resource["ref"]),
                "label": resource["label"],
                **{
                    name: {"state": side["state"], "peak_utilization": side["peak_utilization"]}
                    for name, side in zip(("before", "after"), sides)
                },
                "delta": None if previous is None or current is None else current - previous,
            }
        )
    summaries = [
        {
            kind: resource_summary(
                side_windows.values(),
                kind=kind,
                identity_issues=index.identity_issues,
                work_available=index.work_available,
            )
            for kind in ("machine", "operator")
        }
        for index, side_windows in zip(indexes, windows)
    ]
    metrics = tuple(
        build_resource_metrics_from_summaries(
            side_summaries, side_windows, resources, index.work_available, keys=ALL_RESOURCE_METRIC_KEYS
        )
        for index, side_windows, side_summaries in zip(indexes, windows, summaries)
    )
    common = {
        "metric_version": RESOURCE_METRIC_VERSION,
        "source": "archived_resource_calendar",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "time_basis": "factory_local",
        "cohort_basis": "all_saved_candidates_and_admission_official",
        "before": summaries[0],
        "after": summaries[1],
    }
    return result, common, metrics, windows
