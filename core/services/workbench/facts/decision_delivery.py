"""Decision views supply frozen rows to the shared whole-batch delivery rule."""

from __future__ import annotations

from typing import TYPE_CHECKING, AbstractSet

from core.services.workbench.facts.delivery_projection import project_delivery_batch, project_unbased_delivery_batch

from .candidate_delivery import captured_delivery_batch, captured_delivery_groups

if TYPE_CHECKING:
    from .candidate_facts import GenerationFacts


def project_decision_delivery(facts: GenerationFacts, tasks, batch_refs, *, deferred_ids, candidate=None,
                              intervals, closed_out_ids: AbstractSet[int] = frozenset(),
                              actual_ids: AbstractSet[int]):
    """Every admitted batch's delivery under the arrangement ``tasks``."""
    groups = captured_delivery_groups(tasks, facts, intervals, closed_out_ids=closed_out_ids)
    incomplete = set(candidate["artifact"]["metrics"]["completion"]["incomplete_batch_ids"]) if candidate is not None else set()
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
                incomplete=key in incomplete,
                closed_out_ids=closed_out_ids,
                actual_ids=actual_ids,
            ),
            deferred_operation_ids=deferred_ids, scope_issues=()))
    return result


def project_unbased_decision_delivery(facts: GenerationFacts, batch_refs):
    """Every admitted batch's delivery without an admission baseline: nothing is arranged against it."""
    result = []
    for ref in batch_refs:
        key = facts.batch_id(ref)
        result.append(project_unbased_delivery_batch(facts.related("Batches", key), ref, facts.operation_ids_by_batch[key]))
    return result
