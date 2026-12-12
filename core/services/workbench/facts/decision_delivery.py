"""Decision views supply frozen rows to the shared whole-batch delivery rule."""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, AbstractSet

from core.models.batch import parse_stored_due_date
from core.models.enums import ScheduleBasisKind
from core.services.workbench.facts.delivery_projection import (
    DeliveryBatch,
    DeliveryTask,
    project_delivery_batch,
    project_unbased_delivery_batch,
)

from .candidate_delivery import ClosedOutDelivery, captured_delivery_batch, captured_delivery_groups

if TYPE_CHECKING:
    from .candidate_facts import GenerationFacts


def project_decision_delivery(facts: GenerationFacts, tasks, batch_refs, *, deferred_refs: AbstractSet[str],
                              incomplete_batch_ids: AbstractSet[str], intervals, closed_out: ClosedOutDelivery,
                              actual_refs: AbstractSet[str]):
    """Every admitted batch's delivery under a candidate's arrangement ``tasks``, over the run archive's batches;
    ``incomplete_batch_ids`` are the batches the candidate's saved result left incomplete and ``closed_out`` the run's
    closed-out work (``closed_out_delivery``)."""
    groups = captured_delivery_groups(tasks, facts, intervals, closed_out=closed_out)
    result = []
    for ref in batch_refs:
        key = facts.batch_id(ref)
        batch = facts.related("Batches", key)
        result.append(project_delivery_batch(
            captured_delivery_batch(
                facts,
                batch,
                ref,
                groups[key],
                incomplete=key in incomplete_batch_ids,
                closed_out_refs=closed_out.refs,
                actual_refs=actual_refs,
            ),
            deferred_operation_refs=deferred_refs))
    return result


def project_official_delivery(facts: GenerationFacts, tasks, batch_refs, *, admitted_batch_refs: AbstractSet[str],
                              intervals):
    """Every batch of ``batch_refs`` under the admission's official plan, ``tasks`` being that plan's task views
    (``read_decision_baseline``). A batch's scope is the baseline version's own (``GenerationFacts.baseline_archive``):
    the operations it arranged or deferred, even after the batch was deleted or replaced; its actual completion is
    the plan's execution seeds.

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
        groups[task["batch_ref"]].append(DeliveryTask(task["operation_ref"], intervals[task["row_ref"]][1]))
        if task["basis_kind"] == ScheduleBasisKind.EXECUTION_SEED.value:
            actual_refs.add(task["operation_ref"])
    result = []
    for ref in batch_refs:
        if ref in admitted_batch_refs:
            key = facts.batch_id(ref)
            head, due = facts.related("Batches", key), facts.admitted_batch_due(key)
            version_head = heads.get(ref)
            scope = scopes[version_head["batch_id"]] if version_head is not None else facts.operation_refs_by_batch[key]
        else:
            head = heads[ref]
            due, scope = parse_stored_due_date(head["due_date"]), scopes[head["batch_id"]]
        item = DeliveryBatch(head, due, ref, scope, tuple(groups[ref]), False, (), actual_operation_refs=actual_refs)
        result.append(project_delivery_batch(item, deferred_operation_refs=deferred))
    return result


def project_unbased_decision_delivery(facts: GenerationFacts, batch_refs):
    """Every admitted batch's delivery without an admission baseline: nothing is arranged against it. Its due date is
    the admitted head's, parsed once for this source (``GenerationFacts.admitted_batch_due``)."""
    result = []
    for ref in batch_refs:
        key = facts.batch_id(ref)
        result.append(project_unbased_delivery_batch(facts.related("Batches", key), facts.admitted_batch_due(key), ref,
                                                     facts.operation_refs_by_batch[key]))
    return result
