"""Validate every real candidate, including original seeds and chain closure."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import cast

from core.algorithm_contracts.fixed_topology import topology_bounds
from core.models.workbench_run_compute import CandidateRunInputError
from core.services.scheduler.run.schedule_payload_contract import build_validated_schedule_payload
from core.services.scheduler.run.schedule_persistence_errors import no_actionable_schedule_rejection
from core.services.workbench.facts.run_input_rows import fail
from core.services.workbench.facts.zero_duration import candidate_point_validator

from .preflight_capacity import diagnose_skipped_window_hard_reasons
from .schedule_row_constraints import PredecessorNode, iter_predecessor_violations

_CHAIN_FAILURES = {
    "predecessor_missing": (
        "candidate_predecessor_missing",
        "这次排产漏掉了前道工序，只排了后道，结果没有保存。请把整条工序链一起选上再排。",
    ),
    "merged_group_split": (
        "candidate_merged_group_split",
        "合并送出的外协工序被排到了不同时段，结果没有保存。请改成分别送出，或者联系维护人员。",
    ),
    "precedence_violation": (
        "candidate_precedence_violation",
        "这次排产让后道工序比前道还早开工，结果没有保存。请刷新重试；仍不行请联系维护人员。",
    ),
}


def prepare_candidate_validation_context(schedule_input):
    return {
        "point_validator": candidate_point_validator(schedule_input),
        "seeds": {row["op_id"]: row for row in schedule_input.seeds.seed_results},
        "end": datetime.combine(schedule_input.end_date + timedelta(days=1), datetime.min.time()),
        "algo_by_id": {op.id: op for op in schedule_input.algo_ops},
    }


def reject_empty_candidate(schedule_input, *, failure_details):
    """零行候选统一确定性业务拒绝：复用共享跳过硬因诊断与唯一未排主因分类源。"""
    hard_reason_by_op = diagnose_skipped_window_hard_reasons(
        settings=schedule_input.settings,
        facts=schedule_input.facts,
        batches=schedule_input.batches,
        operations=schedule_input.operations,
        dispositions=schedule_input.dispositions,
        topology=schedule_input.topology,
        seed_results=schedule_input.seeds.seed_results,
        unproven_machines=schedule_input.execution_guard.unproven_machine_ids,
        unproven_operators=schedule_input.execution_guard.unproven_operator_ids,
        start=schedule_input.start,
        end_date=schedule_input.end_date,
        fixed_bounds=schedule_input.fixed_bounds,
    )
    code, message, detail_issues = no_actionable_schedule_rejection(
        operations=schedule_input.operations,
        missing_internal_resource_op_ids=schedule_input.missing_internal_resource_op_ids,
        failure_details=failure_details,
        dispositions=schedule_input.dispositions,
        missing_resource_policy=schedule_input.settings["missing_resource_policy"],
        closed_out_op_ids=schedule_input.closed_out_op_ids,
        hard_reason_by_op=hard_reason_by_op,
        group_by_op_id=schedule_input.topology.group_by_op_id,
    )
    raise CandidateRunInputError(code, message, issues=detail_issues)


def validate_candidate(schedule_input, results, *, failure_details, context):
    payload = build_validated_schedule_payload(
        results,
        allowed_op_ids=schedule_input.allowed_op_ids,
        point_validator=context["point_validator"],
        operation_sources=schedule_input.operation_sources,
    )
    by_id = {row.op_id: row for row in payload.schedule_rows}
    seeds = context["seeds"]
    for op_id, seed in seeds.items():
        row = by_id.get(op_id)
        if row is None or (row.start_time, row.end_time, row.machine_id, row.operator_id, row.source) != (
            seed["start_time"],
            seed["end_time"],
            seed["machine_id"],
            seed["operator_id"],
            seed["source"],
        ):
            fail("protected_seed_changed", "这次排产改动或漏掉了要保持原安排的工序，结果没有保存。请重新做排产检查后再排。", op_id=op_id)
    if not payload.schedule_rows:
        reject_empty_candidate(schedule_input, failure_details=failure_details)
    end = context["end"]
    for row in by_id.values():
        seed = seeds.get(row.op_id)
        if seed is None:
            if row.start_time < schedule_input.start or row.start_time >= end or row.end_time > end:
                fail("candidate_outside_window", "这次排产把工序排到了选定的日期范围之外，结果没有保存。请放宽排产起止日期后重试。", op_id=row.op_id)
        elif seed["seed_source"] in ("batch_pinned", "baseline_fill") and row.start_time < schedule_input.start:
            fail(
                "candidate_outside_window",
                "保留的原安排尚未报工且原开工早于本次排产起日，结果没有保存。请先补齐现场报工、调整排产起日或解除钉死后重试。",
                op_id=row.op_id,
            )
    _validate_chain(schedule_input, by_id, context["algo_by_id"])
    return payload


def _fixed_successor_desc(basis: str, start_text: str) -> str:
    if basis == "actual":
        return f"已在 {start_text} 实际开工"
    if basis == "batch_pinned":
        return f"因所在批次已钉死保持从 {start_text} 开工"
    if basis == "freeze_window":
        return f"因不重排时段保持从 {start_text} 开工"
    if basis == "baseline_fill":
        return f"因沿用原计划保持从 {start_text} 开工"
    if basis == "merged_execution_group":
        return f"合并外协组已固定从 {start_text} 开始"
    return f"固定在 {start_text} 开工"


def _validate_chain(schedule_input, by_id, algo_by_id):
    execution_facts = schedule_input.execution_guard.execution_facts
    nodes = []
    for item in schedule_input.dispositions:
        row = by_id.get(item["op_id"])
        if row is None:
            continue
        algo = algo_by_id[row.op_id]
        merged_key = (
            (algo.batch_id, algo.ext_group_id, algo.piece_id)
            if algo.source == "external"
            and algo.ext_merge_mode == "merged"
            and algo.ext_group_id is not None
            else None
        )
        fact = execution_facts.get(row.op_id)
        bounds = topology_bounds(
            first_actual_start=None if fact is None else fact.first_actual_start,
            interval=(row.start_time, row.end_time),
            finish_basis=(
                fact.disposition_kind
                if fact is not None and fact.disposition_kind is not None
                else "planned"
            ),
        )
        nodes.append(
            PredecessorNode(
                key=item["operation_ref"],
                op_id=row.op_id,
                predecessor_keys=item["predecessor_refs"],
                start=cast(datetime, bounds.start),
                finish=cast(datetime, bounds.finish),
                cycle_token=(row.start_time, row.end_time),
                merged_group_key=merged_key,
            )
        )
    violation = next(iter_predecessor_violations(nodes), None)
    if violation is not None:
        if violation.kind == "predecessor_missing":
            scheduled_refs = {node.key for node in nodes}
            item_by_ref = {item["operation_ref"]: item for item in schedule_input.dispositions}
            item_by_op = {item["op_id"]: item for item in schedule_input.dispositions}
            succ_item = item_by_op[violation.op_id]
            missing_pred_ref = next(ref for ref in succ_item["predecessor_refs"] if ref not in scheduled_refs)
            pred_op_id = item_by_ref[missing_pred_ref]["op_id"]
            if pred_op_id in schedule_input.allowed_op_ids:
                bound = schedule_input.fixed_bounds.earliest_successor_by_op.get(pred_op_id)
                if bound is not None:
                    op_by_id = {op.id: op for op in schedule_input.operations}
                    pred_op = op_by_id[pred_op_id]
                    succ_op = op_by_id[bound.op_id]
                    desc = _fixed_successor_desc(bound.basis, bound.start.isoformat(sep=" "))
                    fail(
                        "candidate_predecessor_blocked_by_fixed_successor",
                        f"批次 {pred_op.batch_id} 第 {pred_op.seq} 道（{pred_op.op_type_name}）在本次待排范围内，"
                        f"但受同批固定后道第 {succ_op.seq} 道（{succ_op.op_type_name}，{desc}）的时间上限及班表、停机或资源限制影响未能排入，"
                        "结果没有保存。请到现场记录补录前道实际报工、更正或撤销误登记的后道报工，或调整排产开始日期/保留约束。",
                        op_id=pred_op_id,
                        batch_id=pred_op.batch_id,
                        successor_op_id=succ_op.id,
                    )
        code, message = _CHAIN_FAILURES[violation.kind]
        fail(code, message, op_id=violation.op_id)
