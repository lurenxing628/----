"""Permanent-operation occupancy rows and the plan-occupancy bit (``BIT_PLAN_OCCUPANCY``) of one ``CMD_PROJECT`` frame.

Resource occupancy rows are the arranged rows a resource index reads: a row that occupies as a whole, or one
report segment of a row whose occupancy is its actual report segments. Each carries its saved ``row_ref`` and its
0-based ``segment_index`` (``None`` for a whole row); ``occupancy_key`` is its key in the interval table and in
the set of rows carrying actual occupancy.

``OccupancyQueries`` is a frame's only contributor of the occupancy bit: callers register sources (a window, and
whether a zero-capacity reservation may look past it), occupancy rows, subjects (one resource on one source) and
their cell queries, ``submit`` once, and after the frame ran ``decode`` the response once. The kernel owns all interval
algebra — the per-operation union, the conflict layers, calendar intersection, zero-capacity evidence, counts,
shift buckets, details and segments; every measure comes back as integer microseconds.
"""

from datetime import datetime
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

from core.infrastructure.kernel_session import KernelProtocolError
from core.infrastructure.wire_codec import (
    BIT_PLAN_OCCUPANCY,
    OCC_GRAIN_SHIFT,
    OCC_GRAIN_WINDOW,
    OCC_SPAN_CALENDAR,
    OCC_SPAN_RESERVATION,
    OccCellRow,
    OccDayCellRow,
    OccQueryInputRow,
    OccRowInputRow,
    OccSourceInputRow,
    OccSubjectInputRow,
    ProjectResponse,
)
from core.shared.local_datetime import us_to_iso

from .project_frame import ProjectFrame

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
    return {
        "code": "resource_identity_unknown",
        "message": "保存任务缺少永久资源身份，资源汇总保留覆盖缺口。",
        "field": kind,
        "kind": kind,
    }


def resource_identity_issues(tasks, start: datetime, end: datetime, *, task_intervals):
    """One window's missing resource identities, read from its occupancy rows without building calendar geometry."""
    return [
        identity_issue(kind)
        for task, _ in occupying_tasks(tasks, start, end, task_intervals=task_intervals)
        for kind in KINDS
        if task[kind] is None
    ]


class OccupancyDetail(NamedTuple):
    """One row strictly intersecting a detail cell: its occupancy-row handle, its span clipped to the cell and the
    part of that span inside the cell's work windows (microseconds)."""

    row: int
    start_us: int
    end_us: int
    inside_us: int


class ConflictSpan(NamedTuple):
    """A span of a detail cell where a planned row is active and active distinct operations exceed the resource
    capacity ``cap``; ``ops`` and ``ranks`` are the active rows' operation indexes and row ranks, ascending and
    distinct."""

    start_us: int
    end_us: int
    ops: Tuple[int, ...]
    ranks: Tuple[int, ...]


class OccupancyCell(NamedTuple):
    """One cell's 15 measures and counts (``measures``, the kernel row); detail cells also list their rows, the
    conflicts of their calendar-clipped pieces and the overlaps of their whole reservation spans."""

    measures: OccCellRow
    details: Tuple[OccupancyDetail, ...]
    calendar_conflicts: Tuple[ConflictSpan, ...]
    reservation_overlaps: Tuple[ConflictSpan, ...]


class OccupancyBucket(NamedTuple):
    """One shift bucket ``[start_us, end_us)``: a policy day's shift union, a known rest stretch, or a stretch of a
    natural day with no proven coverage (``placeholder``). Buckets carry bounds only; their cells are window
    queries."""

    start_us: int
    end_us: int
    group_day: int
    placeholder: int


class OccupancySegment(NamedTuple):
    start_us: int
    end_us: int
    layers: int


class OccupancyConflictSegment(NamedTuple):
    """A sub-segment of a block overlapping the work windows where a planned row is active and active distinct
    operations exceed the resource capacity ``cap``: the block's layer count and the operations whose union meets
    the sub-segment (ascending indexes)."""

    start_us: int
    end_us: int
    layers: int
    ops: Tuple[int, ...]


class OccupancySubject(NamedTuple):
    segments: Tuple[OccupancySegment, ...]
    segments_truncated: bool
    conflict_segments: Tuple[OccupancyConflictSegment, ...]
    day_cells: Tuple[OccDayCellRow, ...]


