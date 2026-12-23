"""Decision views admit frozen rows into the shared whole-batch delivery request (``DeliveryRequest``)."""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, AbstractSet, Any, Dict, List, NamedTuple

from core.models.enums import ScheduleBasisKind
from core.services.workbench.facts.delay_diagnosis_copy import build_non_kernel_diagnosis
from core.services.workbench.facts.delivery_projection import DeliveryBatch, DeliveryRequest, DeliveryTask
from core.shared.local_datetime import datetime_to_us

from .candidate_delivery import ClosedOutDelivery, captured_delivery_batch, captured_delivery_groups

if TYPE_CHECKING:
    from .candidate_facts import GenerationFacts


def admit_decision_delivery(
    request: DeliveryRequest,
    facts: GenerationFacts,
    tasks,
    batch_refs,
    *,
    deferred_refs: AbstractSet[str],
    incomplete_batch_ids: AbstractSet[str],
    intervals,
    closed_out: ClosedOutDelivery,
    actual_refs: AbstractSet[str],
) -> List[int]:
    """Every admitted batch under a candidate's arrangement ``tasks``, over the run archive's batches, in
    ``batch_refs`` order; ``incomplete_batch_ids`` are the batches the candidate's saved result left incomplete and
    ``closed_out`` the run's closed-out work (``closed_out_delivery``)."""
    groups = captured_delivery_groups(tasks, facts, intervals, closed_out=closed_out)
    indices = []
    for ref in batch_refs:
        key = facts.batch_id(ref)
        indices.append(
            request.batch(
                captured_delivery_batch(
                    facts,
                    facts.related("Batches", key),
                    ref,
                    groups[key],
                    incomplete=key in incomplete_batch_ids,
                    closed_out_refs=closed_out.refs,
                    actual_refs=actual_refs,
                ),
                deferred_operation_refs=deferred_refs,
            )
        )
    return indices


def admit_official_delivery(
    request: DeliveryRequest,
    facts: GenerationFacts,
    tasks,
    batch_refs,
    *,
    admitted_batch_refs: AbstractSet[str],
    intervals,
) -> List[int]:
    """Every batch of ``batch_refs`` under the admission's official plan, in ``batch_refs`` order, ``tasks`` being
    that plan's task views (``read_decision_baseline``) holding at least these batches' tasks: a batch's arranged tasks
    and its actual completion are those of its own tasks among them. A batch's scope is the baseline version's own
    (``GenerationFacts.baseline_archive``): the operations it arranged or deferred, even after the batch was deleted or
    replaced; its actual completion is the plan's execution seeds.

    Both sides of a comparison measure an admitted batch (``admitted_batch_refs``) against its one admission head, so
    a due date changed after publishing never reads as a plan difference; a batch only the version held keeps its head
    as published. An admitted batch the version never held has nothing arranged there and keeps its admission
    operations."""
    archive = facts.baseline_archive
    heads = {row["batch_ref"]: row for row in archive.batches.values()}
    scopes = archive.operation_refs_by_batch()
    deferred = frozenset(archive.deferred)
    groups, actual_refs = defaultdict(list), set()
    for task in tasks:
        finish = datetime_to_us(intervals[task["row_ref"]][1])
        groups[task["batch_ref"]].append(DeliveryTask(task["operation_ref"], finish))
        if task["basis_kind"] == ScheduleBasisKind.EXECUTION_SEED.value:
            actual_refs.add(task["operation_ref"])
    indices = []
    for ref in batch_refs:
        if ref in admitted_batch_refs:
            key = facts.batch_id(ref)
            head, due = facts.related("Batches", key), facts.admitted_batch_due(key)
            version_head = heads.get(ref)
            scope = scopes[version_head["batch_id"]] if version_head is not None else facts.operation_refs_by_batch[key]
        else:
            head = heads[ref]
            due, scope = facts.baseline_batch_due(head["batch_id"]), scopes[head["batch_id"]]
        item = DeliveryBatch(head, due, ref, scope, tuple(groups[ref]), False, (), actual_operation_refs=actual_refs)
        indices.append(request.batch(item, deferred_operation_refs=deferred))
    return indices


def admit_unbased_decision_delivery(request: DeliveryRequest, facts: GenerationFacts, batch_refs) -> List[int]:
    """Every admitted batch without an admission baseline, in ``batch_refs`` order: nothing is arranged against it. Its
    due date is the admitted head's, parsed once for this source (``GenerationFacts.admitted_batch_due``)."""
    indices = []
    for ref in batch_refs:
        key = facts.batch_id(ref)
        indices.append(
            request.unbased(
                facts.related("Batches", key), facts.admitted_batch_due(key), ref, facts.operation_refs_by_batch[key]
            )
        )
    return indices


class UnbasedDelivery(NamedTuple):
    """Every admitted batch's delivery without an admission baseline, in ``batch_refs`` order, and their whole-batch
    summary (``project_unbased_decision_delivery``)."""

    rows: List[Dict[str, Any]]
    summary: Dict[str, Any]


def project_unbased_decision_delivery(facts: GenerationFacts, batch_refs) -> UnbasedDelivery:
    """Every admitted batch's delivery without an admission baseline (``admit_unbased_decision_delivery``) and their
    summary, judged in one kernel frame."""
    request = DeliveryRequest()
    indices = admit_unbased_decision_delivery(request, facts, batch_refs)
    group = request.summary(indices)
    projected = request.project()
    rows = []
    for idx in indices:
        row = projected.row(idx)
        row["delay_diagnosis"] = build_non_kernel_diagnosis(row, basis="run_admission")
        rows.append(row)
    return UnbasedDelivery(rows, projected.summary(group))
