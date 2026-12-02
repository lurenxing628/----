"""Task labels and execution context are projections of the captured generation."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, cast

from core.models.workbench_load_limits import MAX_RUN_RECORD_TASKS
from core.shared.local_datetime import row_interval

from .candidate_facts import RESOURCE_TABLES, OccupiedSegmentTuple
from .candidate_projection import scheduled_ids
from .candidate_values import bounded_size, corrupt
from .zero_duration import overlaps, point_event_dto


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
        "locked": row["locked"] == 1,
    }


def frozen_occupied_segment_details(
    segs: Sequence[Mapping[str, Any]],
) -> Tuple[List[str], List[str], List[Dict[str, Any]]]:
    machines = list(dict.fromkeys(cast(str, seg["machine_ref"]) for seg in segs))
    operators = list(dict.fromkeys(cast(str, seg["operator_ref"]) for seg in segs))
    occupied_segments = [
        {
            "start": seg["start"],
            "end": seg["end"],
            "machine": {"ref": seg["machine_ref"], "label": seg["machine_label"]},
            "operator": {"ref": seg["operator_ref"], "label": seg["operator_label"]},
        }
        for seg in segs
    ]
    return machines, operators, occupied_segments


def occupied_segment_details(
    segs: Tuple[OccupiedSegmentTuple, ...],
) -> Tuple[List[str], List[str], List[Dict[str, Any]]]:
    machines = list(dict.fromkeys(cast(str, machine["ref"]) for _, _, machine, _ in segs))
    operators = list(dict.fromkeys(cast(str, operator["ref"]) for _, _, _, operator in segs))
    occupied_segments = [
        {
            "start": seg_start.isoformat(),
            "end": seg_end.isoformat(),
            "machine": machine,
            "operator": operator,
        }
        for seg_start, seg_end, machine, operator in segs
    ]
    return machines, operators, occupied_segments


def _occupied_details_from_tuples(
    item: Mapping[str, Any],
    segs: Optional[Tuple[OccupiedSegmentTuple, ...]],
) -> Tuple[List[str], List[str], List[Dict[str, Any]]]:
    if segs is not None:
        return occupied_segment_details(segs)
    machines = [] if item["machine"] is None else [item["machine"]["ref"]]
    operators = [] if item["operator"] is None else [item["operator"]["ref"]]
    return machines, operators, []


def occupied_resource_details(
    item: Mapping[str, Any],
    facts,
    start: datetime,
    end: datetime,
    *,
    operation_ref: str,
) -> Tuple[List[str], List[str], List[Dict[str, Any]]]:
    if start == end or item["source"] != "internal":
        return [], [], []
    return _occupied_details_from_tuples(item, facts.execution_occupied_tuples(operation_ref))


def task_resource(facts, kind, key):
    """The archived resource a task assigns, by its permanent ref and archived name (``name`` is ``NOT NULL`` and
    every write entry rejects a blank one)."""
    if key is None or key == "":
        return None
    return {"ref": facts.entity_ref(kind, key), "label": facts.related(RESOURCE_TABLES[kind], key)["name"]}


def operation_labels(facts, ref, op_id=None, *, operation=None):
    """An archived operation's shared read-only labels and the operation; mutating callers copy at their rewrite point."""
    if operation is None:
        operation = facts.operation(ref, op_id)
    return facts.base_operation_labels(ref, operation), operation


def _task_dto_base(row, facts, start, end, *, operation):
    labels, operation = operation_labels(facts, row["operation_ref"], row["op_id"], operation=operation)
    is_point = start == end
    start_iso = start.isoformat()
    task = {
        **labels,
        "row_ref": row["row_ref"],
        "start": start_iso,
        "end": start_iso if is_point else end.isoformat(),
        "source": row["source"],
        "locked": row["locked"],
    }
    if is_point:
        task.update(point_event_dto())
    for kind in ("machine", "operator"):
        task[kind] = task_resource(facts, kind, row[kind + "_id"])
    task["supplier"] = task_resource(facts, "supplier", operation["supplier_id"])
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
        if start == end or task["source"] != "internal":
            occupied_machines, occupied_operators, occupied_segments = [], [], []
        else:
            details = occupied_details_by_op.get(row["operation_ref"])
            if details is not None:
                occupied_machines, occupied_operators, occupied_segments = details
            else:
                occupied_machines = [] if task["machine"] is None else [task["machine"]["ref"]]
                occupied_operators = [] if task["operator"] is None else [task["operator"]["ref"]]
                occupied_segments = []
        task["occupied_machine_refs"] = occupied_machines
        task["occupied_operator_refs"] = occupied_operators
        task["occupied_segments"] = occupied_segments
        result.append(task)
    return result


def unplanned_reason(row: Mapping[str, Any]) -> Dict[str, Any]:
    skipped = row["status"] == "skipped"
    message = "这个候选方案没有给这道工序排时间。"
    if skipped:
        issues = row["issues"]
        material_wait = any(issue["code"] in ("material_not_ready", "material_after_window") for issue in issues)
        explanations = [issue["message"] for issue in issues if type(issue.get("message")) is str and issue["message"].strip()]
        message = ("缺料未安排：" if material_wait else "排产时未安排：") + (
            "；".join(explanations) if explanations else "具体原因未记录。")
    return {"code": "input_operation_skipped" if skipped else "candidate_operation_unscheduled",
            "message": message}


def unplanned_projection(disposition, facts, *, closed_out_ids, scheduled_op_ids):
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
                "reason": unplanned_reason(row),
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
            for low, high in (source.task_intervals[row["row_ref"]],)
            if overlaps(low, high, start, end)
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
        raw_rows = list(
            store.repo.task_rows_for_operations(
                candidate_ref, batch_op_refs, window=scope.window
            )
        )
        if scope.window is None and len(raw_rows) != len(batch_op_ids & scheduled_op_ids):
            corrupt()
    else:
        assert scope.window is not None
        raw_rows = []
        for row in store.repo.task_rows_in_window(candidate_ref, scope.window, MAX_RUN_RECORD_TASKS + 1):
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
    )
    return _sort_scoped_tasks_and_unplanned(tasks, unplanned, scope)


def operation_sequence_order(row):
    """Arranged and unplanned operations share one order: sequence, then permanent operation ref."""
    return row["sequence"], row["operation_ref"]


def interval_span(intervals):
    if not intervals:
        return None
    values = intervals.values()
    return {
        "start": min(start for start, _ in values).isoformat(),
        "end": max(end for _, end in values).isoformat(),
    }


def task_span(tasks):
    return {"start": min(row["start"] for row in tasks), "end": max(row["end"] for row in tasks)} if tasks else None
