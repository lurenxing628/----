"""一张有效卡发布成候选：按本卡业务准备核验安排，并用 Go 卡头的精确标量与资源事实组装存储工件。

工件键表见 ``facts/candidate_artifact``。展示数只由精确整数换算一次：评分分量走 ``objective.score_display_values``，
资源指标与利用率走 ``resource_metrics``（分母与定义域即原 ``evaluation.ScheduleMetrics``）。失败明细按原解码与求解前日历
隔离写出的结构还原，未排原因与失败提示照旧读它们。
"""

from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from core.models.duration import HOUR_US
from core.models.enums import ObjectiveScope, SortStrategy, YesNo
from core.models.objective import OBJECTIVE_SPECS, score_display_values
from core.models.schedule_arrangement import (
    ValidatedSchedulePayload,
    ValidatedScheduleRow,
    arrangement_row,
    build_validated_schedule_payload,
)
from core.models.scheduler_public_errors import (
    FIXED_SUCCESSOR_DEADLINE_EXCEEDED,
    SCHEDULE_WINDOW_EXCEEDED,
    failure_minute_label,
)
from core.models.workbench_run_compute import ComputedCandidate
from core.models.workbench_run_effort import OperationEffort
from core.models.workbench_terms import STRATEGY_ROLE_LABELS
from core.services.workbench.facts.candidate_artifact import scoring_scope_record, validated_payload_record
from core.services.workbench.run.candidate_payload_checks import point_basis

from .solve_outcome_types import SolveCard, SolveMetrics, SolvePlan, SolveResourceFacts

#: 窗口越界失败码：明细带工序自制外协来源（``source``）、截止标签与预计完工，公开文案按它们区分对象与截止。
_BOUNDED_FAILURES = frozenset((SCHEDULE_WINDOW_EXCEEDED, FIXED_SUCCESSOR_DEADLINE_EXCEEDED))
_PARTIAL_LABEL = "算法选中的部分结果"


def representative_label(representatives: Sequence[str]) -> str:
    """无底盘业务代表候选的名称：它代表的各方向候选名，一个方向都不代表时是部分结果。"""
    return " · ".join(OBJECTIVE_SPECS[name].candidate_label for name in representatives) or _PARTIAL_LABEL


def card_label(role: Optional[str], representatives: Sequence[str]) -> str:
    return representative_label(representatives) if role is None else STRATEGY_ROLE_LABELS[role]


def exact_components(metrics: SolveMetrics) -> Dict[str, int]:
    """评分分量的精确整数（时长与拖期是微秒），按评分指标键取。"""
    return {
        "failed_ops": metrics.failed_ops,
        "overdue_count": metrics.overdue_count,
        "total_tardiness_hours": metrics.total_tardiness_us,
        "weighted_tardiness_hours": metrics.weighted_tardiness_us,
        "makespan_hours": metrics.makespan_us,
        "changeover_count": metrics.changeover_count,
    }


def resource_metrics(resources: SolveResourceFacts) -> Dict[str, Any]:
    """7 项内部资源事实的展示指标：利用率只在自制实际跨度为正时有定义，设备平均利用率 = 设备总忙时 / (用到设备数 × 自制
    实际跨度)，人员平均利用率 = 人员有效占用忙时 / (用到人员看机容量总和 × 自制实际跨度)，没有用到资源或未定义时是 0.0。"""
    span = resources.makespan_internal_us
    defined = span > 0

    def average(busy_us: int, used: int) -> float:
        return busy_us / (used * span) if defined and used else 0.0

    return {
        "machine_used_count": resources.machine_used_count,
        "operator_used_count": resources.operator_used_count,
        "machine_busy_hours_total": resources.machine_busy_us_total / HOUR_US,
        "operator_busy_hours_total": resources.operator_busy_us_total / HOUR_US,
        "machine_util_avg": average(resources.machine_busy_us_total, resources.machine_used_count),
        "operator_util_avg": average(
            resources.operator_effective_busy_us_total, resources.operator_used_capacity_total
        ),
        "util_defined": defined,
    }


