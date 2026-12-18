"""台账执行守卫：上一版在用底盘的执行事实按守卫规则划成完工、续占、暂停与执行种子；排产输入准备整体准入，试调逐道
划分。"""

from __future__ import annotations

from datetime import datetime
from typing import AbstractSet, Any, Dict, List, NamedTuple, Set, Tuple, cast

from core.models.batch_operation import BatchOperation
from core.services.execution.ledger_reader import AdmittedExecutionProjections
from core.services.scheduler.execution.execution_fact_provider import ExecutionFact, execution_facts_for_plan_rows
from core.services.scheduler.execution.execution_ledger_guard import (
    ensure_ledger_execution_schedulable,
    ledger_execution_blocked,
)


def _build_execution_seed_result(
    *,
    fact: ExecutionFact,
    op: BatchOperation,
) -> Dict[str, Any]:
    """Build one completed operation's seed row; its fact carries no execution protection reason
    (``_execution_seeds``), so its timestamps and resources (none for an external one, ``_actual_resources``) are
    admitted."""
    op_id = fact.op_id
    actual_start_time = cast(Any, fact.actual_start_time)
    actual_end_time = cast(Any, fact.actual_end_time)
    return {
        "op_id": op_id,
        "machine_id": fact.actual_machine_id,
        "operator_id": fact.actual_operator_id,
        "start_time": actual_start_time,
        "end_time": actual_end_time,
        "source": op.source,
        "seed_source": "execution_fact",
    }


def _build_continuation_seed_result(
    *,
    fact: ExecutionFact,
    op: BatchOperation,
) -> Dict[str, Any]:
    """Build one WIP continuation operation's seed row: its span is the tail ``[tail_start, eta]``."""
    tail_start = cast(datetime, fact.continuation_tail_start)
    eta = cast(datetime, fact.continuation_eta)
    return {
        "op_id": fact.op_id,
        "machine_id": cast(str, fact.actual_machine_id),
        "operator_id": cast(str, fact.actual_operator_id),
        "start_time": tail_start,
        "end_time": eta,
        "source": op.source,
        "seed_source": "wip_continuation",
    }


def _execution_seeds(
    operations,
    guarded_facts: Dict[int, ExecutionFact],
) -> Tuple[Set[int], Set[int], Set[int], List[Dict[str, Any]]]:
    """Split guarded operations of ``operations`` into completed, continuation, paused sets and seed rows. A fact with
    an execution protection reason has no disposition (``ledger_fact_changes``), so it lands in none of them."""
    op_by_id: Dict[int, BatchOperation] = {op.id: op for op in operations}
    completed_op_ids: Set[int] = set()
    continuation_op_ids: Set[int] = set()
    paused_op_ids: Set[int] = set()
    seed_results: List[Dict[str, Any]] = []
    for op_id in sorted(guarded_facts):
        if op_id not in op_by_id:
            continue
        fact = guarded_facts[op_id]
        if fact.disposition_kind == "completed":
            completed_op_ids.add(op_id)
            seed_results.append(_build_execution_seed_result(fact=fact, op=op_by_id[op_id]))
        elif fact.disposition_kind == "continuation":
            continuation_op_ids.add(op_id)
            seed_results.append(_build_continuation_seed_result(fact=fact, op=op_by_id[op_id]))
        elif fact.disposition_kind == "paused":
            paused_op_ids.add(op_id)
    return completed_op_ids, continuation_op_ids, paused_op_ids, seed_results


class ExecutionGuardrailTriage(NamedTuple):
    """One guarded set's ledger execution split per operation (``inspect_execution_guardrails_from_projections``).

    ``execution_facts`` holds the guarded subset (``guarded_op_ids``); ``chassis_execution_facts`` exposes the full
    active chassis's ``ExecutionFact`` map (history segments, continuation tail & resources, pause release time,
    blockers) so trial callers can consume outside chassis dispositions directly.
    """

    seed_results: List[Dict[str, Any]]
    blocked_op_ids: Tuple[int, ...]
    execution_facts: Dict[int, ExecutionFact]
    chassis_execution_facts: Dict[int, ExecutionFact]


