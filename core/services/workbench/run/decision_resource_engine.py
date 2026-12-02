"""One frozen resource cohort, calendar and interval index for each decision read."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import AbstractSet, Any, Callable, Dict, List, Optional, Sequence

from core.models.workbench_run_candidate import local_time, reject
from core.services.workbench.facts.archived_calendar import ArchivedCalendar, archived_calendar_tables
from core.services.workbench.facts.candidate_values import corrupt
from core.services.workbench.facts.decision_read_models import (
    build_resource_metrics_from_summaries,
    group_internal_resource_rows,
    window_overlap_bounds,
)
from core.services.workbench.facts.official_scope_coverage import official_scope_coverage
from core.services.workbench.facts.resource_calendar import ResourceCalendar
from core.services.workbench.facts.resource_intervals import OccupancyKey, occupancy_key
from core.services.workbench.facts.resource_pressure import DEFAULT_PRESSURE_THRESHOLD
from core.services.workbench.facts.resource_projection import (
    ResourceTaskIndex,
    calendar_period_bounds,
    period_identity,
    resource_summary,
)

from .decision_impact import drill_target

KINDS = ("machine", "operator")
DELTA_FIELDS = ("available_hours", "occupied_hours", "summed_load_hours", "outside_calendar_hours", "overlap_hours",
                "utilization_ratio", "demand_ratio", "peak_utilization", "span_occupied_hours", "span_summed_hours", "span_overlap_hours", "overlap_span_hours")


def resource_deltas(before, after, fields=DELTA_FIELDS):
    return {key: after[key] - before[key] if before.get(key) is not None and after.get(key) is not None else None for key in fields}


def _named(cell, resource):
    """Name one decision side's resource cell by the comparison catalog's name for its resource."""
    cell["label"] = resource["label"]
    return cell


class _LazyArchivedCalendar:
    """Load and decode calendar_json only when non-precomputed window or period slicing runs."""

    def __init__(self, source):
        self._source = source
        self._inner = None

    def iter_resources(self, resources, start, end):
        if self._inner is None:
            self._inner = ArchivedCalendar(archived_calendar_tables(self._source.calendar_archive),
                                           source_ref=self._source.run["run_ref"])
        return self._inner.iter_resources(resources, start, end)


@dataclass(frozen=True)
class ResourceWindowInput:
    """One fixed resource window: its calendar, frozen resource cohort and each compared side's arranged tasks."""
    start: datetime
    end: datetime
    calendar: Any
    resources: List[Dict[str, Any]]
    reference_available: bool
    side_tasks: Callable[[str], List[Dict[str, Any]]]
    task_intervals: Callable[[str], Dict[OccupancyKey, Any]]
    actual_occupancy_refs: Callable[[str], AbstractSet[OccupancyKey]]
    computation_key: Callable[[str], str]


def decision_window_input(source):
    """A decision read's window: archived calendar, admission cohort and the reference/candidate sides."""
    calendar = _LazyArchivedCalendar(source)
    win_start, win_end = source.window_bounds
    return ResourceWindowInput(
        win_start, win_end, calendar, source.resource_catalog,
        source.arrangement_available("reference"),
        side_tasks=lambda key: source.resource_before_tasks if key == "reference" else source.resource_tasks(key),
        task_intervals=source.resource_task_intervals,
        actual_occupancy_refs=source.resource_actual_refs,
        computation_key=source.computation_key)


