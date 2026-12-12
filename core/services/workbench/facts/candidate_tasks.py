"""Task labels and execution context are projections of the captured generation."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from core.models.enums import DEFERRED_OPERATION_REASON_VALUES
from core.models.scheduler_public_errors import failure_reasons_by_op_id
from core.models.workbench_load_limits import MAX_RUN_RECORD_TASKS
from core.shared.local_datetime import row_interval

from .arrangement_segments import (
    arrangement_overlaps_window,
    arrangement_segments,
    occupied_resource_refs,
    occupied_segment_dtos,
)
from .candidate_projection import scheduled_ids
from .candidate_values import bounded_size, corrupt
from .zero_duration import point_event_dto


def decode_candidate_task_row(row: Mapping[str, Any]) -> Dict[str, Any]:
    start, end = row_interval(row)
    return {
        "row_ref": row["row_ref"],
        "operation_ref": row["operation_ref"],
        "op_id": row["op_id"],
        "source": row["source"],
        "machine_id": row["machine_id"],
        "operator_id": row["operator_id"],
        "start_time": start,
        "end_time": end,
        "retention_reason": row["retention_reason"],
    }


def occupied_resource_details(
    item: Mapping[str, Any],
    facts,
    start: datetime,
    end: datetime,
    *,
    operation_ref: str,
) -> Tuple[List[str], List[str], List[Dict[str, Any]]]:
    history = facts.execution_history_segments(operation_ref) if item["source"] == "internal" else ()
    segments = arrangement_segments(
        source=item["source"],
        retention_reason=item["retention_reason"],
        interval=(start, end),
        machine=item["machine"],
        operator=item["operator"],
        history=history,
    )
    machines, operators = occupied_resource_refs(segments)
    return machines, operators, occupied_segment_dtos(segments)


def operation_labels(facts, ref, op_id=None, *, operation=None):
    """An archived operation's shared read-only labels and the operation; mutating callers copy at their rewrite point."""
    if operation is None:
        operation = facts.operation(ref, op_id)
    return facts.base_operation_labels(ref, operation), operation


def _task_dto_base(row, facts, start, end, *, operation):
    """A saved task over its operation's shared labels (the operation's supplier included): the row adds its own
    interval, source, retention reason and the machine and operator it is arranged on."""
    labels, _ = operation_labels(facts, row["operation_ref"], row["op_id"], operation=operation)
    is_point = start == end
    start_iso = start.isoformat()
    task = {
        **labels,
        "row_ref": row["row_ref"],
        "start": start_iso,
        "end": start_iso if is_point else end.isoformat(),
        "source": row["source"],
        "retention_reason": row["retention_reason"],
    }
    if is_point:
        task.update(point_event_dto())
    for kind in ("machine", "operator"):
        task[kind] = facts.assigned_resource(kind, row[kind + "_id"])
    return task


def _task_dto(row, facts, start, end, *, operation):
    task = _task_dto_base(row, facts, start, end, operation=operation)
    occupied_machines, occupied_operators, occupied_segments = occupied_resource_details(
        task, facts, start, end, operation_ref=row["operation_ref"]
    )
    task["occupied_machine_refs"] = occupied_machines
    task["occupied_operator_refs"] = occupied_operators
    task["occupied_segments"] = occupied_segments
    return task


@dataclass(frozen=True)
class ValidatedCandidateTasks:
    """One candidate's saved task rows bound to its scheduled operations; ``prepared_tasks`` holds each row's
    archived operation, read once, by row ref."""

    raw_tasks: List[Dict[str, Any]]
    task_intervals: Dict[str, Tuple[datetime, datetime]]
    scheduled_op_ids: Set[int]
    prepared_tasks: Dict[str, Dict[str, Any]]


def validate_candidate_tasks(store, candidate, facts) -> ValidatedCandidateTasks:
    """Read a candidate's saved tasks once and bind them to its scheduled operations and their archived operations.

    ``CandidateStore.tasks`` reads exactly ``task_count`` rows and the store's candidate record holds
    ``task_count`` equal to the scheduled operations, so the rows and the scheduled operations correspond one to one.
    Each row's ``op_id`` is one of them, once, and the one its ``operation_ref`` was archived for (one missing from
    the archive is corrupt); time order, the point flag and value domains are the store boundary's. Point events were
    proven zero-duration when generated (``zero_duration.candidate_point_validator``) and their facts are immutable since.
    """
    rows = store.tasks(candidate["candidate_ref"])
    ids = scheduled_ids(candidate)
    intervals: Dict[str, Tuple[datetime, datetime]] = {}
    prepared_tasks: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        op_id = row["op_id"]
        if op_id not in ids:
            corrupt()
        operation = facts.operation(row["operation_ref"], op_id)
        prepared_tasks[row["row_ref"]] = operation
        intervals[row["row_ref"]] = (row["start_time"], row["end_time"])
    return ValidatedCandidateTasks(rows, intervals, ids, prepared_tasks)


