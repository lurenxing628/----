"""候选方案的整体规则：保持原安排的种子原样保留、新安排落在排产日期范围内、整条工艺链闭合（``check_candidate_payload``，
正式采用在内核帧准入之后核）；零时长行的零工时依据（``point_basis``，候选发布与正式采用共用）；以及两种确定性业务拒绝的
唯一构造：零行候选（``empty_candidate_rejection``，主因与部分排出共用唯一分类源 ``summarize_unscheduled_reasons``）与前道
受同批固定后道阻断（``predecessor_blocked_by_fixed_successor``）。构造只返回拒绝，由调用方 ``raise``。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import AbstractSet, Any, Dict, List, Mapping, NamedTuple, Sequence, Tuple, cast

from core.models.batch_operation import BatchOperation
from core.models.enums import ScheduleBasisKind
from core.models.schedule_arrangement import SchedulePointEvidence
from core.models.scheduler_public_errors import (
    CALENDAR_NO_WORKING_TIME,
    CALENDAR_NO_WORKING_TIME_CAUSE,
    CALENDAR_NO_WORKING_TIME_CHECK_ITEMS,
    FIXED_SUCCESSOR_DEADLINE_EXCEEDED,
    SCHEDULE_WINDOW_EXCEEDED,
    public_safe_identifier,
    public_safe_label,
    summarize_unscheduled_reasons,
)
from core.models.workbench_preflight import issue
from core.models.workbench_run_compute import CandidateRunInputError, fail
from core.services.workbench.facts.zero_duration import PointEventError, point_work_quantity, require_point_work

from .fixed_topology import topology_bounds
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


def check_candidate_payload(business, payload):
    """An admitted candidate payload's checks after formal adoption's kernel frame admission: protected seeds kept, new
    arrangements inside the window and a whole chain."""
    by_id = {row.op_id: row for row in payload.schedule_rows}
    seeds = {row["op_id"]: row for row in business.seeds.seed_results}
    for op_id, seed in seeds.items():
        row = by_id.get(op_id)
        if row is None or (row.start_time, row.end_time, row.machine_id, row.operator_id, row.source) != (
            seed["start_time"],
            seed["end_time"],
            seed["machine_id"],
            seed["operator_id"],
            seed["source"],
        ):
            fail(
                "protected_seed_changed",
                "这次排产改动或漏掉了要保持原安排的工序，结果没有保存。请重新做排产检查后再排。",
                op_id=op_id,
            )
    end = datetime.combine(business.end_date + timedelta(days=1), datetime.min.time())
    for row in by_id.values():
        seed = seeds.get(row.op_id)
        if seed is None:
            if row.start_time < business.start or row.start_time >= end or row.end_time > end:
                fail(
                    "candidate_outside_window",
                    "这次排产把工序排到了选定的日期范围之外，结果没有保存。请放宽排产起止日期后重试。",
                    op_id=row.op_id,
                )
        # 合并外协组实绩周期优先于钉死与沿用原计划：组成员的保留原安排在种子准备时已核过与组实绩周期一致
        # （``with_merged_actual_group_seeds``），按组实绩成立，不受起日限制（与预检 ``RetainedSeedCheck`` 同一口径）。
        elif (
            seed["seed_source"] in ("batch_pinned", "baseline_fill")
            and row.start_time < business.start
            and business.basis_kind_by_op_id[row.op_id] != ScheduleBasisKind.GROUP_ACTUAL_DERIVED.value
        ):
            fail(
                "candidate_outside_window",
                "保留的原安排尚未报工且原开工早于本次排产起日，结果没有保存。请先补齐现场报工、调整排产起日或解除钉死后重试。",
                op_id=row.op_id,
            )
    _validate_chain(business, by_id)


def fixed_successor_desc(basis: str, start: datetime) -> str:
    """固定后道按其保留依据 ``basis`` 从 ``start`` 开工的说明（``predecessor_blocked_by_fixed_successor`` 的报文用）。"""
    start_text = start.isoformat(sep=" ")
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
    raise ValueError(f"固定后道的保留依据不在受控值域内：{basis!r}")


def _validate_chain(business, by_id):
    execution_facts = business.execution_guard.execution_facts
    groups = business.topology.group_by_op_id
    nodes = []
    for item in business.dispositions:
        row = by_id.get(item["op_id"])
        if row is None:
            continue
        fact = execution_facts.get(row.op_id)
        bounds = topology_bounds(
            first_actual_start=None if fact is None else fact.first_actual_start,
            interval=(row.start_time, row.end_time),
        )
        nodes.append(
            PredecessorNode(
                key=item["operation_ref"],
                op_id=row.op_id,
                predecessor_keys=item["predecessor_refs"],
                start=cast(datetime, bounds.start),
                finish=cast(datetime, bounds.finish),
                cycle_token=(row.start_time, row.end_time),
                merged_group_key=groups.get(row.op_id),
            )
        )
    violation = next(iter_predecessor_violations(nodes), None)
    if violation is not None:
        if violation.kind == "predecessor_missing":
            scheduled_refs = {node.key for node in nodes}
            item_by_ref = {item["operation_ref"]: item for item in business.dispositions}
            item_by_op = {item["op_id"]: item for item in business.dispositions}
            succ_item = item_by_op[violation.op_id]
            missing_pred_ref = next(ref for ref in succ_item["predecessor_refs"] if ref not in scheduled_refs)
            pred_op_id = item_by_ref[missing_pred_ref]["op_id"]
            if pred_op_id in business.allowed_op_ids:
                bound = business.fixed_bounds.earliest_successor_by_op.get(pred_op_id)
                if bound is not None:
                    op_by_id = {op.id: op for op in business.operations}
                    raise predecessor_blocked_by_fixed_successor(
                        op_by_id[pred_op_id],
                        op_by_id[bound.op_id],
                        successor_basis=bound.basis,
                        successor_start=bound.start,
                    )
        code, message = _CHAIN_FAILURES[violation.kind]
        fail(code, message, op_id=violation.op_id)


def predecessor_blocked_by_fixed_successor(
    pred: BatchOperation,
    succ: BatchOperation,
    *,
    successor_basis: str,
    successor_start: datetime,
) -> CandidateRunInputError:
    """在待排范围内的前道 ``pred`` 受同批固定后道 ``succ``（按 ``successor_basis`` 保留、从 ``successor_start`` 开工）的
    时间上限所限未能排入时的确定性业务拒绝，只构造不抛。"""
    code = "candidate_predecessor_blocked_by_fixed_successor"
    message = (
        f"批次 {pred.batch_id} 第 {pred.seq} 道（{pred.op_type_name}）在本次待排范围内，"
        f"但受同批固定后道第 {succ.seq} 道（{succ.op_type_name}，{fixed_successor_desc(successor_basis, successor_start)}）"
        "的时间上限及班表、停机或资源限制影响未能排入，"
        "结果没有保存。请到现场记录补录前道实际报工、更正或撤销误登记的后道报工，或调整排产开始日期/保留约束。"
    )
    return CandidateRunInputError(
        code,
        message,
        issues=[issue(code, message, op_id=pred.id, batch_id=pred.batch_id, successor_op_id=succ.id)],
    )


class PointBasis(NamedTuple):
    """零时长行的 Python 零工时依据（``point_basis``）：它的点见证，以及它是否原样重放本工序已完工的实绩（是则成立，
    否则还要按真实班次证这一时刻）。"""

    evidence: SchedulePointEvidence
    replays_actual: bool


def point_basis(business, row, operations, dispositions) -> PointBasis:
    """零时长行 ``row`` 的零工时依据，候选发布与正式采用共用：外协不能是点，只有本序执行目标上换型与单件工时都为零的
    自制工序才是（否则 ``PointEventError``）。``operations`` / ``dispositions`` 是这次输入按工序编号建的索引。"""
    op = operations[row.op_id]
    # 排产输入为每道工序恰好分类一行处置（classify_rows），找得到工序就找得到处置。
    disposition = dispositions[row.op_id]
    if op.source != "internal":
        raise PointEventError("point_source_unproven", "只有自制工序才能是零工时工序。")
    quantity = point_work_quantity(op.piece_id, business.batches[op.batch_id].quantity, disposition["execution"])
    require_point_work(op.setup_us, op.unit_us, quantity)
    evidence = SchedulePointEvidence(row.op_id, row.machine_id, row.operator_id, row.start_time)
    guard = business.execution_guard
    if row.op_id not in guard.execution_completed_op_ids:
        return PointBasis(evidence, False)
    fact = guard.execution_facts[row.op_id]
    return PointBasis(
        evidence,
        (row.start_time, row.end_time, row.machine_id, row.operator_id)
        == (fact.actual_start_time, fact.actual_end_time, fact.actual_machine_id, fact.actual_operator_id),
    )


def empty_candidate_rejection(business, *, failure_details) -> CandidateRunInputError:
    """零行候选统一确定性业务拒绝，只构造不抛：复用共享跳过硬因诊断与唯一未排主因分类源。"""
    hard_reason_by_op = diagnose_skipped_window_hard_reasons(business)
    code, message = no_actionable_schedule_rejection(
        operations=business.operations,
        missing_internal_resources=business.missing_internal_resources,
        failure_details=failure_details,
        dispositions=business.dispositions,
        missing_resource_policy=business.settings["missing_resource_policy"],
        closed_out_op_ids=business.closed_out_op_ids,
        hard_reason_by_op=hard_reason_by_op,
        group_by_op_id=business.topology.group_by_op_id,
    )
    return CandidateRunInputError(code, message, issues=[issue(code, message)])


def _missing_internal_resource_text(
    operations: Sequence[BatchOperation],
    missing_resources: Mapping[int, Tuple[str, ...]],
) -> str:
    """缺设备/人员的自制工序按批次、工序号排序，最多列出 10 条，其余只报条数；没有缺的返回空串。``missing_resources``
    是这次排产按保留预设记下的每道自制参排工序所缺的资源名（``run_input_rows._mutable_scope``）。"""
    matching = sorted(
        (op for op in operations if op.id in missing_resources), key=lambda op: (op.batch_id, op.seq, op.id)
    )
    if not matching:
        return ""
    messages: List[str] = []
    for op in matching[:10]:
        label_parts = [public_safe_identifier(op.batch_id), f"工序{op.seq}", public_safe_label(op.op_type_name)]
        label = " / ".join([part for part in label_parts if part])
        messages.append(f"{label} 缺{'、'.join(missing_resources[op.id])}")
    suffix = f"；还有 {len(matching) - 10} 条未展示" if len(matching) > 10 else ""
    return "；".join(messages) + suffix


def no_actionable_schedule_rejection(
    *,
    operations: Sequence[BatchOperation],
    missing_internal_resources: Mapping[int, Tuple[str, ...]],
    failure_details: Sequence[Dict[str, Any]],
    dispositions: Sequence[Mapping[str, Any]],
    missing_resource_policy: str,
    closed_out_op_ids: AbstractSet[int],
    hard_reason_by_op: Mapping[int, str],
    group_by_op_id: Mapping[int, Any],
) -> Tuple[str, str]:
    """合法求解完毕但当前窗口/固定约束下 0 条工序可发布时的确定性业务拒绝归因（与 partial 共用唯一分类源）。"""
    summary = summarize_unscheduled_reasons(
        failure_details,
        dispositions,
        missing_resource_policy=missing_resource_policy,
        scheduled_op_ids=frozenset(),
        closed_out_op_ids=closed_out_op_ids,
        hard_reason_by_op=hard_reason_by_op,
        group_by_op_id=group_by_op_id,
    )
    if summary["has_window_truncation"]:
        return (
            SCHEDULE_WINDOW_EXCEEDED,
            "本次排产在当前排产日期范围内未能排入任何工序，系统没有写入新排产。请延长排产结束日期后重试。",
        )
    codes = {item["code"] for item in summary["items"]}
    if FIXED_SUCCESSOR_DEADLINE_EXCEEDED in codes:
        return (
            FIXED_SUCCESSOR_DEADLINE_EXCEEDED,
            "本次排产受同批固定后道工序开工时间限制，未能排入任何工序，系统没有写入新排产。"
            "请到现场核对报工或调整排产开始日期、保留约束后重试。",
        )
    if CALENDAR_NO_WORKING_TIME in codes:
        return (
            CALENDAR_NO_WORKING_TIME,
            f"本次排产所选工序在{CALENDAR_NO_WORKING_TIME_CAUSE}，未能排入任何工序，系统没有写入新排产。"
            f"请核对{CALENDAR_NO_WORKING_TIME_CHECK_ITEMS}后重试。",
        )
    missing_text = _missing_internal_resource_text(operations, missing_internal_resources)
    if missing_text:
        return (
            "no_actionable_schedule_rows",
            f"本次排产没有生成可保存结果，存在自制工序缺设备/人员：{missing_text}。请先到批次工序补充页补齐后重试。",
        )
    return (
        "no_actionable_schedule_rows",
        "本次排产没有生成可保存的结果，系统没有写入新排产。请检查排产日期范围、批次可排工序以及设备和人员是否已补齐。",
    )
