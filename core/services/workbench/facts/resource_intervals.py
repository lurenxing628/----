"""Permanent-operation task intervals, counted and queried without daily rescans.

Resource occupancy rows are the arranged rows a resource index reads: a row that occupies as a whole, or one
report segment of a row whose occupancy is its actual report segments. Each carries its saved ``row_ref`` and its
0-based ``segment_index`` (``None`` for a whole row); ``occupancy_key`` is its key in the interval table and in
the set of rows carrying actual occupancy.
"""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import datetime
from itertools import tee
from typing import AbstractSet, Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple

from core.services.capacity.plan_calendar_intervals import (
    HOUR_MICROSECONDS,
    IntervalIndex,
    intersection,
    interval_microseconds,
    segments,
    union,
    union_sorted,
)

KINDS = ("machine", "operator")

OccupancyKey = Tuple[str, Optional[int]]


def occupancy_key(task) -> OccupancyKey:
    """An occupancy row's key: its saved row and its report-segment index (``None`` for a whole row)."""
    return task["row_ref"], task["segment_index"]


def resource_cohort(task_pools, *, task_intervals):
    """Saved resource identities involved across every compared object's occupancy rows, in ``(kind, ref)`` order:
    each identity as the first row naming it carries it, with its ``kind``. Occupancy reads only ``kind`` and
    ``ref``; a source that keeps resource names carries each one along as ``label``."""
    resources = {}
    for source_index, tasks in enumerate(task_pools):
        for task in tasks:
            interval = task_intervals[source_index][occupancy_key(task)]
            if task["source"] == "external" or interval[0] == interval[1]:
                continue
            for kind in KINDS:
                value = task[kind]
                if value is not None:
                    resources.setdefault((kind, value["ref"]), dict(value, kind=kind))
    return [resources[key] for key in sorted(resources)]


def occupying_tasks(tasks, low, high, *, task_intervals):
    """Occupancy rows occupying a resource inside [low, high); external work and point events never do."""
    for task in tasks:
        interval = task_intervals[occupancy_key(task)]
        if task["source"] == "external" or interval[0] == interval[1] or not (interval[0] < high and interval[1] > low):
            continue
        yield task, interval


def identity_issue(kind):
    return {"code": "resource_identity_unknown", "message": "保存任务缺少永久资源身份，资源汇总保留覆盖缺口。",
            "field": kind, "kind": kind}


def resource_identity_issues(tasks, start: datetime, end: datetime, *, task_intervals):
    """One window's missing resource identities, read from its occupancy rows without building calendar geometry."""
    return [identity_issue(kind)
            for task, _ in occupying_tasks(tasks, start, end, task_intervals=task_intervals)
            for kind in KINDS if task[kind] is None]


class _OverlapNode:
    """Balanced interval tree enumerates only rows intersecting a requested day."""

    def __init__(self, rows):
        middle = len(rows) // 2
        self.row = rows[middle]
        self.left = _OverlapNode(rows[:middle]) if middle else None
        self.right = _OverlapNode(rows[middle + 1:]) if middle + 1 < len(rows) else None
        self.low = rows[0][0]
        self.high = max(self.row[1], self.left.high if self.left else self.row[1],
                        self.right.high if self.right else self.row[1])

    def query(self, start, end, result):
        if self.high <= start or self.low >= end:
            return
        if self.left:
            self.left.query(start, end, result)
        if self.row[0] < end and self.row[1] > start:
            result.append(self.row)
        if self.right:
            self.right.query(start, end, result)


def _row_order(row):
    """Rows by time, then saved row and segment; a whole row sorts before its own segments."""
    task = row[2]
    segment_index = task["segment_index"]
    return row[0], row[1], task["row_ref"], -1 if segment_index is None else segment_index


