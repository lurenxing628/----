"""Trial interval parsing and archived occupancy spans."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Mapping, Optional, Tuple

from core.algorithm_contracts.schedule_point_evidence import SchedulePointEvidence, is_point_work
from core.models.workbench_trial import reject
from core.services.workbench.facts.zero_duration import PointEventError, point_work_quantity
from core.shared.stored_dates import stored_local_iso_datetime

from .arrangements import same_arrangement
from .occupancy import ReportedExecution, arranged_occupancy, planned_occupancy, reported_archive

_ARRANGEMENT_INVALID = "试调保存的安排时间已损坏，不能继续核对或采用，正式计划没有改变。请从当前正式计划重新发起试调。"


def trial_point_witness(original, arrangement, *, at):
    """The point witness of a zero-length ``arrangement`` of ``original`` at its admitted instant ``at``."""
    point_work = original.get("point_work")
    if point_work is None:
        raise PointEventError("point_evidence_missing", "这条起止时间相同的历史安排没有留下零工时工序的核对依据。")
    op = point_work["operation"]
    quantity = point_work_quantity(op["piece_id"], point_work["batch"]["quantity"], point_work["execution"])
    setup, unit = op["setup_hours"], op["unit_hours"]
    machine_id, operator_id = arrangement["machine_id"], arrangement["operator_id"]
    if not is_point_work(op["source"], setup, unit, quantity) or any(
        type(key) is not str or not key.strip() for key in (machine_id, operator_id)
    ):
        raise PointEventError("point_evidence_invalid", "零工时工序的安排与核对依据不一致。")
    return SchedulePointEvidence(op["id"], machine_id, operator_id, at, setup, unit, quantity)


def admitted_times(value):
    """One arrangement's stored ``(start, end)``.

    Draft rows (``original_json``/``current_json``) and a saved scenario's ``payload_json`` times are JSON copies
    without a table CHECK; this is their only read boundary, and rows computed in this process for a create pass
    here too. An edit hands over the interval it computed for its row (``TrialValidator.adjusted``). It admits only
    the storage invariants, strict instants and ``start <= end``, and rejects a breach as damaged storage.
    """
    start, end = stored_local_iso_datetime(value["start"]), stored_local_iso_datetime(value["end"])
    if start is None or end is None or end < start:
        reject("trial_snapshot_invalid", _ARRANGEMENT_INVALID)
    return start, end


def admitted_spans(rows):
    """Each row's admitted current ``(start, end)`` (``admitted_times``), by row ref."""
    return {row["row_ref"]: admitted_times(row["current"]) for row in rows}


def _point_witness(span, value, *, original):
    """The witness of ``value`` when its admitted ``span`` is zero-length and its point work proves it a point
    event, else None.

    Whether a zero-length row is a proven point event is a domain judgment, not a storage invariant: an unproven one
    keeps its ``(start, start)`` interval without a witness, so it is in no points map and validation, adoption and
    freezing block it by their own rules.
    """
    start, end = span
    if start < end:
        return None
    try:
        return trial_point_witness(original, value, at=start)
    except PointEventError:
        return None


def _admitted_interval(value, *, original):
    """One arrangement's admitted interval (``admitted_times``) and its point witness (``_point_witness``)."""
    span = admitted_times(value)
    return span, _point_witness(span, value, original=original)


def original_interval(row):
    """The admitted ``(start, end)`` and point witness (or None) of ``row``'s original arrangement: the
    ``original_by_row`` / ``original_points_by_row`` judgement of ``build_trial_intervals`` for this one row."""
    return _admitted_interval(row["original"]["arrangement"], original=row["original"])