def failure_details(card: SolveCard, *, business, card_business) -> List[Dict[str, Any]]:
    """本卡的失败明细：解码失败按记账序在前，求解前日历隔离在后；两类都没有时是空表。窗口越界码另带工序来源与截止标签：
    超出排产结束日期的截止是结束日，受固定后道所限的截止是本卡固定边界里可达异组后道的最早开工（到分钟）。"""
    if not card.failures and not card.pre_exclusions:
        return []
    ops = {op.id: op for op in business.operations}
    contexts = business.external_contexts

    def identity(op_id: int, code: str) -> Dict[str, Any]:
        op = ops[op_id]
        return {"op_id": op_id, "op_code": op.op_code, "batch_id": op.batch_id, "code": code}

    details = []
    for failure in card.failures:
        op, detail = ops[failure.op_id], identity(failure.op_id, failure.code)
        if failure.source_op_id is not None:
            detail["failed_op_code"] = ops[failure.source_op_id].op_code
        if failure.code in _BOUNDED_FAILURES:
            detail["source"] = op.source
            if failure.code == FIXED_SUCCESSOR_DEADLINE_EXCEEDED:
                group = card_business.topology.group_by_op_id.get(failure.op_id)
                detail["deadline"] = failure_minute_label(
                    card_business.fixed_bounds.fixed_window(failure.op_id, group=group)[1]
                )
            else:
                detail["deadline"] = business.end_date.isoformat()
            if failure.estimated_end is not None:
                detail["estimated_end_time"] = failure_minute_label(failure.estimated_end)
            if op.source == "external":
                context = contexts[op.id]
                detail.update(ext_merge_mode=context["merge_mode"], ext_group_id=context["group_ref"])
        details.append(detail)
    for item in card.pre_exclusions:
        op, detail = ops[item.op_id], identity(item.op_id, item.code)
        if item.code in _BOUNDED_FAILURES:
            detail["source"] = op.source
            if op.source == "external" and contexts[op.id]["merge_mode"] == "merged":
                detail.update(ext_merge_mode="merged", ext_group_id=contexts[op.id]["group_ref"])
        if item.root_op_id is not None:
            detail["failed_op_code"] = ops[item.root_op_id].op_code
        if item.deadline is not None:
            detail["deadline"] = failure_minute_label(item.deadline)
        if item.estimated_end is not None:
            detail["estimated_end_time"] = failure_minute_label(item.estimated_end)
        details.append(detail)
    return details


def _payload(plan: SolvePlan, card_business):
    """本卡已核验的安排（标准序：本卡固定安排按工序序在前，求解新排的按派工序在后）与各行的保留种子来源。零时长行的点见证
    取发布与正式采用共用的点依据（内核已证零工时与开工时刻）。"""
    seeds = card_business.seeds.seed_results
    operations = {op.id: op for op in card_business.operations}
    dispositions = {item["op_id"]: item for item in card_business.dispositions}
    rows = [arrangement_row(seed) for seed in seeds]
    rows += [
        ValidatedScheduleRow(
            op_id=row.op_id,
            machine_id=row.machine_id,
            operator_id=row.operator_id,
            start_time=row.start,
            end_time=row.end,
            source=operations[row.op_id].source,
        )
        for row in plan.results
    ]
    payload = build_validated_schedule_payload(
        rows,
        operation_sources=card_business.operation_sources,
        allowed_op_ids=card_business.allowed_op_ids,
        point_validator=lambda row: point_basis(card_business, row, operations, dispositions).evidence,
    )
    return payload, {seed["op_id"]: seed["seed_source"] for seed in seeds}


def _complete_batches(business, scheduled: Set[int], details: Sequence[Dict[str, Any]]) -> Set[str]:
    """本卡完工的批次：求解批次里有期望工序、期望工序都已安排且没有失败证据的批次（期望工序是待排与种子，含求解前隔离）。"""
    expected: Dict[str, Set[int]] = {}
    for op in business.seeds.to_schedule:
        expected.setdefault(op.batch_id, set()).add(op.id)
    batch_of = {op.id: op.batch_id for op in business.operations}
    for seed in business.seeds.seed_results:
        expected.setdefault(batch_of[seed["op_id"]], set()).add(seed["op_id"])
    evidence = {detail["batch_id"] for detail in details}
    return {
        bid
        for bid in business.batches
        if bid not in business.closed_out_batch_ids
        and expected.get(bid)
        and expected[bid] <= scheduled
        and bid not in evidence
    }


