"""Exact completed cohorts and missing work from shared archived projections."""

from typing import Any, Collection, Dict, List, Mapping, Optional, Sequence, Tuple

from core.models.enums import DeliveryCompletionState, OperationRequirementRole

from .candidate_tasks import operation_sequence_order
from .preparation_projection import preparation_metrics


def _remaining_operation(row: Mapping[str, Any]) -> Dict[str, Any]:
    result = {key: value for key, value in row.items() if key != "disposition"}
    disposition = row["disposition"]
    result.update(disposition_status=disposition["status"], reasons=disposition["issues"])
    return result


def _scope_state(items, *, available):
    if not available:
        return "unavailable"
    if not items:
        return "not_applicable"
    if all(row["schedule_complete"] for row in items):
        return "complete"
    return (
        "unavailable"
        if all(row["completion_state"] == DeliveryCompletionState.UNKNOWN.value for row in items)
        else "partial"
    )


def _pending_rows(work_items: Sequence[Mapping[str, Any]], batch_refs: Collection[str]) -> List[Mapping[str, Any]]:
    """The operations of ``work_items`` in ``batch_refs`` whose work is not completed, in batch, then sequence order.

    ``work_items`` are unarranged pending operations joined to their dispositions (and, when expanding remaining
    details, their saved catalog labels), and none at all without a source to read."""
    return sorted(
        (
            row
            for row in work_items
            if row["allocation_state"] != OperationRequirementRole.COMPLETED.value and row["batch_ref"] in batch_refs
        ),
        key=lambda row: (row["batch_ref"], *operation_sequence_order(row)),
    )


#: Permanent operation refs split by allocation: ``(unplanned, deferred)``, the latter waiting for material.
_Allocation = Tuple[List[str], List[str]]
#: A listed batch's pending operations in sequence order and their permanent refs by allocation.
_ListedBatch = Tuple[List[Mapping[str, Any]], _Allocation]


def _remaining_reasons(rows):
    reasons = []
    for row in rows:
        for reason in row["disposition"]["issues"]:
            if reason not in reasons:
                reasons.append(reason)
    return reasons


def project_completion_summary(
    delivery_items: Sequence[Mapping[str, Any]],
    work_items: Sequence[Mapping[str, Any]],
    *,
    available: bool = True,
    schedulable_coverage: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Build complete cohorts and per-batch remaining metrics without operation DTOs.

    ``work_items`` are the unarranged operations' preparation rows joined to their batch, sequence and disposition
    (``preparation_summary_work_items``). They are full-admission facts, independent of resource windows and display
    pages.
    ``remaining_work`` carries the preparation metrics of every pending operation and each listed batch its own, in
    whole microseconds (``preparation_metrics``). Batch evidence that is unresolved without a known missing operation
    stays in ``unknown_batch_refs``.
    """
    by_batch = {row["batch_ref"]: row for row in delivery_items}
    complete = sorted(
        ref
        for ref, row in by_batch.items()
        if available and row["schedule_complete"] and row["delivery_source"] != "closed_out_actual"
    )
    closed_out = sorted(
        ref for ref, row in by_batch.items() if available and row["delivery_source"] == "closed_out_actual"
    )
    deferred = sorted(
        ref
        for ref, row in by_batch.items()
        if available and row["completion_state"] == DeliveryCompletionState.DEFERRED.value
    )
    ordinary = sorted(
        ref
        for ref, row in by_batch.items()
        if available and row["completion_state"] == DeliveryCompletionState.INCOMPLETE.value
    )
    unknown = sorted(
        ref
        for ref, row in by_batch.items()
        if not available or row["completion_state"] == DeliveryCompletionState.UNKNOWN.value
    )
    incomplete = sorted(set(by_batch).difference(complete, closed_out))
    # The scope-wide refs and remaining work cover every pending operation, one added to an already complete batch
    # after its arrangement included; only the incomplete batches are listed one by one. Each row is judged once.
    pending = _pending_rows(work_items, by_batch)
    scope: _Allocation = [], []
    listed: Dict[str, _ListedBatch] = {ref: ([], ([], [])) for ref in incomplete}
    for row in pending:
        side = 1 if row["allocation_state"] == "deferred" else 0
        scope[side].append(row["operation_ref"])
        if row["batch_ref"] in listed:
            members, allocation = listed[row["batch_ref"]]
            members.append(row)
            allocation[side].append(row["operation_ref"])
    unplanned_operations, deferred_operations = scope
    unplanned_operations.sort()
    deferred_operations.sort()
    batches = []
    for ref in incomplete:
        row, (members, (unplanned_refs, deferred_refs)) = by_batch[ref], listed[ref]
        unplanned_refs.sort()
        deferred_refs.sort()
        batches.append(
            {
                "batch_ref": ref,
                "completion_state": row["completion_state"] if available else DeliveryCompletionState.UNKNOWN.value,
                "issues": row["issues"],
                "unplanned_operation_refs": unplanned_refs,
                "deferred_operation_refs": deferred_refs,
                "operation_count": len(members) if available else None,
                "metrics": preparation_metrics(members, available=available),
                "reasons": _remaining_reasons(members),
            }
        )
    result = {
        "state": _scope_state(delivery_items, available=available),
        "source_available": available,
        "complete_batch_refs": complete,
        "closed_out_batch_refs": closed_out,
        "incomplete_batch_refs": incomplete,
        "ordinary_incomplete_batch_refs": ordinary,
        "deferred_batch_refs": deferred,
        "unknown_batch_refs": unknown,
        "unplanned_operation_refs": unplanned_operations,
        "deferred_operation_refs": deferred_operations,
        "remaining_batches": batches,
        "remaining_work": {"metrics": preparation_metrics(pending, available=available)},
    }
    if schedulable_coverage is not None:
        result["schedulable"] = schedulable_coverage
    return result


def attach_remaining_operations(summary, work_items):
    """Expand only requested remaining details using the same admission membership (``_pending_rows``): each of the
    summary's remaining batches lists its own pending operations in sequence order."""
    operations = {batch["batch_ref"]: [] for batch in summary["remaining_batches"]}
    for row in _pending_rows(work_items, operations):
        operations[row["batch_ref"]].append(_remaining_operation(row))
    batches = [
        {
            **{key: value for key, value in batch.items() if key not in ("operation_count", "metrics", "reasons")},
            "operations": operations[batch["batch_ref"]],
        }
        for batch in summary["remaining_batches"]
    ]
    return {**summary, "remaining_batches": batches}


def completion_groups(candidates: Sequence[Mapping[str, Any]]) -> Sequence[Dict[str, Any]]:
    """Group equal completed batch sets; arrangement equality remains separate."""
    groups = {}
    for candidate in candidates:
        refs = tuple(sorted(candidate["completion_scope"]["complete_batch_refs"]))
        if refs not in groups:
            groups[refs] = {"source_available": True, "complete_batch_refs": list(refs), "candidate_refs": []}
        groups[refs]["candidate_refs"].append(candidate["candidate_ref"])
    result = list(groups.values())
    for group in result:
        group["candidate_refs"].sort()
    result.sort(key=lambda row: (row["complete_batch_refs"], row["candidate_refs"]))
    return result