class OccupancyQueries:
    """The occupancy bit of one frame. Subjects are named by kind and the frame directory's permanent key."""

    def __init__(self, frame: ProjectFrame) -> None:
        self.frame = frame
        self._sources: List[OccSourceInputRow] = []
        self._rows: List[OccRowInputRow] = []
        self._subjects: Dict[Tuple[int, bool, int], int] = {}
        self._subject_rows: List[OccSubjectInputRow] = []
        self._queries: List[Tuple[int, OccQueryInputRow]] = []
        self._order: List[int] = []

    def source(self, start_us: int, end_excl_us: int, *, cross_window: bool) -> int:
        self._sources.append(OccSourceInputRow(self.frame.window(start_us, end_excl_us), cross_window))
        return len(self._sources) - 1

    def row(self, source: int, arrangement: int, *, actual: bool, rank: int = 0, segment: int = 0) -> int:
        """Register one positive occupancy row (an arrangement meeting the source window); returns its handle, the
        ``row`` of its details."""
        self._rows.append(OccRowInputRow(arrangement, source, actual, rank, segment))
        return len(self._rows) - 1

    def subject(
        self,
        source: int,
        kind: str,
        key: str,
        *,
        segments: bool = False,
        multi_only: bool = False,
        conflict_segments: bool = False,
        day_cells: bool = False,
    ) -> int:
        """One resource on one source; registering it again adds what the new call asks for (its segments stay
        multi-operation only while every caller asking for segments wants only those)."""
        operator = kind == "operator"
        index = (self.frame.operators if operator else self.frame.machines)[key]
        handle = self._subjects.setdefault((source, operator, index), len(self._subject_rows))
        if handle == len(self._subject_rows):
            self._subject_rows.append(
                OccSubjectInputRow(
                    source, operator, index, segments, multi_only and segments, conflict_segments, day_cells
                )
            )
            return handle
        row = self._subject_rows[handle]
        self._subject_rows[handle] = row._replace(
            need_segments=row.need_segments or segments,
            segments_multi_only=(row.segments_multi_only or not row.need_segments)
            and (multi_only or not segments)
            and (row.need_segments or segments),
            need_conflict_segments=row.need_conflict_segments or conflict_segments,
            need_day_cells=row.need_day_cells or day_cells,
        )
        return handle

    def window(self, subject: int, low_us: int, high_us: int, *, whole: bool = False, details: bool = False) -> int:
        """One cell over ``[low_us, high_us]``; ``whole`` counts every row of the subject (the source window)."""
        self._queries.append((subject, OccQueryInputRow(0, OCC_GRAIN_WINDOW, low_us, high_us, whole, details)))
        return len(self._queries) - 1

    def shift(self, subject: int, low_us: int, high_us: int) -> int:
        """The bounds of every shift bucket of ``[low_us, high_us]``."""
        self._queries.append((subject, OccQueryInputRow(0, OCC_GRAIN_SHIFT, low_us, high_us, False, False)))
        return len(self._queries) - 1

    def submit(self) -> None:
        """Set the occupancy bit: subjects in the kernel's canonical order (source, machines before operators,
        resource index), queries naming them by that order."""
        self._order = sorted(range(len(self._subject_rows)), key=lambda handle: self._subject_rows[handle][:3])
        position = {handle: rank for rank, handle in enumerate(self._order)}
        self.frame.add(
            BIT_PLAN_OCCUPANCY,
            occ_sources=self._sources,
            occ_rows=self._rows,
            occ_subjects=[self._subject_rows[handle] for handle in self._order],
            occ_queries=[query._replace(subject_idx=position[subject]) for subject, query in self._queries],
        )

    def decode(self, response: ProjectResponse) -> "OccupancyResult":
        """Cut the response in registration order; every table must be consumed exactly."""
        reader = _Reader(response)
        queries: List[Any] = []
        for (_subject, query), facts in zip(self._queries, response.occ_query_facts):
            if query.grain == OCC_GRAIN_WINDOW:
                queries.append(reader.cell())
                continue
            queries.append([OccupancyBucket(*row) for row in reader.take("occ_buckets", facts.bucket_count)])
        subjects: Dict[int, OccupancySubject] = {}
        facts_by_position = response.occ_subject_facts
        for rank, handle in enumerate(self._order):
            facts = facts_by_position[rank]
            segments = tuple(OccupancySegment(*row) for row in reader.take("occ_segments", facts.segment_count))
            conflicts = tuple(
                OccupancyConflictSegment(
                    row.start_us, row.end_us, row.layers, reader.ops("occ_conflict_segment_ops", row.op_count)
                )
                for row in reader.take("occ_conflict_segments", facts.conflict_segment_count)
            )
            subjects[handle] = OccupancySubject(segments, facts.segments_truncated, conflicts, ())
        for rank, handle in enumerate(self._order):
            subjects[handle] = subjects[handle]._replace(
                day_cells=tuple(reader.take("occ_day_cells", facts_by_position[rank].day_cell_count))
            )
        reader.finish(len(self._queries), len(self._order))
        return OccupancyResult(queries, subjects)