def project_validated_tasks(rows, facts, intervals, *, prepared_tasks):
    result = []
    for row in rows:
        start, end = intervals[row["row_ref"]]
        result.append(_task_dto(row, facts, start, end, operation=prepared_tasks[row["row_ref"]]))
    return result


def project_candidate_bundle_tasks(rows, facts, intervals, occupied_details_by_op):
    result = []
    for row in rows:
        start, end = intervals[row["row_ref"]]
        task = _task_dto_base(row, facts, start, end, operation=None)
        op_ref = row["operation_ref"]
        history = (
            facts.execution_history_segments(op_ref)
            if task["source"] == "internal" and op_ref in occupied_details_by_op
            else ()
        )
        segments = arrangement_segments(
            source=task["source"],
            retention_reason=task["retention_reason"],
            interval=(start, end),
            machine=task["machine"],
            operator=task["operator"],
            history=history,
        )
        occupied_machines, occupied_operators = occupied_resource_refs(segments)
        task["occupied_machine_refs"] = occupied_machines
        task["occupied_operator_refs"] = occupied_operators
        task["occupied_segments"] = occupied_segment_dtos(segments)
        result.append(task)
    return result


def unplanned_reason(
    row: Mapping[str, Any],
    *,
    failure_reason: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """An admitted disposition row's unplanned reason: a skipped row joins its issues' messages, which the
    admission boundary proved present and non-blank (``candidate_projection.admit_disposition_rows``);
    a solver/pre-excluded unscheduled row uses its prioritized structured failure reason when recorded."""
    if row["status"] != "skipped":
        if failure_reason is not None:
            return {"code": failure_reason["code"], "message": failure_reason["message"]}
        return {"code": "candidate_operation_unscheduled", "message": "这个候选方案没有给这道工序排时间。"}
    issues = row["issues"]
    material_wait = any(issue["code"] in DEFERRED_OPERATION_REASON_VALUES for issue in issues)
    return {"code": "input_operation_skipped",
            "message": ("缺料未安排：" if material_wait else "排产时未安排：") + "；".join(
                issue["message"] for issue in issues)}


def unplanned_projection(
    disposition,
    facts,
    *,
    closed_out_ids,
    scheduled_op_ids,
    failure_reasons: Mapping[int, Mapping[str, str]],
):
    result = []
    for ref, row in disposition.items():
        op_id = row["op_id"]
        if op_id in scheduled_op_ids or op_id in closed_out_ids:
            continue
        labels, _ = operation_labels(facts, ref)
        result.append(
            {
                **labels,
                "row_ref": None,
                "status": "skipped" if row["status"] == "skipped" else "unscheduled",
                "reason": unplanned_reason(row, failure_reason=failure_reasons.get(op_id)),
                "occupied_machine_refs": [],
                "occupied_operator_refs": [],
                "occupied_segments": [],
            }
        )
    return result


def scope_workspace_tasks(source, scope):
    facts = source.facts
    raw_tasks = source.raw_tasks
    if scope.batch_ref is not None:
        raw_tasks = [row for row in raw_tasks if facts.operation_batch_ref(row["operation_ref"]) == scope.batch_ref]
    if scope.window is not None:
        start, end = scope.window.start, scope.window.end
        raw_tasks = [
            row
            for row in raw_tasks
            if arrangement_overlaps_window(
                source.task_intervals[row["row_ref"]],
                facts.execution_history_segments(row["operation_ref"]) if row["source"] == "internal" else (),
                start,
                end,
            )
        ]
    tasks = (
        source.tasks
        if len(raw_tasks) == len(source.raw_tasks)
        else source.project_tasks(raw_tasks)
    )
    unplanned = (
        source.unplanned
        if scope.batch_ref is None
        else source.project_unplanned_for_batch(scope.batch_ref)
    )
    return _sort_scoped_tasks_and_unplanned(tasks, unplanned, scope)


def _sort_scoped_tasks_and_unplanned(tasks: List[Dict[str, Any]], unplanned: List[Dict[str, Any]], scope):
    def order(row):
        if scope.sort == "sequence":
            return operation_sequence_order(row)
        return row[scope.sort], row["operation_ref"]

    return (
        sorted(tasks, key=order, reverse=scope.order == "desc"),
        sorted(unplanned, key=operation_sequence_order, reverse=scope.order == "desc"),
    )


def scope_export_tasks(store, saved, candidate, scope, *, scheduled_op_ids, closed_out_ids):
    """Push single-batch and/or narrow-window task reads into SQLite for candidate exports while preserving trailing
    unplanned rows."""
    facts = saved.facts
    disposition = saved.disposition
    candidate_ref = candidate["candidate_ref"]
    if scope.batch_ref is not None:
        batch_id = facts.batch_ids_by_ref[scope.batch_ref]
        batch_op_ids = facts.operation_ids_by_batch[batch_id]
        batch_op_refs = [facts.operation_refs[op_id] for op_id in batch_op_ids]
        target_disposition = {ref: disposition[ref] for ref in batch_op_refs}
        extra_ops = (
            sorted(
                ref
                for ref in batch_op_refs
                if facts.operation(ref)["source"] == "internal"
                and any(
                    seg.start < scope.window.end and seg.end > scope.window.start
                    for seg in facts.execution_history_segments(ref)
                )
            )
            if scope.window is not None
            else ()
        )
        raw_rows = list(
            store.repo.task_rows_for_operations(
                candidate_ref,
                batch_op_refs,
                window=scope.window,
                extra_operation_refs=extra_ops,
            )
        )
        if scope.window is None and len(raw_rows) != len(batch_op_ids & scheduled_op_ids):
            corrupt()
    else:
        assert scope.window is not None
        history_window_ops = facts.execution_window_operation_refs(scope.window.start, scope.window.end)
        raw_rows = []
        for row in store.repo.task_rows_in_window(
            candidate_ref,
            scope.window,
            MAX_RUN_RECORD_TASKS + 1,
            extra_operation_refs=sorted(history_window_ops),
        ):
            bounded_size(len(raw_rows) + 1, MAX_RUN_RECORD_TASKS)
            raw_rows.append(row)
        target_disposition = disposition

    tasks = []
    task_count = candidate["task_count"]
    for raw in raw_rows:
        op_id = raw["op_id"]
        if raw["ordinal"] >= task_count or op_id not in scheduled_op_ids:
            corrupt()
        operation = facts.operation(raw["operation_ref"], op_id)
        typed_row = decode_candidate_task_row(raw)
        tasks.append(
            _task_dto(
                typed_row,
                facts,
                typed_row["start_time"],
                typed_row["end_time"],
                operation=operation,
            )
        )

    unplanned = unplanned_projection(
        target_disposition,
        facts,
        closed_out_ids=closed_out_ids,
        scheduled_op_ids=scheduled_op_ids,
        failure_reasons=failure_reasons_by_op_id(candidate["artifact"]["summary"]["failure_details"]),
    )
    return _sort_scoped_tasks_and_unplanned(tasks, unplanned, scope)


def operation_sequence_order(row):
    """Arranged and unplanned operations share one order: sequence, then permanent operation ref."""
    return row["sequence"], row["operation_ref"]


def candidate_interval_span(raw_tasks, intervals, facts):
    """Full span of a candidate's arranged tasks, including frozen historical actual segments."""
    if not intervals:
        return None
    starts = [start for start, _ in intervals.values()]
    ends = [end for _, end in intervals.values()]
    for row in raw_tasks:
        if row["source"] != "internal":
            continue
        for seg in facts.execution_history_segments(row["operation_ref"]):
            starts.append(seg.start)
            ends.append(seg.end)
    return {
        "start": min(starts).isoformat(),
        "end": max(ends).isoformat(),
    }


def task_span(tasks):
    if not tasks:
        return None
    starts = []
    ends = []
    for row in tasks:
        starts.append(row["start"])
        ends.append(row["end"])
        for seg in row["occupied_segments"]:
            starts.append(seg["start"])
            ends.append(seg["end"])
    return {"start": min(starts), "end": max(ends)}
