from __future__ import annotations

from typing import AbstractSet, Any, Dict, List, Mapping, Sequence, Set, Tuple

from core.algorithm_contracts.material_release import (
    FIXED_SUCCESSOR_DEADLINE_EXCEEDED,
    SCHEDULE_WINDOW_EXCEEDED,
)
from core.models.batch_operation import BatchOperation
from core.models.scheduler_public_errors import (
    CALENDAR_NO_WORKING_TIME,
    CALENDAR_NO_WORKING_TIME_CAUSE,
    CALENDAR_NO_WORKING_TIME_CHECK_ITEMS,
    public_error_from_structured_failure,
    public_safe_identifier,
    public_safe_label,
    summarize_unscheduled_reasons,
)
from core.services.scheduler.run.auto_assign_resource_errors import is_auto_assign_resource_failure


def _missing_resource_fields(op: BatchOperation) -> List[str]:
    # 与缺资源集合同一口径（workbench/run/input._missing_internal_resources）：资源为 None 即缺。
    missing: List[str] = []
    if op.machine_id is None:
        missing.append("设备")
    if op.operator_id is None:
        missing.append("人员")
    return missing


def _missing_internal_resource_sample(op: BatchOperation) -> Dict[str, Any]:
    return {
        "op_id": op.id,
        "batch_id": public_safe_identifier(op.batch_id),
        "op_code": public_safe_identifier(op.op_code),
        "seq": op.seq,
        "op_type_name": public_safe_label(op.op_type_name),
        "missing_fields": _missing_resource_fields(op),
    }


def missing_internal_resource_samples(
    operations: List[BatchOperation],
    missing_internal_resource_op_ids: Set[int],
) -> List[Dict[str, Any]]:
    # 工序来自排产输入构造时已严格校验的 BatchOperation（workbench/facts/run_input_rows.operation_model），
    # 缺资源 id 集合也由这些工序 id 派生，这里直接使用。
    if not missing_internal_resource_op_ids:
        return []
    matching = [op for op in operations if op.id in missing_internal_resource_op_ids]
    matching.sort(key=lambda op: (op.batch_id, op.seq, op.id))
    return [_missing_internal_resource_sample(op) for op in matching]


def _format_missing_internal_resource_sample(samples: List[Dict[str, Any]]) -> str:
    messages: List[str] = []
    for item in samples[:10]:
        label_parts = [
            item["batch_id"],
            f"工序{item['seq']}",
            item["op_type_name"],
        ]
        label = " / ".join([part for part in label_parts if part])
        missing_text = "、".join(item["missing_fields"])
        messages.append(f"{label} 缺{missing_text}")
    return "；".join(messages)


def no_actionable_schedule_rejection(
    *,
    operations: List[BatchOperation],
    missing_internal_resource_op_ids: Set[int],
    failure_details: Sequence[Dict[str, Any]],
    dispositions: Sequence[Mapping[str, Any]],
    missing_resource_policy: str,
    closed_out_op_ids: AbstractSet[int],
    hard_reason_by_op: Mapping[int, str],
    group_by_op_id: Mapping[int, Any],
) -> Tuple[str, str, List[Dict[str, Any]]]:
    """合法求解完毕但当前窗口/固定约束下 0 条工序可发布时的确定性业务拒绝归因（与 partial 共用唯一分类源）。"""
    first_auto_err = next((d for d in failure_details if is_auto_assign_resource_failure(d)), None)
    if first_auto_err is not None:
        public_root_error_message = public_error_from_structured_failure(first_auto_err)["message"]
        message = f"本次排产没有生成可保存结果，{public_root_error_message.rstrip('。')}。"
        return "no_actionable_schedule_rows", message, [{"code": "no_actionable_schedule_rows", "message": message}]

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
        message = "本次排产在当前排产日期范围内未能排入任何工序，系统没有写入新排产。请延长排产结束日期后重试。"
        return SCHEDULE_WINDOW_EXCEEDED, message, [{"code": SCHEDULE_WINDOW_EXCEEDED, "message": message}]
    if any(item["code"] == FIXED_SUCCESSOR_DEADLINE_EXCEEDED for item in summary["items"]):
        message = (
            "本次排产受同批固定后道工序开工时间限制，未能排入任何工序，系统没有写入新排产。"
            "请到现场核对报工或调整排产开始日期、保留约束后重试。"
        )
        return (
            FIXED_SUCCESSOR_DEADLINE_EXCEEDED,
            message,
            [{"code": FIXED_SUCCESSOR_DEADLINE_EXCEEDED, "message": message}],
        )
    if any(item["code"] == CALENDAR_NO_WORKING_TIME for item in summary["items"]):
        message = (
            f"本次排产所选工序在{CALENDAR_NO_WORKING_TIME_CAUSE}，未能排入任何工序，系统没有写入新排产。"
            f"请核对{CALENDAR_NO_WORKING_TIME_CHECK_ITEMS}后重试。"
        )
        return (
            CALENDAR_NO_WORKING_TIME,
            message,
            [{"code": CALENDAR_NO_WORKING_TIME, "message": message}],
        )

    missing_samples = missing_internal_resource_samples(operations, missing_internal_resource_op_ids)
    if missing_samples:
        total = len(missing_samples)
        sample_text = _format_missing_internal_resource_sample(missing_samples)
        suffix = f"；还有 {total - 10} 条未展示" if total > 10 else ""
        message = (
            f"本次排产没有生成可保存结果，存在自制工序缺设备/人员："
            f"{sample_text}{suffix}。请先到批次工序补充页补齐后重试。"
        )
        return "no_actionable_schedule_rows", message, [{"code": "no_actionable_schedule_rows", "message": message}]

    message = "本次排产没有生成可保存的结果，系统没有写入新排产。请检查排产日期范围、批次可排工序以及设备和人员是否已补齐。"
    return "no_actionable_schedule_rows", message, [{"code": "no_actionable_schedule_rows", "message": message}]


__all__ = ["missing_internal_resource_samples", "no_actionable_schedule_rejection"]
