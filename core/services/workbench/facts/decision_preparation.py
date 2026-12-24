"""Pure admission and official work projections shared by saved models and details."""

from typing import Any

from .candidate_tasks import operation_labels
from .operation_effort_evidence import archived_standard_effort
from .preparation_projection import (
    operation_allocation,
    project_operation_effort,
    resolve_external_group_label,
)


def admission_standard_efforts(facts, operation_refs):
    """Each admitted operation's archived work standard (``archived_standard_effort``), derived once for every reader of
    it: the run's operation catalog and its admission evidence (``admission_operation_standards``)."""
    return {ref: archived_standard_effort(facts.operation(ref), facts.execution[ref]) for ref in operation_refs}


def admission_operation_standards(standard_efforts, run_ref):
    """``standard_efforts`` (``admission_standard_efforts``) as the admission evidence of ``run_ref``."""
    return {
        ref: {**effort, "evidence_source": {"kind": "admission", "run_ref": run_ref}}
        for ref, effort in standard_efforts.items()
    }


def project_decision_preparation_row(
    facts,
    operation_ref,
    task,
    operation_efforts,
    *,
    run_ref,
    available,
    deferred_refs,
    official,
    standards: Any,
    external_group_labels,
    closed_out: bool = False,
):
    """Project one operation's actual allocation from its one arranged task (or None), keeping official and admission
    evidence distinct. The official plan recorded a runtime requirement only for the operations it arranged with one,
    and froze a work standard for every operation it arranged or deferred (``read_decision_baseline``), whose source
    is the operation's there; an operation it names that was deleted before the admission has no execution at
    admission."""
    if official is not None:
        original = official["operation_efforts"].get(operation_ref)
        runtime, evidence_source = (
            (original["effort"], original["evidence_source"]) if original is not None else (None, None)
        )
        saved_standard = official["operation_standards"].get(operation_ref)
        standard = (
            {
                **archived_standard_effort(saved_standard["operation"], saved_standard["execution"]),
                "evidence_source": saved_standard["evidence_source"],
            }
            if saved_standard is not None
            else None
        )
        original_source = (
            runtime["source"]
            if runtime is not None
            else saved_standard["operation"]["source"]
            if saved_standard is not None
            else None
        )
        execution = facts.execution.get(operation_ref)
        external_group_label = (
            None
            if original is None or external_group_labels is None
            else resolve_external_group_label(
                external_group_labels,
                batch_id=original["batch_id"],
                group_ref=original["effort"]["external_group_id"],
                piece_id=original["piece_id"],
            )
        )
    else:
        runtime = operation_efforts.get(operation_ref)
        standard = standards[operation_ref]
        evidence_source = {"kind": "run", "run_ref": run_ref}
        op = facts.operation(operation_ref)
        original_source = runtime["source"] if runtime is not None else op["source"]
        execution = facts.execution[operation_ref]
        external_group_label = (
            None
            if external_group_labels is None
            else resolve_external_group_label(
                external_group_labels,
                batch_id=op["batch_id"],
                group_ref=None if runtime is None else runtime["external_group_id"],
                piece_id=op["piece_id"],
            )
        )
    row = project_operation_effort(
        runtime,
        standard,
        allocation_state=operation_allocation(
            runtime,
            arranged=task is not None,
            source=original_source,
            deferred=operation_ref in deferred_refs,
            available=available,
            closed_out=closed_out,
        ),
        source_available=available,
        source=original_source,
        execution=execution,
        evidence_source=evidence_source,
        external_group_label=external_group_label,
    )
    row.update(operation_ref=operation_ref, arranged=task is not None)
    return row


def project_decision_preparation_rows(
    facts,
    operation_refs,
    operation_efforts,
    arrangements,
    *,
    run_ref,
    available,
    deferred_refs,
    official=None,
    standards=None,
    closed_out_refs=(),
):
    """The common per-operation rows of ``operation_refs`` on one side, whose full-admission summary a caller that
    needs one takes over them (``preparation_summary``); ``arrangements`` maps each operation to its one arranged task
    (``decision_read_models.by_operation``)."""
    refs, deferred, closed_out = list(operation_refs), set(deferred_refs), set(closed_out_refs)
    if standards is None and official is None:
        standards = admission_operation_standards(admission_standard_efforts(facts, refs), run_ref)
    return [
        project_decision_preparation_row(
            facts,
            ref,
            arrangements.get(ref),
            operation_efforts,
            run_ref=run_ref,
            available=available,
            deferred_refs=deferred,
            official=official,
            standards=standards,
            external_group_labels=None,
            closed_out=ref in closed_out,
        )
        for ref in refs
    ]


def preparation_summary_work_items(facts, rows, disposition, *, available=True):
    """Join unarranged preparation rows to only the summary fields (batch, sequence, disposition) without building labels."""
    if not available:
        return []
    result = []
    for row in rows:
        if row["arranged"]:
            continue
        ref = row["operation_ref"]
        op = facts.operation(ref)
        result.append(
            {
                **row,
                "batch_ref": facts.entity_ref("batch", op["batch_id"]),
                "sequence": op["seq"],
                "disposition": disposition[ref],
            }
        )
    return result


def preparation_work_items(facts, rows, disposition, *, available=True, batch_refs):
    """Join pending unarranged rows in ``batch_refs`` to their full archived labels and reasons."""
    if not available:
        return []
    result = []
    for row in rows:
        if row["arranged"] or row["allocation_state"] == "completed":
            continue
        ref = row["operation_ref"]
        op = facts.operation(ref)
        if facts.entity_ref("batch", op["batch_id"]) not in batch_refs:
            continue
        identity = operation_labels(facts, ref, operation=op)[0]
        result.append({**identity, **row, "disposition": disposition[ref]})
    return result
