"""Batch delivery from validated candidate rows and immutable admission facts."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, AbstractSet, FrozenSet, Mapping, Tuple

from .delivery_projection import DeliveryBatch, DeliveryTask, delivery_summary, project_delivery_batch
from .plan_closeout import is_valid_completed_execution

if TYPE_CHECKING:
    from .candidate_facts import GenerationFacts


@dataclass(frozen=True)
class ClosedOutDelivery:
    """A run's closed-out operations (``refs``) and their confirmed finishes under their archived batches: the same for
    every candidate of the run, so a decision read model builds them once for all its candidates."""

    refs: FrozenSet[str]
    tasks_by_batch: Mapping[str, Tuple[DeliveryTask, ...]]


def closed_out_delivery(facts: GenerationFacts, refs: AbstractSet[str]) -> ClosedOutDelivery:
    grouped = defaultdict(list)
    for ref in sorted(refs):
        finish = datetime.fromisoformat(facts.execution[ref]["confirmed_finish"])
        grouped[facts.operation(ref)["batch_id"]].append(DeliveryTask(ref, finish))
    return ClosedOutDelivery(frozenset(refs), {batch_id: tuple(items) for batch_id, items in grouped.items()})


def captured_delivery_groups(tasks, facts: GenerationFacts, intervals, *, closed_out: ClosedOutDelivery):
    """Each saved task under its archived batch, paired with its delivery task; closed-out operations contribute their
    confirmed finish to whole-batch delivery completion. They are never among ``tasks``: admission protects a closed-out
    batch's operations out of the scheduled scope (``PreparedBusinessInput.allowed_op_ids``), and candidate validation
    rejects any result outside it."""
    groups = defaultdict(list)
    for task in tasks:
        ref = task["operation_ref"]
        groups[facts.operation(ref)["batch_id"]].append((task, DeliveryTask(ref, intervals[task["row_ref"]][1])))
    for batch_id, finished in closed_out.tasks_by_batch.items():
        groups[batch_id].extend((None, item) for item in finished)
    return groups


def captured_actual_operation_refs(facts: GenerationFacts) -> FrozenSet[str]:
    return frozenset(ref for ref, record in facts.execution.items() if is_valid_completed_execution(record))


def captured_delivery_batch(
    facts: GenerationFacts,
    batch,
    ref,
    group,
    *,
    incomplete,
    closed_out_refs: AbstractSet[str],
    actual_refs: AbstractSet[str],
) -> DeliveryBatch:
    # 受理只放行已有工序的批次（``run_input_rows`` 的 route_missing），每个归档批次都有工序。
    return DeliveryBatch(
        batch, facts.admitted_batch_due(batch["batch_id"]), ref, facts.operation_refs_by_batch[batch["batch_id"]],
        tuple(task for _, task in group), incomplete, (),
        closed_out_operation_refs=closed_out_refs,
        actual_operation_refs=actual_refs,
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


def last_operations(item, tasks):
    """The tied last operations of one batch's delivery ``item``: those of its arranged ``tasks`` (the side's task
    views of that batch, in saved order) finishing at the batch's latest end, while its schedule is complete."""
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
    deferred: AbstractSet[str],
    *,
    closed_out_refs: AbstractSet[str],
    actual_refs: AbstractSet[str],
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
                closed_out_refs=closed_out_refs,
                actual_refs=actual_refs,
            ),
            deferred_operation_refs=deferred,
        )
        item["last_operations"] = last_operations(item, [task for task, _ in groups[key] if task is not None])
        result.append(item)
    return result


def candidate_delivery_risks(candidate, facts: GenerationFacts, tasks, scope, settings, visible, unplanned, *,
                             intervals, closed_out_ids: AbstractSet[int], deferred_reasons: Mapping[int, str]):
    """Select by display scope (``settings`` names the admitted batches), but calculate every selected batch in full.
    ``closed_out_ids`` are the run's closed-out operation ids (``SavedRun.closed_out_op_ids``), ``deferred_reasons``
    its material-deferred operations by op id (``CandidateReadSource.material_deferred_reasons``)."""
    refs = facts.operation_refs
    closed_out = closed_out_delivery(facts, frozenset(refs[op_id] for op_id in closed_out_ids))
    groups = captured_delivery_groups(tasks, facts, intervals, closed_out=closed_out)
    deferred = frozenset(refs[op_id] for op_id in deferred_reasons)
    items = _items(_selected_keys(settings, facts, groups, visible, unplanned, scope), candidate, facts, groups,
                   deferred, closed_out_refs=closed_out.refs, actual_refs=captured_actual_operation_refs(facts))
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
