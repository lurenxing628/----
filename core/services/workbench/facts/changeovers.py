"""Saved workbench tasks adapt to the same actual-type sequence as evaluation.

A decision side keeps its occupancy compact (``encode_side_occupancy``): its resource occupancy segments in
microseconds with each occupied row's labels, and its window-independent changeover sequences
(``ChangeoverSequence.structure``) over those segments and the run's valid historical work no row of it holds
(``encode_actual_background``). A resource window and a changeover window both slice it (``SideOccupancy``) without
decoding the side's arrangements or loading its run archive.
"""

from datetime import datetime
from functools import cached_property
from typing import AbstractSet, Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from core.algorithm_contracts.changeover_events import (
    ChangeoverArrangement,
    ChangeoverSequence,
    changeover_sequence,
)
from core.algorithm_contracts.value_domains import INTERNAL
from core.shared.local_datetime import datetime_to_us, us_to_datetime

from .candidate_facts import OccupiedSegmentTuple
from .candidate_tasks import operation_labels
from .decision_read_models import span_bounds
from .resource_intervals import OccupancyKey, occupancy_key

#: An occupied row's labels a resource detail and a changeover event show.
_ROW_LABELS = ("row_ref", "operation_ref", "batch_ref", "batch_label", "process_label", "process_type_ref",
               "process_type_label", "retention_reason")
#: An archived operation's labels a changeover predecessor no row holds shows.
_OPERATION_LABELS = ("operation_ref", "batch_ref", "batch_label", "process_label", "process_type_ref",
                     "process_type_label")


def has_valid_execution_reports(record: Mapping[str, Any]) -> bool:
    """Whether an execution snapshot carries valid (non-invalid) reports."""
    return bool(record["reports"]) and record["data_quality"] != "invalid"


def valid_reported_operation_refs(facts) -> FrozenSet[str]:
    """Archived operations carrying valid execution reports (completed, WIP, or paused)."""
    return frozenset(ref for ref, record in facts.execution.items() if has_valid_execution_reports(record))


def internal_actual_occupancies(facts, actual_refs) -> Dict[str, Tuple[OccupiedSegmentTuple, ...]]:
    """The historical occupied segments (``GenerationFacts.execution_occupied_tuples``) of each internal operation
    among ``actual_refs``, by permanent ref: completed seeds (including empty tuple for point seeds) as well as WIP
    continuation and paused operations that carry positive historical segments."""
    result: Dict[str, Tuple[OccupiedSegmentTuple, ...]] = {}
    for ref in actual_refs:
        if facts.operation(ref)["source"] != INTERNAL:
            continue
        segs = facts.execution_occupied_tuples(ref)
        if segs is not None:
            result[ref] = segs
    return result


def unarranged_actual_arrangements(facts, occupied_by_op) -> List[ChangeoverArrangement]:
    """A side's arrangements of valid historical internal work no row of it holds: each positive occupied segment of
    an operation of ``occupied_by_op`` (``internal_actual_occupancies`` of valid reported executions outside the side's
    arranged operations, including closed-out ops and unscheduled paused/WIP history) on its own machine. No saved row
    holds them, so each names none (``row_ref`` None, ``display_segment_index`` None) and sorts by its operation and
    segment; each is typed as the archive holds its operation (``GenerationFacts.operation_type_labels``). They only
    precede: a window's members are operations the side arranges."""
    arrangements = []
    for ref in sorted(occupied_by_op):
        segments = occupied_by_op[ref]
        if not segments:
            continue
        kind = facts.operation_type_labels(facts.operation(ref)["op_type_id"])
        for idx, (seg_start, seg_end, machine, _operator) in enumerate(segments):
            arrangements.append(ChangeoverArrangement(
                machine_ref=machine["ref"], machine_label=machine["label"], operation_ref=ref, row_ref=None,
                segment_index=idx, type_ref=kind["process_type_ref"], type_label=kind["process_type_label"],
                start=seg_start, end=seg_end, source=INTERNAL, sort_key=(ref, "", idx)))
    return arrangements