def _used_params(plan: SolvePlan, config) -> Dict[str, Any]:
    origin = plan.origin
    record: Dict[str, Any] = (
        {"priority_weight": config.priority_weight, "due_weight": config.due_weight}
        if origin.strategy == SortStrategy.WEIGHTED.value
        else {}
    )
    record.update(
        dispatch_mode=origin.dispatch_mode,
        dispatch_rule=origin.dispatch_rule,
        auto_assign_enabled=YesNo.YES.value if config.auto_assign_enabled else YesNo.NO.value,
    )
    return record


def card_candidate(
    card: SolveCard,
    plan: SolvePlan,
    *,
    key: str,
    sequence: int,
    representatives: Sequence[str],
    business,
    card_business,
    operation_efforts: Tuple[OperationEffort, ...],
    reused: Optional[ComputedCandidate],
) -> ComputedCandidate:
    """有效卡 ``card``（安排 ``plan``）在本卡业务准备 ``card_business`` 上发布成的候选；``representatives`` 是它赢下的
    方向（目标序），``operation_efforts`` 是本卡的工时账（``ResultEfforts.for_fills``）。"""
    config = business.config
    primary, targets = config.objective, OBJECTIVE_SPECS[config.objective].target_objectives
    if reused is None:
        payload, seed_sources = _payload(plan, card_business)
        results = [{"op_id": row.op_id, "seed_source": seed_sources.get(row.op_id)} for row in payload.schedule_rows]
    else:
        # 内核明确复用源卡的安排。行已冻结，每张卡仍独立持有可变容器和种子来源记录。
        source = reused.payload
        payload = ValidatedSchedulePayload(source.schedule_rows.copy(), source.scheduled_op_ids.copy())
        results = [row.copy() for row in reused.artifact["results"]]
    scheduled = payload.scheduled_op_ids
    details = failure_details(card, business=business, card_business=card_business)
    metrics = plan.metrics
    complete = _complete_batches(business, scheduled, details)
    known = metrics.objective_scope != ObjectiveScope.UNKNOWN.value
    scope = scoring_scope_record(
        {
            "objective_scope": metrics.objective_scope,
            "components_known": known,
            "is_complete": metrics.objective_scope == ObjectiveScope.ALL.value,
        },
        scheduled=scheduled,
        complete=complete,
    )
    exact = exact_components(metrics)
    shown = dict(zip(exact, score_display_values(tuple(exact), tuple(exact.values()))))
    evaluations = {}
    for target in targets:
        order = ["failed_ops", *OBJECTIVE_SPECS[target].metric_keys]
        score = [shown[name] for name in order] if known else [shown["failed_ops"]] + [None] * (len(order) - 1)
        evaluations[target] = {"field_order": order, "score": score, "scoring_scope": scope}
    used_params = _used_params(plan, config)
    label = card_label(card.role, representatives)
    artifact = {
        "label": label,
        "used_params": used_params,
        "algo_mode": config.algo_mode,
        "objective_name": primary,
        "search_depth_tier": config.search_depth_tier,
        "dispatch_mode": plan.origin.dispatch_mode,
        "representative_objectives": list(representatives),
        "evaluations": evaluations,
        "origin": plan.origin._asdict(),
        "first_found_seq": plan.first_found_seq,
        "sort_strategy": plan.origin.strategy,
        "target_objectives": list(targets),
        "summary": {
            "success": metrics.failed_ops == 0,
            "total_ops": len(scheduled) + metrics.failed_ops,
            "scheduled_ops": len(scheduled),
            "failed_ops": metrics.failed_ops,
            "failure_details": details,
        },
        "metrics": {
            "overdue_count": metrics.overdue_count,
            "total_tardiness_hours": shown["total_tardiness_hours"],
            "weighted_tardiness_hours": shown["weighted_tardiness_hours"],
            "makespan_hours": shown["makespan_hours"],
            "changeover_count": metrics.changeover_count,
            **resource_metrics(plan.resources),
            "completion": {
                "incomplete_batch_ids": sorted(
                    bid for bid in business.batches if bid not in business.closed_out_batch_ids and bid not in complete
                )
            },
        },
        "results": results,
        "validated_payload": validated_payload_record(scheduled),
    }
    return ComputedCandidate(key, sequence, card.role, label, artifact, payload, card_business, operation_efforts)
