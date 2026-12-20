"""The kernel frames that measure resource task index reads.

An index read names what it needs of one resource (``Need``); ``measure_frame`` runs one ``CMD_PROJECT`` frame for a
batch of such needs over one calendar context, an archive's (``ArchivedCalendar``) or that of sources that were not
read (``UnreadCalendar``), and stores each result in the index's per-resource ``Measured`` cells. ``frame_cost`` is a
need's share of the frame budget in the cells the kernel returns for it; ``read_cells`` names the measured cells a
read keeps resident while it is measured and folded (``ReadCells``, what an ``OccupancyBudget`` keeps when it makes
room).
"""

from __future__ import annotations

import dataclasses
from typing import (
    TYPE_CHECKING,
    AbstractSet,
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

from core.models.duration import DAY_US
from core.models.workbench_load_limits import MAX_CALENDAR_DATES
from core.shared.local_datetime import us_to_datetime

from .archived_calendar import ArchivedCalendar
from .calendar_days import natural_day_bounds
from .calendar_inputs import unread_calendar_encoder
from .project_frame import ProjectFrame
from .resource_intervals import KINDS, OccupancyBucket, OccupancyCell, OccupancyKey, OccupancyQueries, occupancy_key

if TYPE_CHECKING:
    from .resource_projection import ResourceTaskIndex

# 内核日历视界最多 3661 个策略日（3660 个可查询自然日再加前一日）。
_HORIZON_DAYS = MAX_CALENDAR_DATES + 1

#: One occupancy row of an index: the row, its whole interval in microseconds, and whether it is actual.
IndexRow = Tuple[Dict[str, Any], Tuple[int, int], bool]


class CompactOccupancyRow(NamedTuple):
    """Compact 7-tuple occupancy row for request-local ``resource_days`` measurement without task dicts."""

    row_ref: str
    segment_index: Optional[int]
    operation_ref: str
    machine_ref: Optional[str]
    operator_ref: Optional[str]
    span: Tuple[int, int]
    actual: bool


#: One measured cell of a resource on an index: ``(low, high, whole)`` in microseconds.
CellKey = Tuple[int, int, bool]
#: A resource on an index: ``(kind, ref)``.
ResourceKey = Tuple[str, str]


class UnreadCalendar:
    """The calendar context of sources that were not read (over a read limit), and every resource's calendar in it:
    each natural day is unknown for ``issues`` and occupancy spans stay measured. The days are unknown alike, so a
    fold over a span reads its one cell and counts its days (``natural_day_count``) without listing them.

    ``machines`` / ``operators`` carry the static resource directory indexed by permanent ref so unread occupancy
    frames still evaluate operator capacity ``max_concurrent_machines`` accurately."""

    def __init__(
        self,
        issues: List[Dict[str, Any]],
        *,
        machines: Mapping[str, Mapping[str, Any]],
        operators: Mapping[str, Mapping[str, Any]],
    ):
        self.issues = issues
        self._machines = machines
        self._operators = operators

    def calendar_encoder(self):
        return unread_calendar_encoder(self._machines, self._operators)

    def frame_keys(self, resources) -> Tuple[List[str], List[str]]:
        return [], []


FrameCalendar = Union[ArchivedCalendar, UnreadCalendar]


def natural_day_count(low_us: int, high_us: int) -> int:
    """The natural days of ``[low_us, high_us]``; a point has its one day."""
    return max(high_us - 1, low_us) // DAY_US - low_us // DAY_US + 1


class Need(NamedTuple):
    """One measurement an index read needs for one resource: a cell over ``[low, high]`` (``details`` adds its rows
    and conflicts), every natural-day cell of the window (``days``), the window's shift bucket bounds (``shift``), or
    the concurrency segments (``segments``)."""

    kind: str
    low: int = 0
    high: int = 0
    whole: bool = False


class Details(NamedTuple):
    """A detail cell's rows (each the occupancy row it names, and whether it is actual) and conflict spans, with the
    operation and row refs their indexes name."""

    cell: OccupancyCell
    tasks: Tuple[Tuple[Dict[str, Any], bool], ...]
    operation_refs: Tuple[str, ...]
    row_refs: Tuple[str, ...]


@dataclasses.dataclass
class Measured:
    """One resource's measured cells on one index: each cell's measures by ``(low, high, whole)``, detail cells and
    shift buckets by ``(low, high)``, the concurrency segments, and whether every natural-day cell of the window is in
    ``cells``."""

    cells: Dict[CellKey, Any] = dataclasses.field(default_factory=dict)
    details: Dict[Tuple[int, int], Details] = dataclasses.field(default_factory=dict)
    shifts: Dict[Tuple[int, int], List[OccupancyBucket]] = dataclasses.field(default_factory=dict)
    segments: Optional[List[Dict[str, Any]]] = None
    days: bool = False

    @property
    def empty(self) -> bool:
        return not self.cells and not self.shifts and self.segments is None

    def retain(self, cells: AbstractSet[CellKey], days: bool) -> None:
        """Keep only ``cells`` of the measured cells (a detail cell with its rows), and that every natural-day cell is
        here only when ``days`` keeps them all; shift bucket bounds and segments are no cells and stay."""
        self.cells = {key: cell for key, cell in self.cells.items() if key in cells}
        self.details = {span: rows for span, rows in self.details.items() if (span[0], span[1], False) in self.cells}
        self.days = self.days and days

    def has(self, need: Need) -> bool:
        if need.kind == "days":
            return self.days
        if need.kind == "segments":
            return self.segments is not None
        if need.kind == "shift":
            return (need.low, need.high) in self.shifts
        if need.kind == "details":
            return (need.low, need.high) in self.details
        return (need.low, need.high, need.whole) in self.cells


def horizon_extension(bounds: Tuple[int, int], planned: Sequence[Tuple[int, int]]) -> Optional[Tuple[int, int]]:
    """The policy days a frame's calendar horizon must also hold for the planned reservations crossing the window
    ``bounds``: widened one side at a time while the whole horizon stays within the kernel's limit (a side left out is
    judged unknown); None when no reservation crosses."""
    low, high = bounds
    left = min((start for start, _end in planned if start < low), default=None)
    right = max((end for _start, end in planned if end > high), default=None)
    if left is None and right is None:
        return None
    first, last = low // DAY_US - 1, max(high - 1, low) // DAY_US
    if left is not None and last - (left // DAY_US - 1) < _HORIZON_DAYS:
        first = left // DAY_US - 1
    if right is not None and (right - 1) // DAY_US - first < _HORIZON_DAYS:
        last = (right - 1) // DAY_US
    return first, last


def frame_cost(bounds: Tuple[int, int], need: Need) -> int:
    """A need's share of the frame budget on an index over ``bounds``, the cells the kernel returns for it: the
    window's natural-day cells, or one window cell (with or without its details); shift bucket bounds and
    concurrency segments are no cells."""
    if need.kind == "days":
        return natural_day_count(*bounds)
    return 0 if need.kind in ("shift", "segments") else 1


def read_cells(bounds: Tuple[int, int], needs: Iterable[Need]) -> Tuple[Set[CellKey], bool]:
    """The measured cells ``needs`` read on an index over ``bounds`` (a details need reads its span's cell; shift bucket
    bounds and concurrency segments are no cells), and whether they read every natural-day cell (``days``)."""
    cells: Set[CellKey] = set()
    days = False
    for need in needs:
        if need.kind == "days":
            days = True
            cells.update((low, high, False) for _day, low, high in natural_day_bounds(*bounds))
        elif need.kind not in ("shift", "segments"):
            cells.add((need.low, need.high, need.whole))
    return cells, days


@dataclasses.dataclass
class _Read:
    index: ResourceTaskIndex
    cells: Set[CellKey]
    days: bool


class ReadCells:
    """The cells one batch of index reads reads (``read_cells``) by index and resource: ``size`` of them in all, the
    cells the batch keeps resident while it is measured and folded."""

    def __init__(self) -> None:
        self._reads: Dict[Tuple[int, ResourceKey], _Read] = {}
        self.size = 0

    def growth(self, index: ResourceTaskIndex, key: ResourceKey, cells: AbstractSet[CellKey]) -> int:
        """How many of ``cells`` of resource ``key`` on ``index`` the batch does not read yet."""
        read = self._reads.get((id(index), key))
        return len(cells) if read is None else len(cells - read.cells)

    def add(self, index: ResourceTaskIndex, key: ResourceKey, cells: AbstractSet[CellKey], days: bool) -> None:
        read = self._reads.setdefault((id(index), key), _Read(index, set(), False))
        self.size -= len(read.cells)
        read.cells.update(cells)
        self.size += len(read.cells)
        read.days = read.days or days

    def new_cells(self) -> int:
        """How many of the cells the batch reads are not measured on their index yet."""
        total = 0
        for (_id, key), read in self._reads.items():
            measured = read.index.measured.get(key)
            total += len(read.cells) if measured is None else len(read.cells - measured.cells.keys())
        return total

    def kept(self, index: ResourceTaskIndex, key: ResourceKey) -> Tuple[AbstractSet[CellKey], bool]:
        """The cells of resource ``key`` on ``index`` the batch reads, and whether they are all its natural days."""
        read = self._reads.get((id(index), key))
        return (frozenset(), False) if read is None else (read.cells, read.days)


def _frame_key(calendar: FrameCalendar, resource) -> str:
    """A resource's key in a frame directory: its archived entity key when the archive projects it, else its
    permanent ref, a key no calendar record holds (its days are unknown)."""
    machines, operators = calendar.frame_keys([resource])
    present = machines or operators
    return present[0] if present else resource["ref"]


def _register_compact_rows(
    frame: ProjectFrame,
    queries: OccupancyQueries,
    source: int,
    index: ResourceTaskIndex,
    resources: Mapping[Tuple[str, str], List[Need]],
    keys: Mapping[Tuple[str, str], str],
) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    entries: Dict[OccupancyKey, CompactOccupancyRow] = {}
    for resource_key in resources:
        for row in index.rows[resource_key]:
            entries.setdefault((row.row_ref, row.segment_index), row)
    operation_refs = tuple(sorted({row.operation_ref for row in entries.values()}))
    row_refs = tuple(sorted({row.row_ref for row in entries.values()}))
    op_rank = {ref: rank for rank, ref in enumerate(operation_refs)}
    row_rank = {ref: rank for rank, ref in enumerate(row_refs)}
    for row in entries.values():
        start, end = row.span
        m_key = keys.get(("machine", row.machine_ref)) if row.machine_ref is not None else None
        o_key = keys.get(("operator", row.operator_ref)) if row.operator_ref is not None else None
        arrangement = frame.arrangement(start, end, op_rank[row.operation_ref], m_key, o_key)
        queries.row(
            source,
            arrangement,
            actual=row.actual,
            rank=row_rank[row.row_ref],
            segment=0 if row.segment_index is None else row.segment_index + 1,
        )
    return operation_refs, row_refs


def _register_dict_rows(
    frame: ProjectFrame,
    queries: OccupancyQueries,
    source: int,
    index: ResourceTaskIndex,
    resources: Mapping[Tuple[str, str], List[Need]],
    keys: Mapping[Tuple[str, str], str],
    row_tasks: List[Tuple[Dict[str, Any], bool]],
) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    entries: Dict[OccupancyKey, IndexRow] = {}
    for resource_key in resources:
        for entry in index.rows[resource_key]:
            entries.setdefault(occupancy_key(entry[0]), entry)
    operation_refs = tuple(sorted({task["operation_ref"] for task, _span, _actual in entries.values()}))
    row_refs = tuple(sorted({task["row_ref"] for task, _span, _actual in entries.values()}))
    op_rank = {ref: rank for rank, ref in enumerate(operation_refs)}
    row_rank = {ref: rank for rank, ref in enumerate(row_refs)}
    for task, (start, end), actual in entries.values():
        # 行的另一类资源不在本帧目录里时，这条安排只记它在本帧目录里的那一类资源。
        resource_keys = [keys.get((kind, task[kind]["ref"])) if task[kind] is not None else None for kind in KINDS]
        arrangement = frame.arrangement(start, end, op_rank[task["operation_ref"]], *resource_keys)
        queries.row(source, arrangement, actual=actual, rank=row_rank[task["row_ref"]],
                    segment=0 if task["segment_index"] is None else task["segment_index"] + 1)
        row_tasks.append((task, actual))
    return operation_refs, row_refs


def measure_frame(calendar: FrameCalendar, items: Sequence[Tuple[ResourceTaskIndex, Mapping[str, Any], Need]]) -> None:
    """One kernel call for ``items``: each resource of each index named once, its frame key found once and its rows
    read once, with its needs registered against them."""
    wanted: Dict[int, Tuple[ResourceTaskIndex, Dict[Tuple[str, str], List[Need]]]] = {}
    keys: Dict[Tuple[str, str], str] = {}
    for index, resource, need in items:
        resource_key = resource["kind"], resource["ref"]
        wanted.setdefault(id(index), (index, {}))[1].setdefault(resource_key, []).append(need)
        if resource_key not in keys:
            keys[resource_key] = _frame_key(calendar, resource)
    frame = ProjectFrame([key for (kind, _ref), key in keys.items() if kind == "machine"],
                         [key for (kind, _ref), key in keys.items() if kind == "operator"])
    frame.calendar(calendar.calendar_encoder())
    queries = OccupancyQueries(frame)
    registered = []
    row_tasks: List[Tuple[Dict[str, Any], bool]] = []
    for index, resources in wanted.values():
        source = queries.source(*index.bounds, cross_window=index.cross_window)
        if index.compact:
            operation_refs, row_refs = _register_compact_rows(frame, queries, source, index, resources, keys)
        else:
            operation_refs, row_refs = _register_dict_rows(frame, queries, source, index, resources, keys, row_tasks)
        if index.extension is not None:
            frame.policy_days(*index.extension)
        for resource_key, needs in resources.items():
            kind, key = resource_key[0], keys[resource_key]
            for need in needs:
                if need.kind in ("days", "segments"):
                    handle = queries.subject(source, kind, key, segments=need.kind == "segments",
                                             day_cells=need.kind == "days")
                elif need.kind == "shift":
                    handle = queries.shift(queries.subject(source, kind, key), need.low, need.high)
                else:
                    handle = queries.window(queries.subject(source, kind, key), need.low, need.high,
                                            whole=need.whole, details=need.kind == "details")
                registered.append((index, resource_key, need, handle, operation_refs, row_refs))
    queries.submit()
    result = queries.decode(frame.run())
    for index, resource_key, need, handle, operation_refs, row_refs in registered:
        measured = index.measured[resource_key]
        if need.kind == "days":
            for (_day, low, high), cell in zip(natural_day_bounds(*index.bounds), result.subject(handle).day_cells):
                measured.cells[low, high, False] = cell
            measured.days = True
        elif need.kind == "segments":
            measured.segments = [{"start": us_to_datetime(seg.start_us).isoformat(),
                                  "end": us_to_datetime(seg.end_us).isoformat(),
                                  "concurrent_operations": seg.layers} for seg in result.subject(handle).segments]
        elif need.kind == "shift":
            measured.shifts[need.low, need.high] = list(result.buckets(handle))
        elif need.kind == "details":
            cell = result.cell(handle)
            measured.cells[need.low, need.high, False] = cell.measures
            measured.details[need.low, need.high] = Details(
                cell, tuple(row_tasks[row.row] for row in cell.details), operation_refs, row_refs)
        else:
            measured.cells[need.low, need.high, need.whole] = result.cell(handle).measures
