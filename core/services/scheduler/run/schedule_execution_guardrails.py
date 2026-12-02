from __future__ import annotations

from typing import AbstractSet, Any, Dict, List, Set, cast

from core.algorithm_contracts.schedule_point_evidence import SchedulePointEvidence
from core.models.batch_operation import BatchOperation
from core.models.enums import SourceType
from core.models.operation_execution_scope import EXECUTION_STATUS_COMPLETED
from core.services.execution.ledger_reader import AdmittedExecutionProjections
from core.services.scheduler.execution.execution_fact_provider import ExecutionFact
from core.services.scheduler.execution.execution_ledger_guard import (
    ensure_ledger_execution_schedulable,
)

from .schedule_execution_resource_facts import collect_resource_execution_facts


def _build_execution_seed_result(
    *,
    fact: ExecutionFact,
    op: BatchOperation,
) -> Dict[str, Any]:
    """Build one completed operation's seed row; ``ensure_ledger_execution_schedulable`` has already admitted
    its timestamps, resources and zero-duration point-work basis."""
    op_id = fact.op_id
    actual_start_time = cast(Any, fact.actual_start_time)
    actual_end_time = cast(Any, fact.actual_end_time)
    if op.source == SourceType.EXTERNAL.value:
        machine_id, operator_id = None, None
    else:
        machine_id, operator_id = fact.actual_machine_id, fact.actual_operator_id
    result: Dict[str, Any] = {
        "op_id": op_id,
        "op_code": op.op_code,
        "batch_id": op.batch_id,
        "seq": op.seq,
        "machine_id": machine_id,
        "operator_id": operator_id,
        "start_time": actual_start_time,
        "end_time": actual_end_time,
        "source": op.source,
        "op_type_name": op.op_type_name,
        "op_type_id": op.op_type_id,
        "seed_source": "execution_fact",
        "state_revision": fact.state_revision,
    }
    if actual_end_time == actual_start_time:
        result["_point_evidence"] = SchedulePointEvidence(
            op_id=op_id,
            machine_id=cast(str, machine_id),
            operator_id=cast(str, operator_id),
            at=actual_start_time,
            setup_hours=cast(float, op.setup_hours),
            unit_hours=cast(float, op.unit_hours),
            quantity=cast(int, fact.target_quantity),
        )
    if op.source != SourceType.EXTERNAL.value:
        segments = fact.execution_resource_segments
        if segments:
            result["_resource_segments"] = segments
    return result


def _build_execution_seed_results(
    *,
    op_by_id: Dict[int, BatchOperation],
    facts: Dict[int, ExecutionFact],
    completed_op_ids: Set[int],
) -> List[Dict[str, Any]]:
    return [
        _build_execution_seed_result(
            fact=facts[op_id],
            op=op_by_id[op_id],
        )
        for op_id in sorted(completed_op_ids)
    ]


def build_execution_guardrails_from_projections(
    operations,
    *,
    prev_version,
    execution_projections: AdmittedExecutionProjections,
    facts,
    guarded_op_ids: AbstractSet[int],
):
    """Consume an explicit AJ snapshot without reloading or reaggregating reports.

    The facts cover every row of plan ``prev_version`` and are cached per version for every reader of this
    snapshot. Only ``guarded_op_ids`` (the operations that stay in or enter the new plan) must have schedulable
    ledger execution; a closed-out batch leaving the plan need not fold into one schedule seed row.
    """
    if prev_version not in facts.resource_execution:
        facts.resource_execution[prev_version] = collect_resource_execution_facts(
            prev_version=prev_version, execution_projections=execution_projections, capture=facts.capture,
            ledger=facts.ledger)
    execution_facts, execution_snapshot = facts.resource_execution[prev_version]
    return _execution_guardrail_tuple(
        operations, execution_facts, execution_snapshot, guarded_op_ids=guarded_op_ids
    )


def _execution_guardrail_tuple(operations, facts, execution_snapshot, *, guarded_op_ids):
    op_by_id: Dict[int, BatchOperation] = {op.id: op for op in operations if op.id > 0}
    guarded_facts = {op_id: facts[op_id] for op_id in guarded_op_ids if op_id in facts}
    ensure_ledger_execution_schedulable(guarded_facts)
    completed_op_ids: Set[int] = {
        op_id
        for op_id, fact in guarded_facts.items()
        if op_id in op_by_id and fact.actual_status == EXECUTION_STATUS_COMPLETED
    }
    execution_seed_results = _build_execution_seed_results(
        op_by_id=op_by_id,
        facts=facts,
        completed_op_ids=completed_op_ids,
    )
    return facts, completed_op_ids, execution_seed_results, execution_snapshot