def build_trial_intervals(
    rows,
    *,
    reported: Mapping[str, ReportedExecution],
    current_spans: Mapping[str, Tuple[datetime, datetime]],
    original_intervals: Optional[Mapping[str, Tuple[Tuple[datetime, datetime], Any]]] = None,
):
    """Each row's admitted current and original interval, their point witnesses and the resources they occupy.

    ``current_spans`` are the rows' admitted current intervals by row ref (``admitted_spans``, or the ones an edit
    handed over with its changed row), handed on read-only as ``current_by_row``; ``original_intervals`` hands over
    any original ``(span, witness)`` already admitted by the caller. ``current_bounds`` are the first current start
    and the last current end over every row, a retired row and a point event's instant included: the trial's display
    window, its capacity window and history span, and the days its adoption is rechecked by."""
    current_by_op = {}
    current_points_by_op, current_points_by_row = {}, {}
    original_by_row = {}
    original_points_by_row = {}
    current_occupancy, original_occupancy = {}, {}
    current_actual_rows, original_actual_rows = set(), set()
    first_start, last_end = current_spans[rows[0]["row_ref"]]
    for row in rows:
        original = row["original"]
        current = row["current"]
        orig_arr = original["arrangement"]
        op_ref = row["operation_ref"]
        row_ref = row["row_ref"]
        is_internal = original["operation"]["source"] == "internal"
        curr_span = current_spans[row_ref]
        if original_intervals is not None and row_ref in original_intervals:
            orig_span, orig_witness = original_intervals[row_ref]
            if orig_witness is not None:
                original_points_by_row[row_ref] = orig_witness
            if (
                current["start"] == orig_arr["start"] == current["end"] == orig_arr["end"]
                and same_arrangement(current, orig_arr)
            ):
                curr_witness = orig_witness
            else:
                curr_witness = _point_witness(curr_span, current, original=original)
        else:
            curr_witness = _point_witness(curr_span, current, original=original)
            if (
                current["start"] == orig_arr["start"]
                and current["end"] == orig_arr["end"]
                and (current["start"] != current["end"] or same_arrangement(current, orig_arr))
            ):
                orig_span = curr_span
                if curr_witness is not None:
                    original_points_by_row[row_ref] = curr_witness
            else:
                orig_span, orig_witness = _admitted_interval(orig_arr, original=original)
                if orig_witness is not None:
                    original_points_by_row[row_ref] = orig_witness
        current_by_op[op_ref] = curr_span
        first_start, last_end = min(first_start, curr_span[0]), max(last_end, curr_span[1])
        if curr_witness is not None:
            current_points_by_op[curr_witness.op_id] = curr_witness
            current_points_by_row[row_ref] = curr_witness
        curr_reported = reported[op_ref]
        anchor = original.get("execution_anchor")
        is_completed_anchor = anchor is not None and anchor["basis"] == "completed_actuals"
        curr_segments, curr_used_actual = arranged_occupancy(
            curr_span, current, curr_reported, anchored_actual=is_completed_anchor
        )
        current_occupancy[row_ref] = curr_segments
        if is_internal and curr_used_actual:
            current_actual_rows.add(row_ref)
        if original["source_basis_kind"] == "execution_seed":
            shared = original["execution"] is curr_reported.execution
            orig_reported = curr_reported if shared else reported_archive(original["execution"])
            orig_segments, orig_used_actual = arranged_occupancy(
                orig_span, orig_arr, orig_reported, anchored_actual=False
            )
            original_occupancy[row_ref] = orig_segments
            if is_internal and orig_used_actual:
                original_actual_rows.add(row_ref)
        else:
            original_occupancy[row_ref] = planned_occupancy(orig_span, orig_arr)
        original_by_row[row_ref] = orig_span
    return {
        "current_by_op": current_by_op,
        "current_by_row": current_spans,
        "current_bounds": (first_start, last_end),
        "current_points_by_op": current_points_by_op,
        "current_points_by_row": current_points_by_row,
        "original_by_row": original_by_row,
        "original_points_by_row": original_points_by_row,
        "current_occupancy_by_row": current_occupancy,
        "original_occupancy_by_row": original_occupancy,
        "current_actual_rows": frozenset(current_actual_rows),
        "original_actual_rows": frozenset(original_actual_rows),
    }


def build_archived_trial_intervals(rows, *, execution: Mapping[str, Dict[str, Any]]):
    """Each row's current and original interval and occupancy from archived execution snapshots."""
    return build_trial_intervals(
        rows,
        reported={row["operation_ref"]: reported_archive(execution[row["operation_ref"]]) for row in rows},
        current_spans=admitted_spans(rows),
    )