def side_changeover_arrangements(occupancy, task_intervals) -> List[ChangeoverArrangement]:
    """One side's resource occupancy rows (``expand_resource_tasks``, ``task_intervals`` keyed by ``occupancy_key``)
    as arrangements: each occupied segment on its own machine, typed by its row's actual type."""
    arrangements = []
    for task in occupancy:
        start, end = task_intervals[occupancy_key(task)]
        machine, segment_index = task["machine"], task["segment_index"]
        arrangements.append(ChangeoverArrangement(
            machine_ref=machine["ref"] if machine is not None else None,
            machine_label=machine["label"] if machine is not None else None,
            operation_ref=task["operation_ref"], row_ref=task["row_ref"], segment_index=segment_index,
            type_ref=task["process_type_ref"], type_label=task["process_type_label"], start=start, end=end,
            source=task["source"],
            sort_key=(task["operation_ref"], task["row_ref"], -1 if segment_index is None else segment_index),
            display_segment_index=task["display_segment_index"]))
    return arrangements


def encode_actual_background(facts, arrangements: Sequence[ChangeoverArrangement]) -> Dict[str, Any]:
    """The run's valid historical internal work in JSON form (``ActualBackground``): ``arrangements`` are
    ``unarranged_actual_arrangements`` of every valid reported internal operation, in that order, each operation kept
    once with its archived labels (``operation_labels``) and each segment with its machine."""
    machines: List[List[Optional[str]]] = []
    machine_positions: Dict[Tuple[Optional[str], Optional[str]], int] = {}
    operations: Dict[str, List[Any]] = {column: [] for column in _OPERATION_LABELS}
    positions: Dict[str, int] = {}
    segments: Dict[str, List[Any]] = {"operation": [], "segment_index": [], "start_us": [], "end_us": [], "machine": []}
    for item in arrangements:
        ref = item.operation_ref
        if ref not in positions:
            positions[ref] = len(positions)
            labels = operation_labels(facts, ref)[0]
            for column in _OPERATION_LABELS:
                operations[column].append(labels[column])
        machine = item.machine_ref, item.machine_label
        if machine not in machine_positions:
            machine_positions[machine] = len(machines)
            machines.append(list(machine))
        for column, value in (("operation", positions[ref]), ("segment_index", item.segment_index),
                              ("start_us", datetime_to_us(item.start)), ("end_us", datetime_to_us(item.end)),
                              ("machine", machine_positions[machine])):
            segments[column].append(value)
    return {"machines": machines, "operations": operations, "segments": segments}


class ActualBackground:
    """The run's saved valid historical internal work (``encode_actual_background``), by entry: what a candidate
    side's changeover sequences read for the entries it holds no row of."""

    def __init__(self, value: Mapping[str, Any]):
        self._machines, self._operations, self._segments = value["machines"], value["operations"], value["segments"]

    def operation_ref(self, entry: int) -> str:
        return self._operations["operation_ref"][self._segments["operation"][entry]]

    def start_us(self, entry: int) -> int:
        return self._segments["start_us"][entry]

    def arrangement(self, entry: int) -> ChangeoverArrangement:
        segments, operations = self._segments, self._operations
        operation = segments["operation"][entry]
        ref, index = operations["operation_ref"][operation], segments["segment_index"][entry]
        machine_ref, machine_label = self._machines[segments["machine"][entry]]
        return ChangeoverArrangement(
            machine_ref=machine_ref, machine_label=machine_label, operation_ref=ref, row_ref=None, segment_index=index,
            type_ref=operations["process_type_ref"][operation], type_label=operations["process_type_label"][operation],
            start=us_to_datetime(segments["start_us"][entry]), end=us_to_datetime(segments["end_us"][entry]),
            source=INTERNAL, sort_key=(ref, "", index))

    @cached_property
    def _positions(self) -> Dict[str, int]:
        return {ref: index for index, ref in enumerate(self._operations["operation_ref"])}

    def labels(self, operation_ref: str) -> Dict[str, Any]:
        """The archived labels of an operation the background holds (``_OPERATION_LABELS``)."""
        index = self._positions[operation_ref]
        return {column: self._operations[column][index] for column in _OPERATION_LABELS}


def _intern(kind, resource, resources, positions):
    if resource is None:
        return None
    key = kind, resource["ref"], resource["label"]
    if key not in positions:
        positions[key] = len(resources)
        resources.append(list(key))
    return positions[key]


