"""Batch delivery from validated candidate rows and immutable admission facts."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import TYPE_CHECKING, AbstractSet, FrozenSet

from .delivery_projection import DeliveryBatch, DeliveryTask, delivery_summary, project_delivery_batch
from .plan_closeout import is_valid_completed_execution
from .preflight_dependencies import material_deferred_ids

if TYPE_CHECKING:
    from .candidate_facts import GenerationFacts


def captured_delivery_groups(
    tasks, facts: GenerationFacts, intervals, *, closed_out_ids: AbstractSet[int]
):
    """Each saved task under its archived batch, paired with its delivery task; closed-out operations that exited the
    candidate's schedule contribute their confirmed finish to whole-batch delivery completion."""
    groups = defaultdict(list)
    scheduled_op_ids = set() if closed_out_ids else None
    for task in tasks:
        operation = facts.operation(task["operation_ref"])
        if scheduled_op_ids is not None:
            scheduled_op_ids.add(operation["id"])
        groups[operation["batch_id"]].append((task, DeliveryTask(operation["id"], intervals[task["row_ref"]][1])))
    if scheduled_op_ids is not None:
        for op_id in sorted(closed_out_ids):
            if op_id in scheduled_op_ids:
                continue
            ref = facts.operation_refs[op_id]
            finish = datetime.fromisoformat(facts.execution[ref]["confirmed_finish"])
            operation = facts.tables["BatchOperations"][op_id]
            groups[operation["batch_id"]].append((None, DeliveryTask(op_id, finish)))
    return groups


def captured_actual_operation_ids(facts: GenerationFacts) -> FrozenSet[int]:
    return frozenset(
        facts.operations[ref]
        for ref, record in facts.execution.items()
        if is_valid_completed_execution(record)
    )


def captured_delivery_batch(
    facts: GenerationFacts,
    batch,
    ref,
    group,
    *,
    incomplete,
    closed_out_ids: AbstractSet[int],
    actual_ids: AbstractSet[int],
) -> DeliveryBatch:
    # 受理只放行已有工序的批次（``run_input_rows`` 的 route_missing），每个归档批次都有工序。
    return DeliveryBatch(
        batch, ref, facts.operation_ids_by_batch[batch["batch_id"]],
        tuple(task for _, task in group), incomplete, (),
        closed_out_operation_ids=closed_out_ids,
        actual_operation_ids=actual_ids,
    )


def _selected_keys(settings, facts: GenerationFacts, by_batch, visible, unplanned, scope):
    """The archived batches a delivery view covers. Every requested ref is an archived batch's: the admitted input's
    (``AdmissionBaseline``), the scope's (one of the candidate's batches, ``scope_workspace_tasks``), or a task's or
    unplanned operation's, whose labels come from the archive."""
    batch_ref, range_start = scope.batch_ref, scope.range_start
    if batch_ref:
        requested = [batch_ref]
    elif range_start:
        requested = [row["batch_ref"] for row in visible + unplanned]
    else:
        requested = settings["batch_refs"]
    keys = set(by_batch) if batch_ref is None and range_start is None else set()
    keys.update(facts.batch_id(ref) for ref in requested)
    return sorted(keys)


def _last_operations(item, tasks):
    if not item["schedule_complete"] or item["planned_finish"] is None or not tasks:
        return []
    fields = ("row_ref", "operation_ref", "sequence", "piece_id", "process_label",
              "start", "end", "machine", "operator")
    finish = max(task["end"] for task in tasks)
    return [{key: task[key] for key in fields} for task in tasks
            if task["end"] == finish]


def _items(
    keys,
    candidate,
    facts: GenerationFacts,
    groups,
    deferred,
    *,
    closed_out_ids: AbstractSet[int],
    actual_ids: AbstractSet[int],
):
    """Each batch's delivery with its tied last operations."""
    incomplete = set(candidate["artifact"]["metrics"]["completion"]["incomplete_batch_ids"])
    result = []
    for key in keys:
        batch, ref = facts.related("Batches", key), facts.entity_ref("batch", key)
        item = project_delivery_batch(
            captured_delivery_batch(
                facts,
                batch,
                ref,
                groups[key],
                incomplete=key in incomplete,
                closed_out_ids=closed_out_ids,
                actual_ids=actual_ids,
            ),
            deferred_operation_ids=deferred, scope_issues=(),
        )
        item["last_operations"] = _last_operations(item, [task for task, _ in groups[key] if task is not None])
        result.append(item)
    return result


def project_delivery_detail(tasks, deliveries):
    """Each saved batch delivery of ``deliveries`` paired with every tied last operation of its batch among the
    candidate's projected ``tasks``, which carry their batch's permanent ref."""
    tasks_by_batch = {row["batch_ref"]: [] for row in deliveries}
    for task in tasks:
        if task["batch_ref"] in tasks_by_batch:
            tasks_by_batch[task["batch_ref"]].append(task)
    return [{**row, "last_operations": _last_operations(row, tasks_by_batch[row["batch_ref"]])} for row in deliveries]


def candidate_delivery_risks(candidate, facts: GenerationFacts, tasks, disposition, scope, settings, visible, unplanned, *,
                             intervals, closed_out_ids: AbstractSet[int]):
    """Select by display scope, but calculate every selected batch in full."""
    groups = captured_delivery_groups(tasks, facts, intervals, closed_out_ids=closed_out_ids)
    actual_ids = captured_actual_operation_ids(facts)
    items = _items(_selected_keys(settings, facts, groups, visible, unplanned, scope), candidate, facts, groups,
                   material_deferred_ids(disposition.values(), settings),
                   closed_out_ids=closed_out_ids, actual_ids=actual_ids)
    summary = delivery_summary(items)
    has_closed_out = summary["closed_out_batch_count"] > 0
    has_completed_actual = summary["completed_actual_batch_count"] > 0
    if has_closed_out and has_completed_actual:
        actual_basis = "closed_out_and_completed_batches"
    elif has_closed_out:
        actual_basis = "closed_out_batches"
    elif has_completed_actual:
        actual_basis = "completed_actual_batches"
    else:
        actual_basis = "not_evaluated"
    return {"candidate_ref": candidate["candidate_ref"], "scope": scope.scope(),
            "state": "available", "items": items, "items_complete": True, "batch_count": len(items), "issues": [],
            "summary": summary,
            "basis": {"kind": "planned_delivery", "metadata_basis": "captured_at_run_admission",
                      "operation_scope": "captured_batch_operations", "completion_scope": "full_candidate",
                      "time_basis": "factory_local", "due_boundary": "next_day_exclusive",
                      "actual_completion": actual_basis, "actual_delivery": actual_basis,
                      "root_causes": "not_evaluated"}}
