"""Permanent-operation task intervals, counted and queried without daily rescans.

Resource occupancy rows are the arranged rows a resource index reads: a row that occupies as a whole, or one
report segment of a row whose occupancy is its actual report segments. Each carries its saved ``row_ref`` and its
0-based ``segment_index`` (``None`` for a whole row); ``occupancy_key`` is its key in the interval table and in
the set of rows carrying actual occupancy.
"""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import datetime
from typing import AbstractSet, Any, Dict, List, Optional, Tuple

from core.services.capacity.plan_calendar_intervals import segments, union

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


class ResourceIntervals:
    """One resource's occupancy rows and independent operation demand segments."""

    def __init__(
        self,
        rows: List[Tuple[datetime, datetime, Dict[str, Any]]],
        *,
        actual_row_refs: AbstractSet[OccupancyKey] = frozenset(),
    ):
        self.rows = sorted(rows, key=_row_order)
        self.starts = [row[0] for row in self.rows]
        self.ends = sorted(row[1] for row in self.rows)
        self.actual_row_refs = actual_row_refs
        grouped = defaultdict(list)
        actual_ops = set()
        for start, end, task in rows:
            op_ref = task["operation_ref"]
            grouped[op_ref].append((start, end))
            if actual_row_refs and occupancy_key(task) in actual_row_refs:
                actual_ops.add(op_ref)
        self.operations = {ref: union(values) for ref, values in grouped.items()}
        self.intervals = [item for values in self.operations.values() for item in values]
        if len(actual_ops) > 1:
            planned_intervals = [
                item for ref, values in self.operations.items() if ref not in actual_ops for item in values
            ]
            actual_envelope = union(span for ref in actual_ops for span in self.operations[ref])
            self.conflict_intervals = planned_intervals + actual_envelope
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


def sweep_conflict_spans(rows, start, end, *, actual_row_refs: AbstractSet[OccupancyKey]):
    """Sweep active rows on native datetimes, merging contiguous identical conflict spans before DTO formatting."""
    events = defaultdict(list)
    for index, (low, high, task) in enumerate(rows):
        events[max(start, low)].append((True, index, task))
        events[min(end, high)].append((False, index, task))
    active, previous, spans = {}, None, []
    for at in sorted(events):
        operations = sorted({task["operation_ref"] for task in active.values()})
        has_planned = not actual_row_refs or any(
            occupancy_key(task) not in actual_row_refs for task in active.values()
        )
        if previous is not None and previous < at and len(operations) > 1 and has_planned:
            row_refs = sorted({task["row_ref"] for task in active.values()})
            if spans and spans[-1][1] == previous and spans[-1][2] == operations and spans[-1][3] == row_refs:
                spans[-1] = (spans[-1][0], at, operations, row_refs)
            else:
                spans.append((previous, at, operations, row_refs))
        for adding, index, task in events[at]:
            if adding:
                active[index] = task
            else:
                active.pop(index, None)
        previous = at
    return spans


def format_conflict_spans(spans):
    return [
        {"start": low.isoformat(), "end": high.isoformat(), "operation_refs": operations, "row_refs": row_refs}
        for low, high, operations, row_refs in spans
    ]