def encode_side_occupancy(occupancy, intervals, task_intervals, background: Sequence[ChangeoverArrangement],
                          background_entries: Sequence[int]) -> Dict[str, Any]:
    """One side's compact occupancy in JSON form (``SideOccupancy``). ``occupancy`` are its resource occupancy rows
    (``expand_resource_tasks``) with ``intervals`` by ``occupancy_key``; ``task_intervals`` are its rows' own intervals
    by row, which bound each row's drill (``task_bounds``); ``background_entries`` are the entries of the run's
    ``background`` (``encode_actual_background``) of operations this side holds no row of. Every occupancy row is
    internal machine time (``arrangement_segments``), so each segment and then each background entry is one ordinal
    of the side's changeover sequences. A row's drill spans its own interval and its every occupied segment, as
    ``task_bounds`` spans an arranged row's."""
    resources: List[List[Any]] = []
    resource_positions: Dict[Tuple[str, str, str], int] = {}
    rows: Dict[str, List[Any]] = {column: [] for column in _ROW_LABELS}
    row_positions: Dict[str, int] = {}
    row_spans: List[List[Tuple[datetime, datetime]]] = []
    segments: Dict[str, List[Any]] = {column: [] for column in (
        "row", "start_us", "end_us", "machine", "operator", "segment_index", "display_segment_index")}
    for task in occupancy:
        row_ref = task["row_ref"]
        if row_ref not in row_positions:
            row_positions[row_ref] = len(row_positions)
            for column in _ROW_LABELS:
                rows[column].append(task[column])
            row_spans.append([task_intervals[row_ref]])
        start, end = intervals[occupancy_key(task)]
        row_spans[row_positions[row_ref]].append((start, end))
        for column, value in (
                ("row", row_positions[row_ref]), ("start_us", datetime_to_us(start)), ("end_us", datetime_to_us(end)),
                ("machine", _intern("machine", task["machine"], resources, resource_positions)),
                ("operator", _intern("operator", task["operator"], resources, resource_positions)),
                ("segment_index", task["segment_index"]), ("display_segment_index", task["display_segment_index"])):
            segments[column].append(value)
    rows["bounds_us"] = [[datetime_to_us(value) for value in span_bounds(spans)] for spans in row_spans]
    sequence = changeover_sequence(
        side_changeover_arrangements(occupancy, intervals) + [background[entry] for entry in background_entries])
    return {"resources": resources, "rows": rows, "segments": segments, "background": list(background_entries),
            "changeovers": sequence.structure()}


