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


def _merged_groups(facts, op_ids, members):
    """工序编号为 ``op_ids`` 的这组工序里外协工序的外协组身份（按工序编号）。同一组工序在这份快照里只分组一次
    （``PreflightFacts.external_groups``，按排好的工序编号查），未分组时才展开 ``members``：这组工序各自的
    ``(工序编号, 来源, 批次号, 分件, 工序号)``。分组取这份快照里每道工序只核对一次的周期记录结论
    （``PreflightFacts.context_verdicts``），零件号只给外协工序从捕获的批次索引取；记录不成立的工序不进组。"""
    key = tuple(sorted(op_ids))
    groups = facts.external_groups.get(key)
    if groups is None:
        batches = facts.capture.index("Batches", "batch_id")
        groups = {}
        for op_id, source, batch_id, piece_id, seq in members:
            if source != "external":
                continue
            context, _problem = facts.context_verdicts.verdict(
                op_id, part_no=batches[batch_id]["part_no"], sequence=seq
            )
            if context is None:
                continue
            identity = merged_group_identity(
                batch_id, piece_id, merge_mode=context["merge_mode"], group_id=context["group_ref"]
            )
            if identity is not None:
                groups[op_id] = identity
        facts.external_groups[key] = groups
    return groups


def execution_groups(facts, operations):
    """工序模型 ``operations`` 的外协组身份（``_merged_groups``）。"""
    return _merged_groups(facts, (op.id for op in operations),
                          ((op.id, op.source, op.batch_id, op.piece_id, op.seq) for op in operations))


def execution_row_groups(facts, operations):
    """BatchOperations 行 ``operations`` 的外协组身份（``_merged_groups``）：预检推导合并外协周期与试调结案锚取组周期
    共用。"""
    return _merged_groups(facts, (op["id"] for op in operations),
                          ((op["id"], op["source"], op["batch_id"], op["piece_id"], op["seq"]) for op in operations))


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
    facts, operations, *, version, closed_out_batch_ids, split_batch_ids, evaluated_at
):
    """Return the frozen cycle ``(start, end)`` derived for each unreported peer of an active, non-split merged
    external group. ``closed_out_batch_ids`` and ``split_batch_ids`` are sets of batch ids.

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
    groups = execution_row_groups(facts, operations)
    excluded_batches = closed_out_batch_ids | split_batch_ids
    # 只核对未结案且未分裂的合并外协组成员，不把无关批次或已结案批次送进连续性守卫：一份成员表同时交出模型与守卫编号。
    members = {
        op["id"]: stored_batch_operation(op)
        for op in operations
        if op["id"] in groups and op["batch_id"] not in excluded_batches
    }
    if not members:
        return {}
    guardrail = build_execution_guardrails_from_projections(
        members.values(), prev_version=version, execution_projections=facts.admitted_execution(), facts=facts,
        guarded_op_ids=members.keys(), evaluated_at=evaluated_at)
    periods = merged_actual_group_intervals(groups, guardrail.execution_seed_results)
    return _cycle_spans(groups, periods, guardrail.completed_op_ids)