class _Reader:
    """Sequential cursors over the occupancy tables of one response."""

    def __init__(self, response: ProjectResponse) -> None:
        self.response = response
        self._tables: Dict[str, Sequence[Any]] = {
            "occ_cells": response.occ_cells,
            "occ_day_cells": response.occ_day_cells,
            "occ_buckets": response.occ_buckets,
            "occ_details": response.occ_details,
            "occ_spans": response.occ_spans,
            "occ_span_ops": response.occ_span_ops,
            "occ_span_row_ranks": response.occ_span_row_ranks,
            "occ_segments": response.occ_segments,
            "occ_conflict_segments": response.occ_conflict_segments,
            "occ_conflict_segment_ops": response.occ_conflict_segment_ops,
        }
        self.cursor: Dict[str, int] = dict.fromkeys(self._tables, 0)

    def take(self, table: str, count: int) -> Sequence[Any]:
        start = self.cursor[table]
        self.cursor[table] = start + count
        return self._tables[table][start : start + count]

    def ops(self, table: str, count: int) -> Tuple[int, ...]:
        return tuple(row.op_idx for row in self.take(table, count))

    def cell(self) -> OccupancyCell:
        (measures,) = self.take("occ_cells", 1)
        details = tuple(OccupancyDetail(*row) for row in self.take("occ_details", measures.detail_count))
        spans: Dict[int, List[ConflictSpan]] = {OCC_SPAN_CALENDAR: [], OCC_SPAN_RESERVATION: []}
        for row in self.take("occ_spans", measures.span_count):
            spans[row.kind].append(
                ConflictSpan(
                    row.start_us,
                    row.end_us,
                    self.ops("occ_span_ops", row.op_count),
                    tuple(item.row_rank for item in self.take("occ_span_row_ranks", row.row_count)),
                )
            )
        return OccupancyCell(measures, details, tuple(spans[OCC_SPAN_CALENDAR]), tuple(spans[OCC_SPAN_RESERVATION]))

    def finish(self, queries: int, subjects: int) -> None:
        response = self.response
        if (len(response.occ_query_facts), len(response.occ_subject_facts)) != (queries, subjects) or any(
            self.cursor[table] != len(rows) for table, rows in self._tables.items()
        ):
            raise KernelProtocolError("aps-solver 的计划占用响应行数与登记的查询对不上")


class OccupancyResult:
    """One frame's occupancy results, read by the handles registration returned."""

    def __init__(self, queries: List[Any], subjects: Dict[int, OccupancySubject]) -> None:
        self._queries, self._subjects = queries, subjects

    def cell(self, query: int) -> OccupancyCell:
        return self._queries[query]

    def buckets(self, query: int) -> List[OccupancyBucket]:
        return self._queries[query]

    def subject(self, handle: int) -> OccupancySubject:
        return self._subjects[handle]


def format_conflict_spans(spans: Sequence[ConflictSpan], operation_refs: Sequence[str], row_refs: Sequence[str]):
    """Conflict spans as public rows; ``operation_refs``/``row_refs`` name the indexes and ranks the frame used."""
    return [
        {
            "start": us_to_iso(span.start_us),
            "end": us_to_iso(span.end_us),
            "operation_refs": [operation_refs[op] for op in span.ops],
            "row_refs": [row_refs[rank] for rank in span.ranks],
        }
        for span in spans
    ]
