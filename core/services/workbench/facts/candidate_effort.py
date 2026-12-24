"""Project one candidate's saved requirement onto its workspace operations."""

from typing import Mapping, Optional, Tuple

from .operation_effort_evidence import archived_standard_effort, saved_operation_efforts
from .preparation_projection import (
    operation_allocation,
    project_operation_effort,
    resolve_external_group_label,
)


def candidate_operation_effort_projection(
    source,
    *,
    external_group_labels: Mapping[Tuple[str, str, Optional[str]], str],
):
    facts = source.facts
    runtime = saved_operation_efforts(
        source.receipt.operation_effort_for(source.candidate["candidate_ref"]),
        identities=facts.operations,
    )
    arranged = {row["operation_ref"]: row for row in source.raw_tasks}
    deferred = source.material_deferred_reasons
    all_refs = sorted(set(arranged) | set(source.disposition))
    result = {}
    for ref in all_refs:
        operation, execution = facts.operation(ref), facts.execution[ref]
        saved, task = runtime.get(ref), arranged.get(ref)
        original_source = saved["source"] if saved is not None else (task if task is not None else operation)["source"]
        standard = {
            **archived_standard_effort(operation, execution),
            "evidence_source": {"kind": "admission", "run_ref": source.run["run_ref"]},
        }
        result[ref] = project_operation_effort(
            saved,
            standard,
            allocation_state=operation_allocation(
                saved,
                arranged=task is not None,
                source=original_source,
                deferred=facts.operations[ref] in deferred,
                available=True,
            ),
            source_available=True,
            source=original_source,
            execution=execution,
            evidence_source={"kind": "run", "run_ref": source.run["run_ref"]},
            external_group_label=resolve_external_group_label(
                external_group_labels,
                batch_id=operation["batch_id"],
                group_ref=None if saved is None else saved["external_group_id"],
                piece_id=operation["piece_id"],
            ),
        )
    return result
