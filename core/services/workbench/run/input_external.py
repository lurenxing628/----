"""Bind scheduling to the batch contexts used by preflight and batch detail."""

from typing import Any, Dict, Mapping

from core.services.scheduler.run.schedule_execution_guardrails import build_execution_guardrails_from_projections
from core.services.scheduler.run.schedule_input_seed_metadata import (
    merged_actual_group_intervals,
    merged_group_identity,
)
from core.services.workbench.facts.run_input_rows import fail
from core.services.workbench.facts.stored_algo_inputs import stored_batch_operation


def verified_external_contexts(checks, batches, operations) -> Dict[int, Mapping[str, Any]]:
    """本次排产外协工序的冻结周期记录，按工序编号交给排产输入构建；核对不过即拒绝这次排产。

    ``checks`` 是这份快照的 ``PreflightChecks``：每道工序的核对结论在那里只算一次（``PreflightChecks.external_context``），
    同一快照的排产检查已核对过的工序直接拿它交出的冻结记录。"""
    verified = {}
    for op in operations:
        if op.source != "external":
            continue
        context, problem = checks.external_context(op.id, part_no=batches[op.batch_id].part_no, sequence=op.seq,
                                                   supplier_id=op.supplier_id, batch_id=op.batch_id,
                                                   piece_id=op.piece_id)
        if context is None:
            fail("external_context_invalid", problem, op_id=op.id)
        verified[op.id] = context
    return verified


def _merged_groups(context_verdicts, part_nos, operations):
    groups = {}
    for op_id, source, batch_id, piece_id, seq in operations:
        if source != "external":
            continue
        context, _problem = context_verdicts.verdict(op_id, part_no=part_nos[batch_id], sequence=seq)
        if context is None:
            continue
        identity = merged_group_identity(
            batch_id, piece_id, merge_mode=context["merge_mode"], group_id=context["group_ref"]
        )
        if identity is not None:
            groups[op_id] = identity
    return groups


def execution_groups(facts, batches, operations):
    """这些工序的外协组身份（按工序编号），取这份快照里每道工序只核对一次的周期记录结论
    （``PreflightFacts.context_verdicts``）；记录不成立的工序不进组。"""
    key = tuple(sorted(op.id for op in operations))
    groups = facts.external_groups.get(key)
    if groups is None:
        part_nos = {batch_id: batch.part_no for batch_id, batch in batches.items()}
        groups = facts.external_groups[key] = _merged_groups(
            facts.context_verdicts,
            part_nos,
            ((op.id, op.source, op.batch_id, op.piece_id, op.seq) for op in operations),
        )
    return groups


def cycle_wire(span):
    """一个固定外协周期 ``(开始, 结束)`` 在工序处置里的存储形状。"""
    return {"start": span[0].isoformat(), "end": span[1].isoformat()}


def _cycle_spans(groups, periods, actual_ids):
    return {op_id: periods[group] for op_id, group in groups.items() if op_id not in actual_ids and group in periods}


def external_execution_cycles(groups, actual_group_intervals, actual_ids):
    """Use proven actual periods with valid immutable batch/group/piece bindings."""
    spans = _cycle_spans(groups, actual_group_intervals, actual_ids)
    return {op_id: cycle_wire(span) for op_id, span in spans.items()}


def preflight_external_cycles(
    facts, batches, operations, *, version, closed_out_batch_ids, split_batch_ids
):
    """Return the frozen cycle ``(start, end)`` derived for each unreported peer of an active, non-split merged
    external group.

    ``version`` is the current official plan the preflight read; the preflight has already projected its closeout
    closure, which holds every operation that plan schedules.
    分裂合并外协组已由 ``plan_closeout.official_scope`` 统一检出并阻断，这里只为未结案且未分裂的组推导固定周期；
    同组未报工成员按不重排时段保留的安排是否与实际周期一致，由 preflight_held 按排产同一保留范围核对。
    """
    contexts = facts.external_contexts
    operation_refs = facts.operation_refs
    if not any(
        op["source"] == "external"
        and op["id"] in contexts
        and contexts[op["id"]]["merge_mode"] == "merged"
        and facts.execution_projections[operation_refs[op["id"]]].first_actual_start
        for op in operations
    ):
        return {}
    key = tuple(sorted(op["id"] for op in operations))
    groups = facts.external_groups.get(key)
    if groups is None:
        part_nos = {batch["batch_id"]: batch["part_no"] for batch in batches}
        groups = facts.external_groups[key] = _merged_groups(
            facts.context_verdicts,
            part_nos,
            ((op["id"], op["source"], op["batch_id"], op["piece_id"], op["seq"]) for op in operations),
        )
    excluded_batches = set(closed_out_batch_ids) | set(split_batch_ids)
    group_models = [
        stored_batch_operation(op)
        for op in operations
        if op["id"] in groups and op["batch_id"] not in excluded_batches
    ]
    if not group_models:
        return {}
    # 只核对未结案且未分裂的合并外协组成员，不把无关批次或已结案批次送进连续性守卫。
    _, completed, seeds, _ = build_execution_guardrails_from_projections(
        group_models, prev_version=version, execution_projections=facts.admitted_execution(), facts=facts,
        guarded_op_ids={op.id for op in group_models})
    periods = merged_actual_group_intervals(groups, seeds)
    return _cycle_spans(groups, periods, completed)