class SideOccupancy:
    """One side's saved compact occupancy (``encode_side_occupancy``), decoded once per request: the rows a resource
    window reads, the side's changeover sequences and the labels its changeover events show."""

    def __init__(self, value: Mapping[str, Any]):
        self._resources = [{"ref": ref, "label": label} for _kind, ref, label in value["resources"]]
        self._rows, self._segments = value["rows"], value["segments"]
        self._background, self._changeovers = value["background"], value["changeovers"]
        #: The operations this side occupies machine or operator time for: its changeover members' candidates.
        self.operation_refs: FrozenSet[str] = frozenset(self._rows["operation_ref"])
        #: Whether its changeover sequences read entries of the run's background (``changeover_sequence``): without
        #: any, the background's content never reaches them.
        self.has_background: bool = bool(self._background)

    def occupancy(self, low: datetime, high: datetime) -> Tuple[
            List[Dict[str, Any]], Dict[OccupancyKey, Tuple[datetime, datetime]], FrozenSet[OccupancyKey]]:
        """The occupancy rows overlapping ``[low, high)`` in the shape ``expand_resource_tasks`` gives what a resource
        index reads, their intervals by ``occupancy_key`` and the keys of those that are actual report segments."""
        low_us, high_us = datetime_to_us(low), datetime_to_us(high)
        rows, segments, resources = self._rows, self._segments, self._resources
        result: List[Dict[str, Any]] = []
        intervals: Dict[OccupancyKey, Tuple[datetime, datetime]] = {}
        actual = set()
        for index, (start_us, end_us) in enumerate(zip(segments["start_us"], segments["end_us"])):
            if start_us >= high_us or end_us <= low_us:
                continue
            row, segment_index = segments["row"][index], segments["segment_index"][index]
            machine, operator = segments["machine"][index], segments["operator"][index]
            start, end = us_to_datetime(start_us), us_to_datetime(end_us)
            row_ref = rows["row_ref"][row]
            result.append({
                "row_ref": row_ref, "operation_ref": rows["operation_ref"][row], "batch_ref": rows["batch_ref"][row],
                "batch_label": rows["batch_label"][row], "process_label": rows["process_label"][row],
                "retention_reason": rows["retention_reason"][row], "source": INTERNAL,
                "segment_index": segment_index, "display_segment_index": segments["display_segment_index"][index],
                "start": start.isoformat(), "end": end.isoformat(),
                "machine": None if machine is None else resources[machine],
                "operator": None if operator is None else resources[operator]})
            intervals[row_ref, segment_index] = (start, end)
            if segment_index is not None:
                actual.add((row_ref, segment_index))
        return result, intervals, frozenset(actual)

    def unplaced_count(self, operation_refs: Optional[AbstractSet[str]], batch_refs: AbstractSet[str]) -> int:
        """The side's occupancy rows of ``batch_refs`` (and of ``operation_refs`` unless None) holding no machine."""
        rows = self._rows
        return sum(
            1 for row, machine in zip(self._segments["row"], self._segments["machine"])
            if machine is None and rows["batch_ref"][row] in batch_refs
            and (operation_refs is None or rows["operation_ref"][row] in operation_refs))

    def batch_operation_refs(self, batch_refs: AbstractSet[str]) -> FrozenSet[str]:
        """The operations of ``batch_refs`` this side occupies time for."""
        rows = self._rows
        return frozenset(ref for ref, batch_ref in zip(rows["operation_ref"], rows["batch_ref"]) if batch_ref in batch_refs)

    @cached_property
    def _row_positions(self) -> Dict[str, int]:
        # One arranged row per operation and side (``by_operation``).
        return {ref: index for index, ref in enumerate(self._rows["operation_ref"])}

    def row(self, operation_ref: str) -> Dict[str, Any]:
        """The labels of ``operation_ref``'s occupied row on this side (``_ROW_LABELS``) and its drill bounds."""
        index = self._row_positions[operation_ref]
        labels = {column: self._rows[column][index] for column in _ROW_LABELS}
        low, high = self._rows["bounds_us"][index]
        labels["bounds"] = us_to_datetime(low), us_to_datetime(high)
        return labels

    def _arrangement(self, ordinal: int) -> ChangeoverArrangement:
        rows, segments = self._rows, self._segments
        row, machine_index = segments["row"][ordinal], segments["machine"][ordinal]
        machine = None if machine_index is None else self._resources[machine_index]
        row_ref, operation_ref = rows["row_ref"][row], rows["operation_ref"][row]
        segment_index = segments["segment_index"][ordinal]
        return ChangeoverArrangement(
            machine_ref=None if machine is None else machine["ref"],
            machine_label=None if machine is None else machine["label"], operation_ref=operation_ref,
            row_ref=row_ref, segment_index=segment_index, type_ref=rows["process_type_ref"][row],
            type_label=rows["process_type_label"][row], start=us_to_datetime(segments["start_us"][ordinal]),
            end=us_to_datetime(segments["end_us"][ordinal]), source=INTERNAL,
            sort_key=(operation_ref, row_ref, -1 if segment_index is None else segment_index),
            display_segment_index=segments["display_segment_index"][ordinal])

    def changeover_sequence(self, background: ActualBackground) -> ChangeoverSequence:
        """This side's saved changeover sequences over its segments and the entries of the run's ``background`` it
        saved; each arrangement materializes only when a scan reads it."""
        segments, rows, entries = self._segments, self._rows, self._background
        count = len(segments["start_us"])

        def arrangement(ordinal: int) -> ChangeoverArrangement:
            return self._arrangement(ordinal) if ordinal < count else background.arrangement(entries[ordinal - count])

        return ChangeoverSequence.restore(
            self._changeovers, arrangement=arrangement,
            starts=segments["start_us"] + [background.start_us(entry) for entry in entries],
            operations=[rows["operation_ref"][row] for row in segments["row"]]
            + [background.operation_ref(entry) for entry in entries])


#: A run without valid historical work, and what the official side reads: it saves no background entry.
EMPTY_ACTUAL_BACKGROUND = ActualBackground({"machines": [], "operations": {}, "segments": {}})
#: A side without saved arrangements: a candidate comparison choosing no reference arranges nothing.
EMPTY_SIDE_OCCUPANCY = SideOccupancy(encode_side_occupancy((), {}, {}, (), ()))
