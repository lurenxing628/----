"""One frozen resource cohort, calendar and interval index for each decision read.

Each read measures in batches: the calendars of the resources it reads in one kernel call, then the whole windows of
every resource it lists, its pressure filters and its periods in streamed batches within its read scope's occupancy
budget, each batch folded before the next is measured (``measure_streamed``; the cells stay for the read's later
periods and attention lines while the scope's cells fit its budget).
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from typing import AbstractSet, Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from core.models.workbench_run_candidate import reject
from core.services.workbench.facts.archived_calendar import ArchivedCalendar, archived_calendar_tables
from core.services.workbench.facts.decision_read_models import (
    ALL_RESOURCE_METRIC_KEYS,
    build_resource_metrics_from_summaries,
    compared_resources,
    group_internal_resource_rows,
    window_overlap_bounds,
)
from core.services.workbench.facts.official_scope_coverage import official_scope_coverage
from core.services.workbench.facts.resource_calendar import ResourceCalendar
from core.services.workbench.facts.resource_intervals import OccupancyKey, occupancy_key
from core.services.workbench.facts.resource_pressure import DEFAULT_PRESSURE_THRESHOLD
from core.services.workbench.facts.resource_projection import OccupancyBudget, ResourceTaskIndex, prepare_measures
from core.services.workbench.facts.resource_streaming import measure_streamed
from core.services.workbench.facts.resource_summary import resource_summary
from core.services.workbench.facts.resource_values import PeriodBound, period_identity

from .decision_impact import drill_target

KINDS = ("machine", "operator")


def _named(cell, resource):
    """Name one decision side's resource cell by the comparison catalog's name for its resource."""
    cell["label"] = resource["label"]
    return cell


@dataclass(frozen=True)
class ResourceWindowInput:
    """One fixed resource window: its calendar (read on first use: a read answered by the saved default cohorts
    decodes no calendar), frozen resource cohort, each compared side's arranged tasks and the occupancy budget of the
    read scope its indexes measure in."""

    start: datetime
    end: datetime
    calendar: Callable[[], ArchivedCalendar]
    resources: List[Dict[str, Any]]
    reference_available: bool
    side_tasks: Callable[[str], List[Dict[str, Any]]]
    task_intervals: Callable[[str], Dict[OccupancyKey, Any]]
    actual_occupancy_refs: Callable[[str], AbstractSet[OccupancyKey]]
    computation_key: Callable[[str], str]
    budget: OccupancyBudget


def decision_window_input(source):
    """A decision read's window: archived calendar, admission cohort and the reference/candidate sides."""
    win_start, win_end = source.window_bounds
    return ResourceWindowInput(
        win_start,
        win_end,
        lambda: ArchivedCalendar(archived_calendar_tables(source.calendar_archive), source_ref=source.run["run_ref"]),
        source.resource_catalog,
        source.arrangement_available("reference"),
        side_tasks=lambda key: source.resource_before_tasks if key == "reference" else source.resource_tasks(key),
        task_intervals=source.resource_task_intervals,
        actual_occupancy_refs=source.resource_actual_refs,
        computation_key=source.computation_key,
        budget=source.occupancy_budget,
    )