class ResourceWindowMetrics:
    """Per-resource windows, kind summaries and resource metrics of one ``ResourceWindowInput``."""

    def __init__(self, inputs):
        self.inputs = inputs
        self.start, self.end, self.calendar = inputs.start, inputs.end, inputs.calendar
        self.resources = inputs.resources
        self._resource_by_ref = {row["ref"]: row for row in self.resources}
        self.tasks = {}
        self.indexes, self._window_rows, self._summaries, self._groups = {}, {}, {}, {}
        self._calendars = {}

    def _work_available(self, key):
        """Every compared candidate has its saved tasks; only the reference side may have no arrangement source."""
        return key != "reference" or self.inputs.reference_available

    def index(self, key):
        key = self.inputs.computation_key(key)
        if key not in self.indexes:
            if key not in self.tasks:
                self.tasks[key] = self.inputs.side_tasks(key)
            self.indexes[key] = ResourceTaskIndex(
                self.tasks[key], self.start, self.end, work_available=self._work_available(key),
                task_intervals=self.inputs.task_intervals(key), retain_statistics_values=False,
                actual_occupancy_refs=self.inputs.actual_occupancy_refs(key))
        return self.indexes[key]

    def resource(self, ref, kind):
        item = self._resource_by_ref.get(ref)
        if item is None or item["kind"] != kind:
            reject("entity_not_found", "该资源不在当前共同归档资源集合，请重新选择。", 404)
        return item

    def _ensure_windows(self, keys, resources, threshold):
        keys = list(dict.fromkeys(self.inputs.computation_key(key) for key in keys))
        pending = [resource for resource in resources if any((key, resource["ref"], threshold) not in self._window_rows for key in keys)]
        if not pending:
            return
        self._prepare_calendars(pending)
        for resource in pending:
            ref, calendar = resource["ref"], self._calendars[resource["ref"]]
            for key in keys:
                if (key, ref, threshold) not in self._window_rows:
                    self._window_rows[key, ref, threshold] = self.index(key).window(resource, calendar, threshold=threshold)

    def window_row(self, key, ref, threshold=DEFAULT_PRESSURE_THRESHOLD):
        """One resource's window on one side at one attention line; computed on first use through the shared window path."""
        self._ensure_windows([key], [self._resource_by_ref[ref]], threshold)
        return self._window_rows[self.inputs.computation_key(key), ref, threshold]

    def _prepare_calendars(self, resources):
        pending = [resource for resource in resources if resource["ref"] not in self._calendars]
        for ref, calendar in self.calendar.iter_resources(pending, self.start, self.end):
            self._calendars[ref] = ResourceCalendar(calendar["days"])

    def resource_calendar(self, resource):
        self._prepare_calendars([resource])
        return self._calendars[resource["ref"]]

    def prepare_keys(self, keys):
        self._ensure_windows(keys, self.resources, DEFAULT_PRESSURE_THRESHOLD)

    def summary(self, key, kind, threshold=DEFAULT_PRESSURE_THRESHOLD):
        key = self.inputs.computation_key(key)
        if (key, kind, threshold) not in self._summaries:
            resources = [resource for resource in self.resources if resource["kind"] == kind]
            self._ensure_windows([key], resources, threshold)
            index = self.index(key)
            self._summaries[key, kind, threshold] = resource_summary(
                [self._window_rows[key, resource["ref"], threshold] for resource in resources], kind=kind,
                identity_issues=index.identity_issues, work_available=index.work_available)
        return self._summaries[key, kind, threshold]

    def metrics(self, key):
        key = self.inputs.computation_key(key)
        summaries = {kind: self.summary(key, kind) for kind in KINDS}
        w_rows = {row["ref"]: self._window_rows[key, row["ref"], DEFAULT_PRESSURE_THRESHOLD] for row in self.resources}
        return build_resource_metrics_from_summaries(summaries, w_rows, self.resources, self._work_available(key))