def _subtract(
    left: List[Tuple[datetime, datetime]],
    right: List[Tuple[datetime, datetime]],
) -> List[Tuple[datetime, datetime]]:
    """Sorted disjoint intervals in ``left`` outside ``right`` (both sorted, disjoint, positive)."""
    result: List[Tuple[datetime, datetime]] = []
    j, count = 0, len(right)
    for start, end in left:
        cursor = start
        while j < count and right[j][1] <= cursor:
            j += 1
        while j < count and right[j][0] < end:
            if right[j][0] > cursor:
                result.append((cursor, right[j][0]))
            if right[j][1] >= end:
                cursor = end
                break
            cursor = right[j][1]
            j += 1
        if cursor < end:
            result.append((cursor, end))
    return result


class ResourceIntervals:
    """One resource's occupancy rows and independent operation demand segments."""

    def __init__(
        self,
        rows: List[Tuple[datetime, datetime, Dict[str, Any]]],
        *,
        actual_row_refs: AbstractSet[OccupancyKey] = frozenset(),
        planned_full_spans: Sequence[Tuple[datetime, datetime]] = (),
    ):
        self.rows = sorted(rows, key=_row_order)
        self.starts = [row[0] for row in self.rows]
        self.ends = sorted(row[1] for row in self.rows)
        self.actual_row_refs = actual_row_refs
        grouped = defaultdict(list)
        actual_grouped = defaultdict(list)
        actual_spans: List[Tuple[datetime, datetime]] = []
        has_planned = False
        for start, end, task in self.rows:
            op_ref = task["operation_ref"]
            key = occupancy_key(task)
            span = (start, end)
            grouped[op_ref].append(span)
            if actual_row_refs and key in actual_row_refs:
                actual_grouped[op_ref].append(span)
                actual_spans.append(span)
            else:
                has_planned = True
        self.operations = {ref: union_sorted(values) for ref, values in grouped.items()}
        self.intervals = [item for values in self.operations.values() for item in values]
        # 工作证据分别保留：已保存的现场实绩段（归并），以及归并前的整道计划预约完整未裁剪区间（供先判定后裁窗）。
        self.actual_intervals = union_sorted(actual_spans)
        self.planned_spans = tuple(planned_full_spans)
        if len(actual_grouped) > 1:
            # 同工序去重、跨工序逐段判冲突：任意时刻并发层数 = 活跃预约工序数 + (存在仅实绩活跃工序 ? 1 : 0)，
            # 纯实绩段彼此重叠归并成单层实占包络不计冲突，但同一工序自身的预约段始终按预约独立参与冲突汇总。
            if not has_planned:
                self.conflict_intervals = self.actual_intervals
            else:
                mixed_refs = {ref for ref, spans in actual_grouped.items() if len(spans) < len(grouped[ref])}
                planned_grouped: Dict[Any, List[Tuple[datetime, datetime]]] = defaultdict(list)
                if mixed_refs:
                    for start, end, task in self.rows:
                        op_ref = task["operation_ref"]
                        if op_ref in mixed_refs and occupancy_key(task) not in actual_row_refs:
                            planned_grouped[op_ref].append((start, end))
                planned_intervals: List[Tuple[datetime, datetime]] = []
                actual_only_spans: List[Tuple[datetime, datetime]] = []
                for ref, op_spans in self.operations.items():
                    if ref not in actual_grouped:
                        planned_intervals.extend(op_spans)
                    elif ref not in planned_grouped:
                        actual_only_spans.extend(op_spans)
                    else:
                        planned_spans = union_sorted(planned_grouped[ref])
                        planned_intervals.extend(planned_spans)
                        actual_only_spans.extend(_subtract(union_sorted(actual_grouped[ref]), planned_spans))
                self.conflict_intervals = planned_intervals + union(actual_only_spans)
        else:
            self.conflict_intervals = self.intervals
        self._tree = None
        self._swept = None

    @property
    def swept(self):
        if self._swept is None:
            self._swept = segments(self.intervals)
        return self._swept

    def adopt_sweep(self, swept):
        """Keep the identical sweep a utilization measurement already made of these intervals."""
        self._swept = swept

    def counts(self, start, end):
        if start == end:
            return 0, 0
        tasks = bisect_left(self.starts, end) - bisect_right(self.ends, start)
        operations = len({row[2]["operation_ref"] for row in self.overlapping(start, end)})
        return tasks, operations

    def overlapping(self, start, end):
        if not self.rows or start == end:
            return []
        if self._tree is None:
            self._tree = _OverlapNode(self.rows)
        result = []
        self._tree.query(start, end, result)
        return result