class ResourceWindowMetrics:
    """Per-resource windows, kind summaries and resource metrics of one ``ResourceWindowInput``."""

    def __init__(self, inputs):
        self.inputs = inputs
        self.start, self.end = inputs.start, inputs.end
        self.resources = inputs.resources
        self._resource_by_ref = {row["ref"]: row for row in self.resources}
        self.tasks = {}
        self.indexes, self._window_rows, self._summaries, self._groups = {}, {}, {}, {}
        # 整窗按天筛选的摘要，与整窗行同一遍逐日折叠得出（``ResourceTaskIndex.window_facts``）。
        self._day_filters: Dict[Any, Optional[Dict[str, Any]]] = {}
        self._calendars = {}

    @cached_property
    def archived(self) -> ArchivedCalendar:
        """The window's archived calendar, built on first use (``ResourceWindowInput.calendar``)."""
        return self.inputs.calendar()

    def _work_available(self, key):
        """Every compared candidate has its saved tasks; only the reference side may have no arrangement source."""
        return key != "reference" or self.inputs.reference_available

    def index(self, key):
        key = self.inputs.computation_key(key)
        if key not in self.indexes:
            if key not in self.tasks:
                self.tasks[key] = self.inputs.side_tasks(key)
            self.indexes[key] = ResourceTaskIndex(
                self.tasks[key],
                self.start,
                self.end,
                calendar=self.archived,
                cross_window=True,
                work_available=self._work_available(key),
                task_intervals=self.inputs.task_intervals(key),
                actual_occupancy_refs=self.inputs.actual_occupancy_refs(key),
                budget=self.inputs.budget,
            )
        return self.indexes[key]

    def resource(self, ref, kind):
        item = self._resource_by_ref.get(ref)
        if item is None or item["kind"] != kind:
            reject("entity_not_found", "该资源不在当前共同归档资源集合，请重新选择。", 404)
        return item

    def prepare_windows(self, keys, resources, threshold):
        """Measure every window of ``resources`` on each side of ``keys`` at ``threshold`` not measured yet: their
        calendars in one call, then their cells in streamed batches, each side's index folding each resource once into
        its window row and whole-window day filter (``window_facts``)."""
        keys = list(dict.fromkeys(self.inputs.computation_key(key) for key in keys))
        pending = [
            (key, resource)
            for resource in resources
            for key in keys
            if (key, resource["ref"], threshold) not in self._window_rows
        ]
        if not pending:
            return
        self._prepare_calendars([resource for _key, resource in pending])
        folds = measure_streamed(
            [
                (
                    self.index(key),
                    resource,
                    self.index(key).window_needs(self._calendars[resource["ref"]]),
                    self._calendars[resource["ref"]],
                )
                for key, resource in pending
            ],
            lambda index, resource, calendar: index.window_facts(resource, calendar, threshold=threshold),
        )
        for (key, resource), (row, day_filter) in zip(pending, folds):
            self._window_rows[key, resource["ref"], threshold] = row
            self._day_filters[key, resource["ref"], threshold] = day_filter

    def window_row(self, key, ref, threshold=DEFAULT_PRESSURE_THRESHOLD):
        """One resource's window on one side at one attention line; computed on first use through the shared window path."""
        self.prepare_windows([key], [self._resource_by_ref[ref]], threshold)
        return self._window_rows[self.inputs.computation_key(key), ref, threshold]

    def _prepare_calendars(self, resources):
        pending = list(
            {resource["ref"]: resource for resource in resources if resource["ref"] not in self._calendars}.values()
        )
        if not pending:
            return
        for resource, calendar in self.archived.project(pending, self.start, self.end, need_pieces=False).resources:
            self._calendars[resource["ref"]] = ResourceCalendar(calendar["days"])

    def prepare_keys(self, keys):
        self.prepare_windows(keys, self.resources, DEFAULT_PRESSURE_THRESHOLD)

    def summary(self, key, kind, threshold=DEFAULT_PRESSURE_THRESHOLD):
        key = self.inputs.computation_key(key)
        if (key, kind, threshold) not in self._summaries:
            resources = [resource for resource in self.resources if resource["kind"] == kind]
            self.prepare_windows([key], resources, threshold)
            index = self.index(key)
            self._summaries[key, kind, threshold] = resource_summary(
                [self._window_rows[key, resource["ref"], threshold] for resource in resources],
                kind=kind,
                identity_issues=index.identity_issues,
                work_available=index.work_available,
            )
        return self._summaries[key, kind, threshold]

    def metrics(self, key, *, keys: AbstractSet[str], threshold=DEFAULT_PRESSURE_THRESHOLD):
        """The resource metrics ``keys`` of one side at ``threshold``, measuring only the resource kinds they name."""
        key = self.inputs.computation_key(key)
        kinds = tuple(kind for kind in KINDS if any(name.startswith(kind + "_") for name in keys))
        summaries = {kind: self.summary(key, kind, threshold) for kind in kinds}
        w_rows = {
            row["ref"]: self._window_rows[key, row["ref"], threshold] for row in self.resources if row["kind"] in kinds
        }
        return build_resource_metrics_from_summaries(
            summaries, w_rows, self.resources, self._work_available(key), keys=keys
        )


