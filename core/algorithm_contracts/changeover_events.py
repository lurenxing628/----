"""One actual-type changeover rule for numeric evaluation and saved events.

Adapters supply actual type identities and times. Labels never identify a type.
Each device's complete nonzero internal sequence establishes predecessors before
the next arrangement's start is selected into a half-open window: ``changeover_sequence``
settles the window-independent sequences once and ``ChangeoverSequence.scan`` reads one window.
"""

from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from types import MappingProxyType
from typing import (
    AbstractSet,
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from core.shared.local_datetime import datetime_to_us

from .value_domains import EXTERNAL, INTERNAL

#: Saved changeover events count each occupied segment on its own machine (``ChangeoverArrangement.segment_index``);
#: the covered and the unknown work count the permanent operations in scope (``ChangeoverSequence.scan``).
CHANGEOVER_METRIC_VERSION = "type_changeover_v2"


class ChangeoverSegment(NamedTuple):
    """One positive-duration actual occupancy segment on a machine, used as changeover background."""

    start_time: datetime
    end_time: datetime
    op_id: int
    op_type_id: Optional[str]


MachineChangeoverBackground = Mapping[str, Tuple[ChangeoverSegment, ...]]
EMPTY_CHANGEOVER_BACKGROUND: MachineChangeoverBackground = MappingProxyType({})


@dataclass(frozen=True)
class ChangeoverArrangement:
    """One arranged occupancy on one machine: a whole arranged row (``segment_index`` None) or one 0-based report
    segment of a row whose occupancy is its actual report segments. A historical segment no saved row holds (closed-out
    or unscheduled paused/WIP work a trial or candidate does not arrange) names no row (``row_ref`` None).
    ``display_segment_index`` carries a candidate row's 0-based ``occupied_segments`` navigation index, which decision
    drill-downs select (None for a single ordinary planned row, an unarranged historical predecessor and a trial's
    arrangements)."""

    machine_ref: Optional[str]
    machine_label: Optional[str]
    operation_ref: str
    row_ref: Optional[str]
    segment_index: Optional[int]
    type_ref: Optional[str]
    type_label: Optional[str]
    start: datetime
    end: datetime
    source: Optional[str]
    sort_key: Tuple[Any, ...]
    display_segment_index: Optional[int] = None


#: One physical occupancy: its machine, operation and actual times. Arrangements sharing it (a trial reservation and
#: the report later recorded over it) are one physical witness.
ChangeoverPhysicalKey = Tuple[Optional[str], str, datetime, datetime]


def segment_key(machine_ref: Optional[str], operation_ref: str, start: datetime, end: datetime) -> ChangeoverPhysicalKey:
    """The one shape of a physical key, for an arrangement (``physical_key``) and for an actual segment read where it
    is saved (a report's occupied segment, a historical segment no row holds)."""
    return machine_ref, operation_ref, start, end


def physical_key(arrangement: ChangeoverArrangement) -> ChangeoverPhysicalKey:
    return segment_key(arrangement.machine_ref, arrangement.operation_ref, arrangement.start, arrangement.end)


def type_transition(previous_type_ref, next_type_ref, previous_operation_ref, next_operation_ref):
    """Known adjacent identity change; a missing actual identity stays unknown."""
    if not previous_type_ref or not next_type_ref:
        return None
    if previous_operation_ref == next_operation_ref:
        return 0
    return int(previous_type_ref != next_type_ref)




#: Each arrangement fact a known sequence needs, as ``(field, code, message)`` of the issue its absence raises.
_GAP_RULES = (
    ("source", "arrangement_source_unknown", "保存安排的内制来源缺项，切换顺序未知。"),
    ("machine_ref", "resource_identity_unknown", "保存安排缺少永久设备身份，切换顺序未知。"),
    ("type_ref", "process_type_unknown", "保存安排缺少实际工种身份，切换次数保留已知小计。"),
)
_GapRule = Tuple[str, str, str]
_GAP_RULE_BY_FIELD = {rule[0]: rule for rule in _GAP_RULES}
_CONFLICT_MESSAGE = "设备上的不同工序安排重叠，工种切换统计附冲突状态。"
#: What a side without saved arrangements says: its scan's issue and reason, and its count metrics' reason
#: (``build_changeover_metrics``).
ARRANGEMENTS_UNAVAILABLE_MESSAGE = "比较对象缺少保存安排，工种切换次数未知。"
#: The kinds of actual work one physical occupancy holds (``ChangeoverSequence.actual_kinds``): a report segment a
#: saved row holds, and one no saved row holds.
_ROW_ACTUAL, _BACKGROUND = 1, 2
#: One machine's conflict between two physical witnesses: their ordinals and every ordinal sharing either.
_MachineConflict = Tuple[int, int, Tuple[int, ...]]
#: One counted conflict: its machine and both witnesses' ordinals.
_Conflict = Tuple[str, int, int]


class _Event(NamedTuple):
    machine_ref: str
    previous: int
    current: int
    sequence: int
    conflict: bool


def _gaps(row) -> Tuple[_GapRule, ...]:
    present = (row.source == INTERNAL, row.machine_ref, row.type_ref)
    return tuple(rule for rule, value in zip(_GAP_RULES, present) if not value)


def _ends(machine_ref, previous, current):
    """The machine and both arrangements a changeover event or an overlap names: each end's operation, row, report
    segment, navigation segment and actual start and end."""
    return {"machine_ref": machine_ref, "machine_label": current.machine_label,
            "previous_operation_ref": previous.operation_ref, "next_operation_ref": current.operation_ref,
            "previous_row_ref": previous.row_ref, "next_row_ref": current.row_ref,
            "previous_segment_index": previous.segment_index, "next_segment_index": current.segment_index,
            "previous_display_segment_index": previous.display_segment_index,
            "next_display_segment_index": current.display_segment_index,
            "previous_start": previous.start.isoformat(), "previous_end": previous.end.isoformat(),
            "next_start": current.start.isoformat(), "next_end": current.end.isoformat()}


def _event(event: _Event, arrangement):
    previous, current = arrangement(event.previous), arrangement(event.current)
    return {**_ends(event.machine_ref, previous, current),
            "previous_type_ref": previous.type_ref, "next_type_ref": current.type_ref,
            "previous_type": previous.type_label, "next_type": current.type_label,
            "sequence": event.sequence, "overlap": previous.end > current.start, "conflict": event.conflict,
            "state": "partial" if event.conflict else "complete"}


def _issue_facts(gap_rows, scoped):
    """Why the count is unknown, each kind of issue once (None while known), and whether a conflict is confirmed,
    excluded or left unknown by a missing source or machine."""
    messages = [message for _, rules in gap_rows for _, _, message in rules]
    if scoped:
        return "；".join(dict.fromkeys(messages + [_CONFLICT_MESSAGE])), True
    unknown_geometry = any(field in ("source", "machine_ref") for _, rules in gap_rows for field, _, _ in rules)
    return "；".join(dict.fromkeys(messages)) or None, None if unknown_geometry else False


class ChangeoverSequence:
    """One side's window-independent actual sequences (``changeover_sequence``), which any window reads (``scan``).

    Every arrangement holding machine time has an ordinal: ``arrangement`` gives each (a saved side materializes it
    on demand), ``starts`` their starts in microseconds and ``operations`` their permanent operations.
    ``machines`` orders each machine's ordinals by sequence, the machines in the order they first appear; ``unplaced``
    are the ordinals without a machine, which block every sequence. ``gaps`` names each ordinal's missing facts,
    ``changed`` the ordinals whose direct predecessor on their machine is a known type change, and ``conflicts`` each
    machine's conflicts between physical witnesses (``physical_key``) in the order its sequence finds them.
    ``groups`` maps an ordinal sharing a physical occupancy with an earlier one to the first, and ``actual_kinds``
    says which kinds of actual work each shared occupancy holds (``_ROW_ACTUAL``, ``_BACKGROUND``)."""

    def __init__(self, arrangement: Callable[[int], ChangeoverArrangement], *, starts: Sequence[int],
                 operations: Sequence[str], machines: Mapping[str, Sequence[int]], unplaced: Sequence[int],
                 gaps: Mapping[int, Tuple[_GapRule, ...]], changed: AbstractSet[int],
                 conflicts: Mapping[str, Sequence[_MachineConflict]], groups: Mapping[int, int],
                 actual_kinds: Mapping[int, int]):
        self.arrangement, self.starts, self.operations = arrangement, starts, operations
        self.machines, self.unplaced, self.gaps, self.changed = machines, unplaced, gaps, changed
        self.conflicts, self.groups, self.actual_kinds = conflicts, groups, actual_kinds
        self._machine_starts = {ref: [starts[ordinal] for ordinal in ordered] for ref, ordered in machines.items()}
        self._conflicted = frozenset(ordinal for found in conflicts.values() for *_, ends in found for ordinal in ends)

    def structure(self) -> Dict[str, Any]:
        """The sequences in JSON form; ``restore`` rebuilds them over the same ordinals."""
        return {"machines": [[ref, list(ordered)] for ref, ordered in self.machines.items()],
                "unplaced": list(self.unplaced),
                "gaps": [[ordinal, [field for field, _, _ in rules]] for ordinal, rules in sorted(self.gaps.items())],
                "changed": sorted(self.changed),
                "conflicts": [[ref, previous, current, list(ends)]
                              for ref, found in self.conflicts.items() for previous, current, ends in found],
                "groups": sorted([ordinal, group] for ordinal, group in self.groups.items()),
                "actual_kinds": sorted([group, kinds] for group, kinds in self.actual_kinds.items())}

    @classmethod
    def restore(cls, structure: Mapping[str, Any], *, arrangement: Callable[[int], ChangeoverArrangement],
                starts: Sequence[int], operations: Sequence[str]) -> "ChangeoverSequence":
        """The sequences ``structure`` saved, over the arrangements ``arrangement`` gives by the same ordinals."""
        conflicts: Dict[str, List[_MachineConflict]] = {}
        for ref, previous, current, ends in structure["conflicts"]:
            conflicts.setdefault(ref, []).append((previous, current, tuple(ends)))
        return cls(arrangement, starts=starts, operations=operations,
                   machines={ref: ordered for ref, ordered in structure["machines"]}, unplaced=structure["unplaced"],
                   gaps={ordinal: tuple(_GAP_RULE_BY_FIELD[field] for field in fields)
                         for ordinal, fields in structure["gaps"]},
                   changed=frozenset(structure["changed"]), conflicts=conflicts,
                   groups={ordinal: group for ordinal, group in structure["groups"]},
                   actual_kinds={group: kinds for group, kinds in structure["actual_kinds"]})

    def scan(self, *, next_operation_refs: AbstractSet[str], start: Optional[datetime] = None,
             end: Optional[datetime] = None) -> "ChangeoverScan":
        """Confirmed events plus completeness of the half-open window ``[start, end)`` (an end left None is open).

        ``next_operation_refs`` are the operations in scope: only an arrangement of one is a window member, so a switch
        into an arrangement outside it (completed work no saved row holds) never counts. ``covered_operation_refs`` are
        the window's members: the operations in scope with machine time starting inside it; a predecessor outside it
        only gives its sequence evidence, and its being affected leaves the member unknown. ``unknown_count`` counts the
        operations whose changeover stays unknown, at least one while the count does. A conflict is counted between
        physical witnesses, so the arrangements sharing one occupancy clash once; adjacency, membership, event
        positions and ends still read each arrangement. ``consulted_keys`` are every member, its direct predecessor,
        each blocking unplaced row and both ends of every conflict counted; the arrangements on them that are report
        segments say whether a row's actual or historical work no row holds was read."""
        low = None if start is None else datetime_to_us(start)
        high = None if end is None else datetime_to_us(end)
        operations, starts = self.operations, self.starts
        selected: Set[int] = set()
        relevant: Set[int] = set()
        positions: Dict[str, List[int]] = {}
        scoped: List[_Conflict] = []
        for ref, ordered in self.machines.items():
            # Each machine's sequence is ordered by start: the window's starts are one stretch of it.
            machine_starts = self._machine_starts[ref]
            first = 0 if low is None else bisect_left(machine_starts, low)
            last = len(ordered) if high is None else bisect_left(machine_starts, high)
            found = [index for index in range(first, last) if operations[ordered[index]] in next_operation_refs]
            positions[ref] = found
            selected.update(ordered[index] for index in found)
            relevant.update(ordered[index] for index in found)
            relevant.update(ordered[index - 1] for index in found if index)
            scoped.extend((ref, previous, current) for previous, current, ends in self.conflicts.get(ref, ())
                          if not relevant.isdisjoint(ends))
        # A row without a machine may sit on any machine: a timed future row cannot precede a next start inside.
        blocking = [ordinal for ordinal in self.unplaced if high is None or starts[ordinal] < high]
        covered = {operations[ordinal] for ordinal in selected}
        covered.update(operations[ordinal] for ordinal in blocking
                       if operations[ordinal] in next_operation_refs and (low is None or starts[ordinal] >= low))
        relevant.update(blocking)
        unknown = relevant & self.gaps.keys()
        affected = unknown | (self._conflicted & relevant)
        if blocking:
            events: List[_Event] = []
            following = {operations[ordinal] for ordinal in selected}
        else:
            events, following = self._transitions(positions, affected)
        consulted = {self.groups.get(ordinal, ordinal) for ordinal in relevant}
        consulted.update(self.groups.get(ordinal, ordinal) for _, previous, current in scoped
                         for ordinal in (previous, current))
        kinds = 0
        for group in consulted:
            kinds |= self.actual_kinds.get(group, 0)
        gap_rows = self._gap_rows(unknown)
        reason, conflict = _issue_facts(gap_rows, scoped)
        complete = not affected
        changed = len({event.machine_ref for event in events})
        return ChangeoverScan(
            count=len(events) if complete else None, known_count=len(events),
            changed_machine_count=changed if complete else None, known_changed_machine_count=changed,
            state="complete" if complete else "partial" if self.machines else "unavailable",
            unknown_count=len(self._unknown_work(affected, covered, following)),
            covered_operation_refs=tuple(sorted(covered)), conflict=conflict, conflict_count=len(scoped), reason=reason,
            consulted_row_actuals=bool(kinds & _ROW_ACTUAL), consulted_background=bool(kinds & _BACKGROUND),
            metric_version=CHANGEOVER_METRIC_VERSION, _sequence=self, _consulted=frozenset(consulted),
            _events=tuple(events), _gaps=gap_rows, _conflicts=tuple(scoped))

    def _transitions(self, positions: Mapping[str, Sequence[int]], affected: AbstractSet[int]):
        """Each member's confirmed type change from its direct predecessor on its machine, and the members an affected
        predecessor leaves unknown, even one outside the window or scope."""
        events: List[_Event] = []
        following: Set[str] = set()
        for ref, found in positions.items():
            ordered = self.machines[ref]
            for index in found:
                if not index:
                    continue
                previous, current = ordered[index - 1], ordered[index]
                if previous in affected:
                    following.add(self.operations[current])
                if previous in self.gaps or current in self.gaps:
                    continue
                if current in self.changed:
                    conflict = previous in self._conflicted or current in self._conflicted
                    events.append(_Event(ref, previous, current, index, conflict))
        return events, following

    def _gap_rows(self, unknown):
        """Each consulted arrangement's gaps once per business identity: a row's gaps read once on each machine it
        occupies."""
        result: Dict[Tuple[str, Optional[str], Optional[str]], Tuple[ChangeoverArrangement, Tuple[_GapRule, ...]]] = {}
        for ordinal in sorted(unknown):
            row = self.arrangement(ordinal)
            result.setdefault((row.operation_ref, row.row_ref, row.machine_ref), (row, self.gaps[ordinal]))
        return tuple(result.values())

    def _unknown_work(self, affected, covered, following):
        """The permanent operations in scope whose changeover stays unknown: each window member an affected arrangement
        belongs to and each member ``following`` an affected one (every member while the sequences are blocked). When
        only arrangements outside the scope leave the count unknown (an unplaced row blocking an empty window), they are
        the unknown work."""
        operations = self.operations
        result = {operations[ordinal] for ordinal in affected if operations[ordinal] in covered}
        result.update(following)
        if affected and not result:
            result = {operations[ordinal] for ordinal in affected}
        return result


@dataclass(frozen=True)
class ChangeoverScan:
    """One side's changeovers in one window (``ChangeoverSequence.scan``): the counts every reader shares, the kinds
    of actual work among the physical segments it consulted, and the facts only ``details`` renders. ``known_count``
    is None only while the side has no saved arrangements; ``reason`` names each kind of issue once while the count is
    unknown. ``consulted_row_actuals`` says a consulted segment is a report segment a saved row holds,
    ``consulted_background`` one no saved row holds: the actual work a saved source reads the count from, a zero count
    included."""

    count: Optional[int]
    known_count: Optional[int]
    changed_machine_count: Optional[int]
    known_changed_machine_count: Optional[int]
    state: str
    unknown_count: int
    covered_operation_refs: Tuple[str, ...]
    conflict: Optional[bool]
    conflict_count: Optional[int]
    reason: Optional[str]
    consulted_row_actuals: bool
    consulted_background: bool
    metric_version: str
    _sequence: ChangeoverSequence
    _consulted: FrozenSet[int]
    _events: Tuple[_Event, ...]
    _gaps: Tuple[Tuple[ChangeoverArrangement, Tuple[_GapRule, ...]], ...]
    _conflicts: Tuple[_Conflict, ...]

    @cached_property
    def consulted_keys(self) -> FrozenSet[ChangeoverPhysicalKey]:
        """Every physical occupancy the scan consulted, materialized on first use: only conditions read them."""
        arrangement = self._sequence.arrangement
        return frozenset(physical_key(arrangement(ordinal)) for ordinal in self._consulted)

    def summary(self) -> Dict[str, Any]:
        """The counts and members alone, as every count reader takes them (``build_changeover_metrics``)."""
        return {"count": self.count, "known_count": self.known_count,
                "changed_machine_count": self.changed_machine_count,
                "known_changed_machine_count": self.known_changed_machine_count, "state": self.state,
                "unknown_count": self.unknown_count, "covered_operation_refs": list(self.covered_operation_refs),
                "metric_version": self.metric_version}

    def events(self) -> List[Dict[str, Any]]:
        """The confirmed events in time order."""
        arrangement, starts = self._sequence.arrangement, self._sequence.starts
        events = sorted(self._events, key=lambda item: (starts[item.current], item.machine_ref, item.sequence))
        return [_event(item, arrangement) for item in events]

    def issues(self) -> List[Dict[str, Any]]:
        """Every missing fact and conflict the window's count reads, or why no arrangement could be read."""
        if self.known_count is None:
            return [{"code": "arrangements_unavailable", "message": ARRANGEMENTS_UNAVAILABLE_MESSAGE}]
        arrangement = self._sequence.arrangement
        issues = [{"code": code, "message": message, "field": field,
                   **({"machine_ref": row.machine_ref} if row.machine_ref is not None else {}),
                   "operation_ref": row.operation_ref, "row_ref": row.row_ref}
                  for row, rules in self._gaps for field, code, message in rules]
        issues.extend({"code": "arrangement_conflict", "message": _CONFLICT_MESSAGE,
                       **_ends(ref, arrangement(previous), arrangement(current))}
                      for ref, previous, current in self._conflicts)
        return issues

    def details(self) -> Dict[str, Any]:
        """The confirmed events in time order with every issue: what event details show."""
        issues = self.issues()
        return {"events": self.events(), "count": self.count,
                "known_count": self.known_count, "changed_machine_count": self.changed_machine_count,
                "known_changed_machine_count": self.known_changed_machine_count, "state": self.state,
                "unknown_count": self.unknown_count, "covered_operation_refs": list(self.covered_operation_refs),
                "conflict": self.conflict, "conflict_count": self.conflict_count, "issues": issues,
                "metric_version": self.metric_version, "source": "saved_arrangement_sequence"}


_EMPTY_SEQUENCE = ChangeoverSequence(().__getitem__, starts=(), operations=(), machines={}, unplaced=(), gaps={},
                                     changed=frozenset(), conflicts={}, groups={}, actual_kinds={})
#: A side without saved arrangements: its count stays unknown, never zero.
UNAVAILABLE_CHANGEOVER_SCAN = ChangeoverScan(
    count=None, known_count=None, changed_machine_count=None, known_changed_machine_count=None, state="unavailable",
    unknown_count=1, covered_operation_refs=(), conflict=None, conflict_count=None,
    reason=ARRANGEMENTS_UNAVAILABLE_MESSAGE, consulted_row_actuals=False, consulted_background=False,
    metric_version=CHANGEOVER_METRIC_VERSION, _sequence=_EMPTY_SEQUENCE, _consulted=frozenset(), _events=(), _gaps=(),
    _conflicts=())


def _arranged(arrangements):
    """Each arrangement holding machine time by its position among them, by machine or unplaced, and the gaps of those
    missing a fact. External work and point events hold no machine time, so they never take part."""
    rows: List[ChangeoverArrangement] = []
    machines: Dict[str, List[int]] = {}
    unplaced: List[int] = []
    gaps: Dict[int, Tuple[_GapRule, ...]] = {}
    for row in arrangements:
        if row.source == EXTERNAL or row.start == row.end:
            continue
        ordinal = len(rows)
        rows.append(row)
        found = _gaps(row)
        if found:
            gaps[ordinal] = found
        if row.machine_ref is not None:
            machines.setdefault(row.machine_ref, []).append(ordinal)
        else:
            unplaced.append(ordinal)
    return rows, machines, unplaced, gaps


def _conflicts(ordered, rows) -> List[_MachineConflict]:
    """The machine's conflicts between physical witnesses, each with the ordinals of every arrangement sharing either
    end. One witness per conflicting start: the first arrangement of its occupancy in sequence order; equal-operation
    segments do not clash.

    The two longest prior ends suffice to find the longest other operation.
    Their ends never decrease, so this scan stays linear after sequence sorting.
    """
    aliases: Dict[ChangeoverPhysicalKey, List[int]] = {}
    leaders: List[ChangeoverArrangement] = []
    found = []
    for ordinal in ordered:
        row = rows[ordinal]
        if row.source != INTERNAL:
            continue
        key = physical_key(row)
        if key in aliases:
            aliases[key].append(ordinal)
            continue
        aliases[key] = [ordinal]
        others = [item for item in leaders if item.operation_ref != row.operation_ref]
        if others and others[0].end > row.start:
            found.append((physical_key(others[0]), key))
        previous = next((item for item in leaders if item.operation_ref == row.operation_ref), None)
        if previous is None or previous.end <= row.end:
            leaders = sorted(others + [row], key=lambda item: item.end, reverse=True)[:2]
    return [(aliases[previous][0], aliases[current][0], tuple(aliases[previous] + aliases[current]))
            for previous, current in found]


def changeover_sequence(arrangements: Iterable[ChangeoverArrangement]) -> ChangeoverSequence:
    """The window-independent sequences of ``arrangements``: each machine's arrangements in sequence order (start,
    end, then ``sort_key``) with each direct predecessor's known type change and the machine's conflicts, the unplaced
    rows, every gap, and the physical occupancies arrangements share."""
    rows, machines, unplaced, gaps = _arranged(arrangements)
    ordered = {ref: sorted(values, key=lambda ordinal: (rows[ordinal].start, rows[ordinal].end, rows[ordinal].sort_key))
               for ref, values in machines.items()}
    changed = frozenset(
        current for sequence in ordered.values() for previous, current in zip(sequence, sequence[1:])
        if type_transition(rows[previous].type_ref, rows[current].type_ref,
                           rows[previous].operation_ref, rows[current].operation_ref) == 1)
    conflicts = {}
    for ref, sequence in ordered.items():
        found = _conflicts(sequence, rows)
        if found:
            conflicts[ref] = found
    first: Dict[ChangeoverPhysicalKey, int] = {}
    groups: Dict[int, int] = {}
    actual_kinds: Dict[int, int] = {}
    for ordinal, row in enumerate(rows):
        group = first.setdefault(physical_key(row), ordinal)
        if group != ordinal:
            groups[ordinal] = group
        if row.segment_index is not None:
            actual_kinds[group] = actual_kinds.get(group, 0) | (_ROW_ACTUAL if row.row_ref is not None else _BACKGROUND)
    return ChangeoverSequence(
        rows.__getitem__, starts=[datetime_to_us(row.start) for row in rows], operations=[row.operation_ref for row in rows],
        machines=ordered, unplaced=unplaced, gaps=gaps, changed=changed, conflicts=conflicts, groups=groups,
        actual_kinds=actual_kinds)


def scan_changeovers(arrangements: Iterable[ChangeoverArrangement], *, next_operation_refs: AbstractSet[str],
                     start: Optional[datetime] = None, end: Optional[datetime] = None) -> ChangeoverScan:
    """One window's scan (``ChangeoverSequence.scan``) of the sequences of ``arrangements`` built for it alone."""
    return changeover_sequence(arrangements).scan(next_operation_refs=next_operation_refs, start=start, end=end)


def count_known_changeovers(
    by_machine,
    *,
    candidate_op_ids: AbstractSet[int],
    changeover_background: MachineChangeoverBackground = EMPTY_CHANGEOVER_BACKGROUND,
) -> int:
    """Count known type transitions across internal machine sequences with the same validity rules as event projection.

    Only transitions entering an operation in ``candidate_op_ids`` are counted so
    purely historical outside-occupancy transitions and switches leaving scope do not
    inflate a candidate's changeover count. ``changeover_background`` supplies
    pre-bucketed, deduplicated, sorted per-machine left-neighbor context; segments
    already present in ``by_machine`` keep their existing ownership, while newly
    supplemented background segments never count as candidate targets.
    """
    total = 0
    for machine_ref, machine_rows in by_machine.items():
        if not machine_ref:
            continue
        background = changeover_background.get(machine_ref)
        if not background:
            if len(machine_rows) < 2:
                continue
            entries = [(item, item.op_id in candidate_op_ids) for item in machine_rows]
        else:
            existing = {(item.op_id, item.start_time, item.end_time) for item in machine_rows}
            entries = [(item, item.op_id in candidate_op_ids) for item in machine_rows]
            entries.extend(
                (seg, False)
                for seg in background
                if (seg.op_id, seg.start_time, seg.end_time) not in existing
            )
            if len(entries) < 2:
                continue
        entries.sort(key=lambda entry: (entry[0].start_time, entry[0].end_time, entry[0].op_id))
        for (previous, _prev_is_candidate), (current, current_is_candidate) in zip(entries, entries[1:]):
            if previous.op_id <= 0 or current.op_id <= 0 or not current_is_candidate:
                continue
            if type_transition(previous.op_type_id, current.op_type_id, previous.op_id, current.op_id) == 1:
                total += 1
    return total
