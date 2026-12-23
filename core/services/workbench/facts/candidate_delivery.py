"""Batch delivery from validated candidate rows and immutable admission facts."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, AbstractSet, FrozenSet, Mapping, Tuple

from core.shared.local_datetime import datetime_to_us

from .delivery_projection import DeliveryBatch, DeliveryTask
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
        finish = datetime_to_us(datetime.fromisoformat(facts.execution[ref]["confirmed_finish"]))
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
        finish = datetime_to_us(intervals[task["row_ref"]][1])
        groups[facts.operation(ref)["batch_id"]].append((task, DeliveryTask(ref, finish)))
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
        batch,
        facts.admitted_batch_due(batch["batch_id"]),
        ref,
        facts.operation_refs_by_batch[batch["batch_id"]],
        tuple(task for _, task in group),
        incomplete,
        (),
        closed_out_operation_refs=closed_out_refs,
        actual_operation_refs=actual_refs,
    )


def last_operations(item, tasks):
    """The tied last operations of one batch's delivery ``item``: those of its arranged ``tasks`` (the side's task
    views of that batch, in saved order) finishing at the batch's authoritative ``planned_finish``, while its
    schedule is complete."""
    if not item["schedule_complete"] or item["planned_finish"] is None or not tasks:
        return []
    fields = (
        "row_ref",
        "operation_ref",
        "sequence",
        "piece_id",
        "process_label",
        "start",
        "end",
        "machine",
        "operator",
    )
    finish = item["planned_finish"]
    return [{key: task[key] for key in fields} for task in tasks if task["end"] == finish]
