"""One actual-type changeover rule for numeric evaluation and saved events.

Adapters supply actual type identities and times. Labels never identify a type.
Each device's complete nonzero internal sequence establishes predecessors before
the next arrangement's start is selected into a half-open window.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import AbstractSet, Any, Optional, Tuple

from .value_domains import EXTERNAL, INTERNAL

#: Saved changeover events count each occupied segment on its own machine (``ChangeoverArrangement.segment_index``);
#: the covered and the unknown work count the permanent operations in scope (``project_changeover_events``).
CHANGEOVER_METRIC_VERSION = "type_changeover_v2"


@dataclass(frozen=True)
class ChangeoverArrangement:
    """One arranged occupancy on one machine: a whole arranged row (``segment_index`` None) or one 0-based report
    segment of a row whose occupancy is its actual report segments."""

    machine_ref: Optional[str]
    machine_label: Optional[str]
    operation_ref: str
    row_ref: str
    segment_index: Optional[int]
    type_ref: Optional[str]
    type_label: Optional[str]
    start: datetime
    end: datetime
    source: Optional[str]
    sort_key: Tuple[Any, ...]


def type_transition(previous_type_ref, next_type_ref, previous_operation_ref, next_operation_ref):
    """Known adjacent identity change; a missing actual identity stays unknown."""
    if not previous_type_ref or not next_type_ref:
        return None
    if previous_operation_ref == next_operation_ref:
        return 0
    return int(previous_type_ref != next_type_ref)


def _selected(row, start, end, operations):
    if operations is not None and row.operation_ref not in operations:
        return False
    return (start is None or row.start >= start) and (end is None or row.start < end)


def _problems(row):
    result = []
    for field, value, code, message in (
        ("source", row.source == INTERNAL, "arrangement_source_unknown", "保存安排的内制来源缺项，切换顺序未知。"),
        ("machine_ref", row.machine_ref, "resource_identity_unknown", "保存安排缺少永久设备身份，切换顺序未知。"),
        ("type_ref", row.type_ref, "process_type_unknown", "保存安排缺少实际工种身份，切换次数保留已知小计。"),
    ):
        if not value:
            result.append({"code": code, "message": message, "field": field,
                           **({"machine_ref": row.machine_ref} if row.machine_ref is not None else {}),
                           "operation_ref": row.operation_ref, "row_ref": row.row_ref})
    return result


def _event(machine_ref, previous, current, sequence, *, conflict):
    overlap = previous.end > current.start
    return {"machine_ref": machine_ref, "machine_label": current.machine_label,
            "previous_operation_ref": previous.operation_ref, "next_operation_ref": current.operation_ref,
            "previous_row_ref": previous.row_ref, "next_row_ref": current.row_ref,
            "previous_segment_index": previous.segment_index, "next_segment_index": current.segment_index,
            "previous_type_ref": previous.type_ref, "next_type_ref": current.type_ref,
            "previous_type": previous.type_label, "next_type": current.type_label,
            "previous_start": previous.start.isoformat(), "previous_end": previous.end.isoformat(),
            "next_start": current.start.isoformat(), "next_end": current.end.isoformat(),
            "sequence": sequence, "overlap": overlap, "conflict": conflict,
            "state": "partial" if conflict else "complete"}


def _conflicts(ordered):
    """One witness per conflicting start; equal-operation segments do not clash.

    The two longest prior ends suffice to find the longest other operation.
    Their ends never decrease, so this scan stays linear after sequence sorting.
    """
    leaders, result = [], []
    for ordinal, row in ordered:
        if row.source != INTERNAL:
            continue
        others = [item for item in leaders if item[1].operation_ref != row.operation_ref]
        if others and others[0][1].end > row.start:
            result.append((others[0], (ordinal, row)))
        previous = next((item for item in leaders if item[1].operation_ref == row.operation_ref), None)
        if previous is None or previous[1].end <= row.end:
            leaders = [item for item in leaders if item[1].operation_ref != row.operation_ref] + [(ordinal, row)]
            leaders = sorted(leaders, key=lambda item: item[1].end, reverse=True)[:2]
    return result


def project_changeover_events(arrangements, *, start=None, end=None, work_available=True,
                             next_operation_refs=None):
    """Confirmed sorted events plus completeness over the actual saved sequence.

    ``covered_operation_refs`` are the window's members: the operations in scope with machine time starting inside
    it. ``unknown_count`` counts the operations whose changeover stays unknown, at least one while the count does.
    """
    if not work_available:
        return {"events": [], "count": None, "known_count": None, "changed_machine_count": None,
                "known_changed_machine_count": None, "state": "unavailable", "unknown_count": 1,
                "covered_operation_refs": [], "conflict": None, "conflict_count": None,
                "issues": [{"code": "arrangements_unavailable", "message": "比较对象缺少保存安排，工种切换次数未知。"}],
                "metric_version": CHANGEOVER_METRIC_VERSION, "source": "saved_arrangement_sequence"}
    operations = set(next_operation_refs) if next_operation_refs is not None else None
    rows, machines, unplaced, problems = {}, {}, [], {}
    for row in arrangements:
        # External work and point events hold no machine time, so they never take part in a sequence.
        if row.source == EXTERNAL or row.start == row.end:
            continue
        ordinal = len(rows)
        rows[ordinal] = row
        problems[ordinal] = _problems(row)
        if row.machine_ref is not None:
            machines.setdefault(row.machine_ref, []).append((ordinal, row))
        else:
            unplaced.append((ordinal, row))
    relevant, conflicted, scoped_conflicts, events = set(), set(), [], []
    ordered_machines, all_selected = {}, set()
    for ref, values in machines.items():
        ordered = sorted(values, key=lambda item: (item[1].start, item[1].end, item[1].sort_key))
        ordered_machines[ref] = ordered
        selected = {ordinal for ordinal, row in ordered if _selected(row, start, end, operations)}
        all_selected.update(selected)
        relevant.update(selected)
        for (previous_ordinal, _previous), (_current_ordinal, _current) in zip(ordered, ordered[1:]):
            if _current_ordinal in selected:
                relevant.add(previous_ordinal)
        conflicts = _conflicts(ordered)
        for previous, current in conflicts:
            conflicted.update((previous[0], current[0]))
            if previous[0] in relevant or current[0] in relevant:
                scoped_conflicts.append((ref, previous, current))
    # The window's members: the permanent operations in scope with machine time starting inside it. A predecessor
    # outside it only gives its sequence evidence.
    covered = {rows[ordinal].operation_ref for ordinal in all_selected}
    # A row without a machine may sit on any machine, so it blocks every sequence; a timed future row cannot
    # precede any next.start inside this window.
    blocked = False
    for ordinal, row in unplaced:
        if end is not None and row.start >= end:
            continue
        relevant.add(ordinal)
        blocked = True
        if _selected(row, start, end, operations):
            covered.add(row.operation_ref)
    unknown = {ordinal for ordinal in relevant if problems[ordinal]}
    affected = unknown | (conflicted & relevant)
    # The unknown work is the permanent operations in scope whose changeover stays unknown: each window member an
    # affected arrangement belongs to, every selected one while the sequences are blocked, and each selected one
    # following an affected arrangement, even one outside the window or scope.
    unknown_operations = {rows[ordinal].operation_ref for ordinal in affected if rows[ordinal].operation_ref in covered}
    if blocked:
        unknown_operations.update(rows[ordinal].operation_ref for ordinal in all_selected)
    else:
        for ref, ordered in ordered_machines.items():
            for sequence, (previous_entry, current_entry) in enumerate(zip(ordered, ordered[1:]), 1):
                previous_ordinal, previous = previous_entry
                current_ordinal, current = current_entry
                if current_ordinal not in all_selected:
                    continue
                if previous_ordinal in affected:
                    unknown_operations.add(current.operation_ref)
                if problems[previous_ordinal] or problems[current_ordinal]:
                    continue
                if type_transition(previous.type_ref, current.type_ref, previous.operation_ref,
                                   current.operation_ref) != 1:
                    continue
                conflict = previous_ordinal in conflicted or current_ordinal in conflicted
                events.append(_event(ref, previous, current, sequence, conflict=conflict))
    complete = not affected
    if not complete and not unknown_operations:
        # Only arrangements outside the scope leave the count unknown (an unplaced row blocking an empty window):
        # they are the unknown work.
        unknown_operations = {rows[ordinal].operation_ref for ordinal in affected}
    events.sort(key=lambda item: (item["next_start"], item["machine_ref"], item["sequence"], item["next_row_ref"]))
    issues, seen = [], set()
    for ordinal in sorted(relevant):
        for item in problems[ordinal]:
            key = item["code"], item["row_ref"], item["operation_ref"], item.get("machine_ref")
            if key not in seen:
                issues.append(item)
                seen.add(key)
    for ref, previous, current in scoped_conflicts:
        issues.append({"code": "arrangement_conflict", "message": "设备上的不同工序安排重叠，工种切换统计附冲突状态。",
                       "machine_ref": ref, "previous_operation_ref": previous[1].operation_ref,
                       "next_operation_ref": current[1].operation_ref,
                       "previous_row_ref": previous[1].row_ref, "next_row_ref": current[1].row_ref})
    state = "complete" if complete else "partial" if machines else "unavailable"
    unknown_geometry = any(item["field"] in ("source", "machine_ref") for ordinal in unknown for item in problems[ordinal])
    changed = len({event["machine_ref"] for event in events})
    return {"events": events, "count": len(events) if complete else None, "known_count": len(events),
            "changed_machine_count": changed if complete else None, "known_changed_machine_count": changed,
            "state": state, "unknown_count": len(unknown_operations), "covered_operation_refs": sorted(covered),
            "conflict": True if scoped_conflicts else None if unknown_geometry else False,
            "conflict_count": len(scoped_conflicts), "issues": issues,
            "metric_version": CHANGEOVER_METRIC_VERSION, "source": "saved_arrangement_sequence"}


def count_known_changeovers(by_machine, *, candidate_op_ids: AbstractSet[int]) -> int:
    """Count known type transitions across internal machine sequences with the same validity rules as event projection.

    Only transitions involving at least one operation in ``candidate_op_ids`` are counted so
    purely historical outside-occupancy transitions do not inflate a candidate's changeover count.
    """
    total = 0
    for machine_ref, machine_rows in by_machine.items():
        if not machine_ref or len(machine_rows) < 2:
            continue
        ordered = sorted(machine_rows, key=lambda item: (item.start_time, item.end_time, item.op_id))
        for previous, current in zip(ordered, ordered[1:]):
            if previous.op_id <= 0 or current.op_id <= 0:
                continue
            if previous.op_id not in candidate_op_ids and current.op_id not in candidate_op_ids:
                continue
            if type_transition(previous.op_type_id, current.op_type_id, previous.op_id, current.op_id) == 1:
                total += 1
    return total