class DecisionResources(ResourceWindowMetrics):
    """The decision workspace's resource reads: selected/reference pairs, coverage, drills and periods."""

    def __init__(self, source):
        super().__init__(decision_window_input(source))
        self.source = source
        self._seeded_cohorts = set()
        self._precomputed_metrics = {}
        self._display_segment_index_map: Dict[str, Dict[OccupancyKey, Optional[int]]] = {}

    def _seed_cohort(self, key, *, metric_keys: AbstractSet[str]):
        """Seed one side's precomputed summaries and ``metric_keys`` (resource metric keys; empty: summaries only)."""
        comp = self.inputs.computation_key(key)
        if comp in self._seeded_cohorts:
            cached = self._precomputed_metrics.get(comp)
            if cached is not None:
                missing = metric_keys - cached.keys()
                if missing:
                    extra = self.source.precomputed_resource_cohort(comp, metric_keys=missing, include_summaries=False)
                    cached.update(extra["metrics"])
            return
        self._seeded_cohorts.add(comp)
        cohort = self.source.precomputed_resource_cohort(comp, metric_keys=metric_keys)
        if cohort is None:
            return
        for kind in KINDS:
            self._summaries[comp, kind, DEFAULT_PRESSURE_THRESHOLD] = cohort["summaries"][kind]
        self._precomputed_metrics[comp] = cohort["metrics"]

    def materialize(self, keys) -> None:
        """Read what ``prepare_keys`` and ``summary`` measure ``keys`` from: a side without a precomputed default
        cohort measures its windows (``materialize_windows``); a side with one only checks it is there, its cohort
        expanded once when measured (``_seed_cohort``)."""
        missing = [key for key in keys if not self.source.has_precomputed_resource_cohort(key)]
        if missing:
            self.materialize_windows(missing)

    def materialize_windows(self, keys) -> None:
        """Read the archived calendar and each side's occupancy a resource window of ``keys`` measures."""
        _ = self.source.calendar_archive
        for key in keys:
            self.source.side_occupancy(key)

    def prepare_keys(self, keys, *, metric_keys: AbstractSet[str]):
        missing = []
        for key in keys:
            comp = self.inputs.computation_key(key)
            self._seed_cohort(comp, metric_keys=metric_keys)
            if comp not in self._precomputed_metrics:
                missing.append(key)
        if missing:
            super().prepare_keys(missing)

    def summary(self, key, kind, threshold=DEFAULT_PRESSURE_THRESHOLD):
        if threshold == DEFAULT_PRESSURE_THRESHOLD:
            self._seed_cohort(key, metric_keys=frozenset())
        return super().summary(key, kind, threshold)

    def metrics(self, key, *, keys: AbstractSet[str], threshold=DEFAULT_PRESSURE_THRESHOLD):
        """The precomputed cohort answers the default attention line; another line reuses this read's own windows."""
        comp = self.inputs.computation_key(key)
        if threshold == DEFAULT_PRESSURE_THRESHOLD:
            self._seed_cohort(comp, metric_keys=keys)
            if comp in self._precomputed_metrics:
                cached = self._precomputed_metrics[comp]
                return cached if keys == ALL_RESOURCE_METRIC_KEYS else {k: v for k, v in cached.items() if k in keys}
        return super().metrics(comp, keys=keys, threshold=threshold)

    def pair(self, resource, threshold):
        """Both sides' windows of ``resource``; a candidate compared with itself shares one cell."""
        selected_ref = self.source.selected_ref
        before = _named(self.window_row("reference", resource["ref"], threshold), resource)
        after = (
            before
            if self.inputs.computation_key("reference") == self.inputs.computation_key(selected_ref)
            else _named(self.window_row(selected_ref, resource["ref"], threshold), resource)
        )
        return compared_resources(before, after)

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

    def materialize_coverage_details(self, keys) -> None:
        """Read the admission plan's arrangements a detailed ``coverage`` of ``keys`` lists missing official
        operations from, when any side misses one."""
        if any(self.coverage_operation_refs(key)["missing_formal_operation_refs"] for key in keys):
            _ = self.source.official_tasks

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
            result["missing_formal_arrangements"] = (
                [
                    {
                        k: row[k]
                        for k in (
                            "operation_ref",
                            "row_ref",
                            "batch_ref",
                            "batch_label",
                            "process_label",
                            "start",
                            "end",
                        )
                    }
                    for row in self.source.official_tasks
                    if row["operation_ref"] in missing
                ]
                if missing
                else []
            )
        return result

    def overview_coverage(self, key):
        return {
            "machine": self.summary(key, "machine"),
            "operator": self.summary(key, "operator"),
            "formal": self.coverage(key),
        }

    def task_group(self, key):
        key = self.source.computation_key(key)
        if key not in self._groups:
            if key not in self.tasks:
                self.tasks[key] = self.inputs.side_tasks(key)
            self._groups[key] = group_internal_resource_rows(self.tasks[key])
        return self._groups[key]

    def resource_drill(self, key, resource, *, window_bounds):
        """The drill to ``resource``'s occupancy rows on this side that overlap the window."""
        bounds = window_overlap_bounds(
            self.task_group(key)[resource["ref"]], self.inputs.task_intervals(key), window_bounds
        )
        return self.drill(key, resource, task_bounds=bounds, window_bounds=window_bounds)

    def drill(self, key, resource, *, task_bounds, window_bounds):
        """The drill to ``resource`` over the window, widened to ``task_bounds`` (None: the window alone)."""
        source = self.source
        value = drill_target(
            source,
            batch_ref=None,
            before=key == "reference",
            window_bounds=window_bounds,
            task_bounds=task_bounds,
        )
        if value is None:
            return None
        value.update(
            resource_view=source.resource_view,
            resource_kind=resource["kind"],
            resource_ref=resource["ref"],
            comparison_tab="resources",
        )
        return value

    def rows(self, resources, threshold):
        """One row of both sides' windows at ``threshold`` for each of ``resources``."""
        self.prepare_windows([self.source.selected_ref, "reference"], resources, threshold)
        return [
            {
                "resource_ref": res["ref"],
                "resource_kind": res["kind"],
                "label": res["label"],
                **self.pair(res, threshold),
            }
            for res in resources
        ]

    def period_bounds(self, resource, *, grain, start: Optional[datetime] = None, end: Optional[datetime] = None):
        """``resource``'s periods over ``start``..``end`` (the window by default); both sides share its calendar."""
        return self.index(self.source.selected_ref).period_bounds(resource, grain=grain, start=start, end=end)

    def prepare_bounds(self, resources, *, grain, start: Optional[datetime] = None, end: Optional[datetime] = None):
        """Measure the shift buckets ``period_bounds`` reads of each of ``resources`` in one call (natural periods
        read none); they are no cells, so the read keeps them."""
        if grain != "shift":
            return
        selected = self.index(self.source.selected_ref)
        prepare_measures(
            [(selected, resource, selected.bounds_needs(grain=grain, start=start, end=end)) for resource in resources]
        )

    def _sides(self):
        """The compared sides' indexes; a candidate compared with itself is one side."""
        reference, selected = self.index("reference"), self.index(self.source.selected_ref)
        return (
            [("reference", reference)]
            if reference is selected
            else [("reference", reference), (self.source.selected_ref, selected)]
        )

    def pressure_filters(self, resources, *, threshold, grain, start: datetime, end: datetime, reference_window: bool):
        """Each of ``resources``' pressure filter over the pressure window ``start``..``end``: the reference's window
        there when ``reference_window`` (else None) and the selected side's filter summary. Both sides' whole windows
        are measured first (``prepare_windows``): a whole-window day filter is the selected window's own day filter;
        any other filter measures and folds the selected side's periods (and at hour grain both sides' pressure
        windows, the displayed hours) resource by resource in streamed batches."""
        selected_ref = self.source.selected_ref
        self.prepare_windows([selected_ref, "reference"], resources, threshold)
        selected_key, reference_key = (
            self.inputs.computation_key(selected_ref),
            self.inputs.computation_key("reference"),
        )

        def rows(key):
            return [self._window_rows[key, resource["ref"], threshold] for resource in resources]

        if grain == "day" and start == self.start and end == self.end:
            # 决策窗口恒有起止先后，整窗都有日筛选摘要。
            bases = [self._day_filters[selected_key, resource["ref"], threshold] for resource in resources]
            return [
                (before if reference_window else None, _filter_summary(base, after))
                for base, before, after in zip(bases, rows(reference_key), rows(selected_key))
            ]
        hour = grain == "hour"
        selected, reference = self.index(selected_ref), self.index("reference")
        referenced = hour and reference_window and reference is not selected
        self.prepare_bounds(resources, grain=grain, start=start, end=end)

        def requests():
            # 班次桶已在上面一次测好且不算单元格，各批都留着；这里只列各时段的单元格。
            for resource in resources:
                calendar = self._calendars[resource["ref"]]
                bounds = self.period_bounds(resource, grain=grain, start=start, end=end)
                yield (
                    selected,
                    resource,
                    (selected.window_needs(calendar, start, end) if hour else [])
                    + selected.period_needs(calendar, bounds, grain=grain),
                    (calendar, bounds),
                )
                if referenced:
                    yield reference, resource, reference.window_needs(calendar, start, end), (calendar, bounds)

        def fold(index, resource, value):
            calendar, bounds = value
            window = index.window(resource, calendar, threshold=threshold, start=start, end=end) if hour else None
            return window, None if index is not selected else _period_summary(
                index.period_facts(resource, calendar, bounds=bounds, threshold=threshold, grain=grain)
            )

        folds = iter(measure_streamed(requests(), fold))
        result = []
        for before, after in zip(rows(reference_key), rows(selected_key)):
            window, summary = next(folds)
            window = window if hour else after
            if reference_window and hour:
                before = next(folds)[0] if referenced else window
            result.append((before if reference_window else None, _filter_summary(summary, window)))
        return result

    def periods(
        self,
        items: Sequence[Tuple[Mapping[str, Any], Sequence[PeriodBound]]],
        *,
        threshold,
        grain,
        details=False,
        include_drill=True,
    ):
        """Both sides' periods of each ``(resource, bounds)`` of ``items``, measured over the same bounds and folded
        period by period in streamed batches, however many periods they list. ``details`` adds each side's tasks
        and conflicts and, with ``include_drill``, the period's, each task's and each conflict's drill (an export
        reads no drill). A candidate compared with itself has one side: both sides share its cell."""
        self._prepare_calendars([resource for resource, _bounds in items])
        sides = self._sides()

        def requests():
            for resource, bounds in items:
                calendar = self._calendars[resource["ref"]]
                for bound in bounds:
                    for _key, index in sides:
                        yield (
                            index,
                            resource,
                            index.period_needs(calendar, [bound], grain=grain, details=details),
                            bound,
                        )

        def fold(index, resource, bound):
            calendar = self._calendars[resource["ref"]]
            cell = _named(index.period_cell(resource, calendar, bound, grain=grain, threshold=threshold), resource)
            if not details:
                return cell, []
            detail, conflict_spans = index.period_details(resource, calendar, bound)
            cell.update(detail)
            return cell, conflict_spans

        folds = iter(measure_streamed(requests(), fold))
        result = []
        for resource, bounds in items:
            values = []
            for first, last, group, placeholder in bounds:
                cells = [next(folds) for _side in sides]
                value = {
                    **period_identity(first, last, group, placeholder, grain),
                    **compared_resources(cells[0][0], cells[-1][0]),
                }
                if details and include_drill:
                    bucket_bounds = first, last
                    value["drill"] = {
                        "selected": self.resource_drill(
                            self.source.selected_ref, resource, window_bounds=bucket_bounds
                        ),
                        "reference": self.resource_drill("reference", resource, window_bounds=bucket_bounds),
                    }
                    for (key, _index), (cell, conflict_spans) in zip(sides, cells):
                        self._side_drills(key, resource, cell, bucket_bounds, conflict_spans)
                values.append(value)
            result.append(values)
        return result

    def _display_segment_indexes(self, key: str) -> Dict[OccupancyKey, Optional[int]]:
        comp = self.inputs.computation_key(key)
        if comp not in self._display_segment_index_map:
            self._display_segment_index_map[comp] = {
                occupancy_key(row): row["display_segment_index"] for row in self.tasks[comp]
            }
        return self._display_segment_index_map[comp]

    def _side_drills(self, key, resource, side, period_bounds, conflict_spans):
        """One side's period tasks, saved actual fragments off the work windows and conflicts each get a drill over the
        period [start, end); ``conflict_spans`` are the spans of ``side["conflicts"]`` in order (``period_details``)."""
        intervals, display_indexes = self.inputs.task_intervals(key), self._display_segment_indexes(key)
        spans_by_row_ref = defaultdict(list)
        for task in side["tasks"]:
            spans_by_row_ref[task["row_ref"]].append(intervals[occupancy_key(task)])
        # 班外已保存实绩段：时段内班表完整、班内占用为 0 的实绩段（不在 tasks 里），同样定位到它的工序。
        outside_actuals = [row for row in side["reservations"] if row["is_actual"] and row["occupied_hours"] == 0]
        for task in side["tasks"] + outside_actuals:
            occ_key = occupancy_key(task)
            task["drill"] = self.drill(key, resource, task_bounds=intervals[occ_key], window_bounds=period_bounds)
            if task["drill"] is not None:
                task["drill"].update(operation_ref=task["operation_ref"], selected_row_ref=task["row_ref"])
                display_index = display_indexes[occ_key]
                if display_index is not None:
                    task["drill"]["selected_segment_index"] = display_index
        for conflict, (c_low, c_high, _ops, _rows) in zip(side["conflicts"], conflict_spans):
            # A conflict sweeps the tasks' calendar-clipped spans, so every row it names has a task overlapping it.
            hit_spans = [
                span
                for ref in conflict["row_refs"]
                for span in spans_by_row_ref[ref]
                if span[0] < c_high and span[1] > c_low
            ]
            conflict["drill"] = self.drill(
                key,
                resource,
                task_bounds=(min(s for s, _ in hit_spans), max(e for _, e in hit_spans)),
                window_bounds=(c_low, c_high),
            )


def _period_summary(values):
    state = (
        "complete"
        if all(row["state"] == "complete" for row in values)
        else "unavailable"
        if all(row["state"] == "unavailable" for row in values)
        else "partial"
    )
    result: Dict[str, Any] = {"state": state}
    for field in ("high_pressure", "demand_overload", "conflict"):
        flags = [row[field] for row in values]
        result[field] = True if True in flags else None if None in flags else False
    for field in ("high_pressure_period_count", "demand_overload_period_count", "conflict_period_count"):
        counts = [row[field] for row in values]
        result[field] = sum(counts) if all(value is not None for value in counts) else None
    peaks = [row["utilization_ratio"] for row in values if row["utilization_ratio"] is not None]
    result["period_peak_utilization"] = max(peaks) if peaks and result["state"] == "complete" else None
    result["high_pressure_periods"] = [period for row in values for period in row["high_pressure_periods"]]
    result["unknown_period_count"] = sum(row["state"] != "complete" for row in values)
    return result


def _filter_summary(base, window):
    """A pressure filter's summary: its periods' (or whole window's day) summary with the window's own flags."""
    return {
        **base,
        **{
            field: window[field]
            for field in ("off_shift_actual_work", "zero_capacity_reservation", "daily_peak_utilization")
        },
    }