class PeriodWorkEvidence(NamedTuple):
    """One period's dual-signal work evidence hours:
    - ``known_span_hours``: arrangement span on known calendar days;
    - ``actual_hours``: saved actual fragments;
    - ``actual_outside_hours``: saved actual fragments on known calendar days outside work windows (Signal A True);
    - ``actual_unknown_hours``: saved actual fragments on unknown calendar days (Signal A None);
    - ``zero_cap_true_hours``: whole planned reservations proven 0 work-window overlap inside known coverage (Signal B True);
    - ``zero_cap_unknown_hours``: whole planned reservations with 0 known work-window overlap and incomplete coverage (Signal B None)."""
    known_span_hours: float
    actual_hours: float
    actual_outside_hours: float
    actual_unknown_hours: float
    zero_cap_true_hours: float
    zero_cap_unknown_hours: float


def _clip_to_window(start: datetime, end: datetime, low: datetime, high: datetime) -> Tuple[datetime, datetime]:
    return max(start, low), min(end, high)


def _whole_reservation_zero_capacity_spans(
    planned_spans: Tuple[Tuple[datetime, datetime], ...],
    *,
    low: datetime,
    high: datetime,
    known_coverage: List[Tuple[datetime, datetime]],
    windows: List[Tuple[datetime, datetime]],
    extra_calendar: Optional[
        Callable[[datetime, datetime], Tuple[List[Tuple[datetime, datetime]], List[Tuple[datetime, datetime]]]]
    ] = None,
) -> Tuple[List[Tuple[datetime, datetime]], List[Tuple[datetime, datetime]]]:
    """先按相交计划预约的完整未裁剪区间核对归档冻结班表，再裁剪至请求显示窗 [low, high] 投影至日/周/小时格。"""
    if not planned_spans:
        return [], []
    known_cov_idx = IntervalIndex.from_normalized(known_coverage)
    windows_idx = IntervalIndex.from_normalized(windows)
    points = sorted({pt for start, end in planned_spans for pt in (start, end)})
    win_prefix = dict(zip(points, windows_idx.prefix_values_at_sorted(points)))
    cov_prefix = dict(zip(points, known_cov_idx.prefix_values_at_sorted(points)))
    confirmed: List[Tuple[datetime, datetime]] = []
    unknown: List[Tuple[datetime, datetime]] = []
    need_extra: List[Tuple[datetime, datetime]] = []
    for start, end in planned_spans:
        if win_prefix[end] - win_prefix[start] > 0:
            continue
        span_us = interval_microseconds(start, end)
        cov_us = cov_prefix[end] - cov_prefix[start]
        if cov_us == span_us:
            confirmed.append(_clip_to_window(start, end, low, high))
        elif start < low or end > high:
            need_extra.append((start, end))
        else:
            unknown.append(_clip_to_window(start, end, low, high))
    if need_extra:
        if extra_calendar is None:
            for start, end in need_extra:
                unknown.append(_clip_to_window(start, end, low, high))
        else:
            left_min = min((s for s, _ in need_extra if s < low), default=None)
            right_max = max((e for _, e in need_extra if e > high), default=None)
            ext_cov: List[Tuple[datetime, datetime]] = list(known_coverage)
            ext_win: List[Tuple[datetime, datetime]] = list(windows)
            if left_min is not None:
                l_cov, l_win = extra_calendar(left_min, low)
                ext_cov.extend(l_cov)
                ext_win.extend(l_win)
            if right_max is not None:
                r_cov, r_win = extra_calendar(high, right_max)
                ext_cov.extend(r_cov)
                ext_win.extend(r_win)
            full_cov_idx = IntervalIndex(ext_cov)
            full_win_idx = IntervalIndex(ext_win)
            ext_points = sorted({pt for start, end in need_extra for pt in (start, end)})
            ext_win_prefix = dict(zip(ext_points, full_win_idx.prefix_values_at_sorted(ext_points)))
            ext_cov_prefix = dict(zip(ext_points, full_cov_idx.prefix_values_at_sorted(ext_points)))
            for start, end in need_extra:
                if ext_win_prefix[end] - ext_win_prefix[start] > 0:
                    continue
                span_us = interval_microseconds(start, end)
                if ext_cov_prefix[end] - ext_cov_prefix[start] == span_us:
                    confirmed.append(_clip_to_window(start, end, low, high))
                else:
                    unknown.append(_clip_to_window(start, end, low, high))
    return union(confirmed), union(unknown)