class ExecutionGuardrailResult(NamedTuple):
    """Guarded execution facts and disposition partitions for one run preparation."""

    execution_facts: Dict[int, ExecutionFact]
    completed_op_ids: Set[int]
    continuation_op_ids: Set[int]
    paused_op_ids: Set[int]
    execution_seed_results: List[Dict[str, Any]]


def _guarded_execution(
    *,
    prev_version,
    execution_projections: AdmittedExecutionProjections,
    facts,
    guarded_op_ids: AbstractSet[int],
    evaluated_at: datetime,
):
    """(the execution facts of plan ``prev_version``'s active chassis, the facts of ``guarded_op_ids``)."""
    cache_key = (prev_version, evaluated_at)
    if cache_key not in facts.resource_execution:
        capture = facts.capture
        chassis_facts = execution_facts_for_plan_rows(
            facts.ledger,
            capture.active_chassis_scope(prev_version).plan_rows,
            operations=capture.index("BatchOperations", "id"),
            execution_projections=execution_projections,
            evaluated_at=evaluated_at,
        )
        facts.resource_execution[cache_key] = chassis_facts
    execution_facts = facts.resource_execution[cache_key]
    guarded = {op_id: execution_facts[op_id] for op_id in guarded_op_ids if op_id in execution_facts}
    return execution_facts, guarded


def inspect_execution_guardrails_from_projections(
    operations,
    *,
    prev_version,
    execution_projections: AdmittedExecutionProjections,
    facts,
    guarded_op_ids: AbstractSet[int],
    evaluated_at: datetime,
) -> ExecutionGuardrailTriage:
    """Split ``guarded_op_ids`` per operation by the same rules ``build_execution_guardrails_from_projections``
    admits a replan by, without rejecting the whole set when one operation cannot be carried over."""
    all_facts, guarded = _guarded_execution(
        prev_version=prev_version,
        execution_projections=execution_projections,
        facts=facts,
        guarded_op_ids=guarded_op_ids,
        evaluated_at=evaluated_at,
    )
    _, _, _, seed_results = _execution_seeds(operations, guarded)
    blocked = tuple(
        op_id
        for op_id, fact in sorted(guarded.items())
        if ledger_execution_blocked(fact)
    )
    return ExecutionGuardrailTriage(seed_results, blocked, guarded, all_facts)


def build_execution_guardrails_from_projections(
    operations,
    *,
    prev_version,
    execution_projections: AdmittedExecutionProjections,
    facts,
    guarded_op_ids: AbstractSet[int],
    merged_external_op_ids: AbstractSet[int],
    evaluated_at: datetime,
) -> ExecutionGuardrailResult:
    """Consume an explicit AJ snapshot without reloading or reaggregating reports. ``merged_external_op_ids`` are the
    merged external group members among ``operations`` (``input_external.execution_groups``): a blocked one is
    reported as its group's reconciliation, the same code the preflight gives it."""
    execution_facts, guarded = _guarded_execution(
        prev_version=prev_version,
        execution_projections=execution_projections,
        facts=facts,
        guarded_op_ids=guarded_op_ids,
        evaluated_at=evaluated_at,
    )
    ensure_ledger_execution_schedulable(guarded, merged_external_op_ids=merged_external_op_ids)
    completed_op_ids, continuation_op_ids, paused_op_ids, execution_seed_results = _execution_seeds(
        operations, guarded
    )
    return ExecutionGuardrailResult(
        execution_facts=execution_facts,
        completed_op_ids=completed_op_ids,
        continuation_op_ids=continuation_op_ids,
        paused_op_ids=paused_op_ids,
        execution_seed_results=execution_seed_results,
    )