class DecisionResources(ResourceWindowMetrics):
    """The decision workspace's resource reads: selected/reference pairs, coverage, drills and periods."""

    def __init__(self, source):
        super().__init__(decision_window_input(source))
        self.source = source
        self._seeded_cohorts = set()
        self._seeded_details = set()
        self._precomputed_metrics = {}
        self._precomputed_day_filter_summaries = {}
        self._precomputed_drill_bounds = {}

    def _seed_cohort(self, key):
        comp = self.inputs.computation_key(key)
        if comp in self._seeded_cohorts:
            return
        self._seeded_cohorts.add(comp)
        cohort = self.source.precomputed_resource_cohort(comp)
        if cohort is None:
            return
        for kind in KINDS:
            self._summaries[comp, kind, DEFAULT_PRESSURE_THRESHOLD] = cohort["summaries"][kind]
        self._precomputed_metrics[comp] = cohort["metrics"]

    def _seed_details(self, key):
        comp = self.inputs.computation_key(key)
        if comp in self._seeded_details:
            return
        self._seeded_details.add(comp)
        details = self.source.precomputed_resource_details(comp)
        if details is None:
            return
        for ref, row in details["window_rows"].items():
            self._window_rows[comp, ref, DEFAULT_PRESSURE_THRESHOLD] = row
        for ref, d_summary in details["day_filter_summaries"].items():
            self._precomputed_day_filter_summaries[comp, ref] = d_summary
        self._precomputed_drill_bounds[comp] = details["drill_bounds"]

    def default_day_heatmap_cells(
        self, resource_refs: Sequence[str], shown_keys: Sequence[str]
    ) -> Dict[str, List[Dict[str, Any]]]:
        if not resource_refs:
            return {}
        ref_comp = self.inputs.computation_key("reference")
        sel_comp = self.inputs.computation_key(self.source.selected_ref)
        fetched = {comp: self.source.precomputed_resource_day_periods(comp, resource_refs, shown_keys)
                   for comp in dict.fromkeys((ref_comp, sel_comp))}
        before_map = fetched[ref_comp]
        after_map = fetched[sel_comp]
        cells_by_ref: Dict[str, List[Dict[str, Any]]] = {}
        for res_ref in resource_refs:
            resource = self._resource_by_ref[res_ref]
            cells = []
            for gk in shown_keys:
                pair_key = (res_ref, gk)
                if pair_key not in before_map or pair_key not in after_map:
                    corrupt()
                previous = _named(before_map[pair_key], resource)
                selected = previous if ref_comp == sel_comp else _named(after_map[pair_key], resource)
                cells.append({
                    **{key: selected[key] for key in ("key", "bucket_key", "group_key", "date", "grain", "start", "end", "placeholder")},
                    "before": previous, "after": selected, "deltas": resource_deltas(previous, selected),
                })
            cells_by_ref[res_ref] = cells
        return cells_by_ref

    def prepare_keys(self, keys):
        missing = []
        for key in keys:
            comp = self.inputs.computation_key(key)
            self._seed_cohort(comp)
            if comp not in self._precomputed_metrics:
                missing.append(key)
        if missing:
            super().prepare_keys(missing)

    def window_row(self, key, ref, threshold=DEFAULT_PRESSURE_THRESHOLD):
        if threshold == DEFAULT_PRESSURE_THRESHOLD:
            self._seed_details(key)
        return super().window_row(key, ref, threshold)

    def summary(self, key, kind, threshold=DEFAULT_PRESSURE_THRESHOLD):
        if threshold == DEFAULT_PRESSURE_THRESHOLD:
            self._seed_cohort(key)
        return super().summary(key, kind, threshold)

    def metrics(self, key):
        comp = self.inputs.computation_key(key)
        self._seed_cohort(comp)
        if comp in self._precomputed_metrics:
            return self._precomputed_metrics[comp]
        return super().metrics(comp)

    def pair(self, resource, threshold):
        """Both sides' windows of ``resource``; a candidate compared with itself shares one cell."""
        selected_ref = self.source.selected_ref
        before = _named(self.window_row("reference", resource["ref"], threshold), resource)
        after = (before if self.inputs.computation_key("reference") == self.inputs.computation_key(selected_ref)
                 else _named(self.window_row(selected_ref, resource["ref"], threshold), resource))
        return {"before": before, "after": after, "deltas": resource_deltas(before, after)}

    def _coverage_sets(self, key):
        source = self.source
        members = source.official_members
        official = set(members["operation_refs"])
        if key == "reference" and source.comparison_mode == "admission_official":
            arranged = set(source.memberships.refs(source.official["operation_refs"], "operation"))
        else:
            arranged = source.scheduled_refs(key) if key != "reference" or source.reference_ref else set()
        values = official_scope_coverage(official, arranged)
        if key != "reference" or source.comparison_mode == "candidates":
            deferred = source.deferred_refs
            expected = set(source.memberships.refs(source.context["expected_operation_refs"], "operation"))
            unplanned = expected - arranged
        else:
            active = source.active_operation_refs
            deferred = source.reference_deferred_refs & active
            unplanned = active - arranged - deferred
        return members, values, unplanned, deferred

    def coverage_operation_refs(self, key):
        _members, values, unplanned, deferred = self._coverage_sets(key)
        return {
            "missing_formal_operation_refs": values["missing_official_operations"],
            "unplanned_operation_refs": sorted(unplanned),
            "deferred_operation_refs": sorted(deferred),
        }

    def coverage(self, key, *, details=False):
        members, values, unplanned, deferred = self._coverage_sets(key)
        missing_refs = values["missing_official_operations"]
        result = {
            "formal_state": members["identity"]["state"],
            "formal_operation_count": values["official_operation_count"],
            "covered_formal_operation_count": values["covered_official_operation_count"],
            "missing_formal_operation_count": len(missing_refs),
            "formal_coverage_complete": values["covers_official_scope"],
            "unplanned_operation_count": len(unplanned),
            "deferred_operation_count": len(deferred),
        }
        if details:
            missing = set(missing_refs)
            result["missing_formal_arrangements"] = [{k: row[k] for k in (
                "operation_ref", "row_ref", "batch_ref", "batch_label", "process_label", "start", "end")}
                for row in self.source.official_tasks if row["operation_ref"] in missing] if missing else []
        return result

    def overview_coverage(self, key):
        return {"machine": self.summary(key, "machine"), "operator": self.summary(key, "operator"), "formal": self.coverage(key)}

    def task_group(self, key):
        key = self.source.computation_key(key)
        if key not in self._groups:
            if key not in self.tasks:
                self.tasks[key] = self.inputs.side_tasks(key)
            self._groups[key] = group_internal_resource_rows(self.tasks[key])
        return self._groups[key]

    def resource_drill(self, key, resource, *, window_bounds):
        """The drill to ``resource``'s occupancy rows on this side that overlap the window."""
        if self.source.is_default_window and window_bounds == self.source.window_bounds:
            comp = self.inputs.computation_key(key)
            self._seed_details(comp)
            if comp in self._precomputed_drill_bounds:
                raw_bounds = self._precomputed_drill_bounds[comp].get(resource["ref"])
                bounds = None if raw_bounds is None else (local_time(raw_bounds[0]), local_time(raw_bounds[1]))
                return self.drill(key, resource, task_bounds=bounds, window_bounds=window_bounds)
        bounds = window_overlap_bounds(self.task_group(key)[resource["ref"]], self.inputs.task_intervals(key), window_bounds)
        return self.drill(key, resource, task_bounds=bounds, window_bounds=window_bounds)

    def drill(self, key, resource, *, task_bounds, window_bounds):
        """The drill to ``resource`` over the window, widened to ``task_bounds`` (None: the window alone)."""
        source = self.source
        value = drill_target(
            source, batch_ref=None, before=key == "reference",
            window_bounds=window_bounds, task_bounds=task_bounds,
        )
        if value is None:
            return None
        value.update(resource_view=source.resource_view, resource_kind=resource["kind"], resource_ref=resource["ref"], comparison_tab="resources")
        return value

    def rows(self, resources, threshold):
        """One row of both sides' windows at ``threshold`` for each of ``resources``."""
        if threshold == DEFAULT_PRESSURE_THRESHOLD:
            self._seed_details(self.source.selected_ref)
            self._seed_details("reference")
        self._ensure_windows([self.source.selected_ref, "reference"], resources, threshold)
        return [{"resource_ref": res["ref"], "resource_kind": res["kind"], "label": res["label"], **self.pair(res, threshold)}
                for res in resources]

    def period_facts(self, resource, *, threshold, grain, start: datetime, end: datetime):
        return self.index(self.source.selected_ref).period_facts(
            resource, self.resource_calendar(resource), threshold=threshold, grain=grain, start=start, end=end
        )

    def filter_summary(self, resource, *, threshold, grain, start: datetime, end: datetime, daily_peak):
        if grain == "day" and start == self.start and end == self.end:
            if threshold == DEFAULT_PRESSURE_THRESHOLD and self.source.is_default_window and self.source.rows:
                comp = self.inputs.computation_key(self.source.selected_ref)
                self._seed_details(comp)
                summary_key = (comp, resource["ref"])
                if summary_key not in self._precomputed_day_filter_summaries:
                    corrupt()
                return self._precomputed_day_filter_summaries[summary_key]
            summary = self.index(self.source.selected_ref).day_filter_summary(
                resource, self.resource_calendar(resource), threshold=threshold)
            if summary is not None:
                return summary
        return _period_summary(self.period_facts(resource, threshold=threshold, grain=grain, start=start, end=end), daily_peak)

    def period_bounds(self, resource, *, grain, start: Optional[datetime] = None, end: Optional[datetime] = None):
        return calendar_period_bounds(
            self.resource_calendar(resource), self.start, self.end, grain, start=start, end=end
        )

    def periods(
        self,
        resource,
        *,
        threshold,
        grain="day",
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
        details=False,
        include_drill=True,
        group_keys=None,
        period_bounds=None,
    ):
        """Both sides' periods of ``resource``, measured bucket by bucket over the same bounds. ``details`` adds each
        side's tasks and conflicts and, with ``include_drill``, the period's, each task's and each conflict's drill (an
        export reads no drill). A candidate compared with itself has one side: both sides share its cell."""
        bounds = (
            self.period_bounds(resource, grain=grain, start=start, end=end)
            if period_bounds is None
            else period_bounds
        )
        calendar = self.resource_calendar(resource)
        reference, selected = self.index("reference"), self.index(self.source.selected_ref)
        sides = [("reference", reference)] if reference is selected else [
            ("reference", reference), (self.source.selected_ref, selected)]
        result = []
        for bound in bounds:
            first, last, group, placeholder = bound
            identity = period_identity(first, last, group, placeholder, grain)
            if group_keys is not None and identity["group_key"] not in group_keys:
                continue
            cells = [_named(index.period_cell(resource, calendar, bound, grain=grain, threshold=threshold), resource)
                     for _key, index in sides]
            value = {**identity, "before": cells[0], "after": cells[-1], "deltas": resource_deltas(cells[0], cells[-1])}
            if details:
                bucket_bounds = first, last
                if include_drill:
                    value["drill"] = {
                        "selected": self.resource_drill(self.source.selected_ref, resource, window_bounds=bucket_bounds),
                        "reference": self.resource_drill("reference", resource, window_bounds=bucket_bounds)}
                for (key, index), cell in zip(sides, cells):
                    detail, conflict_spans = index.period_details(resource, calendar, bound)
                    cell.update(detail)
                    if include_drill:
                        self._side_drills(key, resource, cell, bucket_bounds, conflict_spans)
            result.append(value)
        return result

    def _side_drills(self, key, resource, side, period_bounds, conflict_spans):
        """Each of one side's period tasks and conflicts gets its drill over the period [start, end); ``conflict_spans``
        are the spans of ``side["conflicts"]`` in order (``ResourceTaskIndex.period_details``)."""
        intervals = self.inputs.task_intervals(key)
        spans_by_row_ref = defaultdict(list)
        for task in side["tasks"]:
            span = intervals[occupancy_key(task)]
            spans_by_row_ref[task["row_ref"]].append(span)
            task["drill"] = self.drill(key, resource, task_bounds=span, window_bounds=period_bounds)
            if task["drill"] is not None:
                task["drill"].update(operation_ref=task["operation_ref"], selected_row_ref=task["row_ref"])
                if task["segment_index"] is not None:
                    task["drill"]["selected_segment_index"] = task["segment_index"]
        for conflict, (c_low, c_high, _ops, _rows) in zip(side["conflicts"], conflict_spans):
            # A conflict sweeps the tasks' calendar-clipped spans, so every row it names has a task overlapping it.
            hit_spans = [span for ref in conflict["row_refs"] for span in spans_by_row_ref[ref]
                         if span[0] < c_high and span[1] > c_low]
            conflict["drill"] = self.drill(key, resource, task_bounds=(min(s for s, _ in hit_spans), max(e for _, e in hit_spans)),
                                           window_bounds=(c_low, c_high))


def _period_summary(periods, daily_peak):
    values = periods
    state = "complete" if all(row["state"] == "complete" for row in values) else "unavailable" if all(
        row["state"] == "unavailable" for row in values) else "partial"
    result: Dict[str, Any] = {"state": state}
    for field in ("high_pressure", "demand_overload", "zero_capacity_task", "conflict"):
        flags = [row[field] for row in values]
        result[field] = True if True in flags else None if None in flags else False
    for field in ("high_pressure_period_count", "demand_overload_period_count", "conflict_period_count"):
        counts = [row[field] for row in values]
        result[field] = sum(counts) if all(value is not None for value in counts) else None
    peaks = [row["utilization_ratio"] for row in values if row["utilization_ratio"] is not None]
    result["period_peak_utilization"] = max(peaks) if peaks and result["state"] == "complete" else None
    result["daily_peak_utilization"] = daily_peak
    result["high_pressure_periods"] = [period for row in values for period in row["high_pressure_periods"]]
    result["unknown_period_count"] = sum(row["state"] != "complete" for row in values)
    return result