class WorkEvidence:
    """One resource's dual-signal arrangement & actual evidence against its calendar's known days and work windows,
    indexed once in O(W + N log W) so any period reads its ``PeriodWorkEvidence``."""

    def __init__(self, span, intervals: ResourceIntervals, known_coverage, windows, *, low: datetime, high: datetime,
                 extra_calendar=None):
        zero_cap_true, zero_cap_unknown = _whole_reservation_zero_capacity_spans(
            intervals.planned_spans,
            low=low,
            high=high,
            known_coverage=known_coverage,
            windows=windows,
            extra_calendar=extra_calendar,
        )
        self._indexes = tuple(IntervalIndex.from_normalized(values) for values in (
            intersection(span, known_coverage),
            intervals.actual_intervals,
            _subtract(intersection(intervals.actual_intervals, known_coverage), windows),
            _subtract(intervals.actual_intervals, known_coverage),
            zero_cap_true,
            zero_cap_unknown,
        ))

    def between(self, low, high) -> PeriodWorkEvidence:
        return PeriodWorkEvidence(*(index.hours_between(low, high) for index in self._indexes))

    def at_boundaries(self, boundaries):
        """Each adjacent pair of the ordered ``boundaries``' evidence, from the same cumulative indexes as ``between``."""
        points = tee(boundaries, len(self._indexes))
        prefixes = zip(*(index.prefix_values_at_sorted(ordered) for index, ordered in zip(self._indexes, points)))
        previous = next(prefixes)
        for current in prefixes:
            yield PeriodWorkEvidence(*((right - left) / HOUR_MICROSECONDS for left, right in zip(previous, current)))
            previous = current


def sweep_conflict_spans(rows, start, end, *, actual_row_refs: AbstractSet[OccupancyKey]):
    """Sweep active rows on native datetimes, merging contiguous identical conflict spans before DTO formatting."""
    if len(rows) < 2:
        return []
    if actual_row_refs and all(occupancy_key(task) in actual_row_refs for _, _, task in rows):
        return []
    events = defaultdict(list)
    for index, (low, high, task) in enumerate(rows):
        is_planned = not actual_row_refs or occupancy_key(task) not in actual_row_refs
        events[max(start, low)].append((True, index, task, is_planned))
        events[min(end, high)].append((False, index, task, is_planned))
    active, planned_count, previous, spans = {}, 0, None, []
    for at in sorted(events):
        if previous is not None and previous < at and planned_count > 0 and len(active) > 1:
            operation_set = {task["operation_ref"] for task in active.values()}
            if len(operation_set) > 1:
                operations = sorted(operation_set)
                row_refs = sorted({task["row_ref"] for task in active.values()})
                if spans and spans[-1][1] == previous and spans[-1][2] == operations and spans[-1][3] == row_refs:
                    spans[-1] = (spans[-1][0], at, operations, row_refs)
                else:
                    spans.append((previous, at, operations, row_refs))
        for adding, index, task, is_planned in events[at]:
            if adding:
                active[index] = task
                if is_planned:
                    planned_count += 1
            else:
                active.pop(index)
                if is_planned:
                    planned_count -= 1
        previous = at
    return spans


def format_conflict_spans(spans):
    return [
        {"start": low.isoformat(), "end": high.isoformat(), "operation_refs": operations, "row_refs": row_refs}
        for low, high, operations, row_refs in spans
    ]
