"""One interpretation of frozen external facts for scheduling, preflight and display."""

from typing import Any, Mapping

from core.errors import ValidationError
from core.models.duration import us_to_days
from core.shared.refs import is_ref

_MISSING_CONTEXT = "批次外协周期记录缺失。未受计划、报工或外协登记保护的批次，请核对工艺后从工艺模板更新工序；已受保护的批次请联系维护人员核对来源记录。"


def context_problem(row, *, operation_id, part_no, sequence):
    if row is None:
        return _MISSING_CONTEXT
    if row["operation_id"] != operation_id or row["part_no"] != part_no or row["sequence"] != sequence:
        return "批次外协周期记录与这道工序的零件或工序号不一致，不能按当前模板猜测。"
    if (
        type(row["template_operation_id"]) is not int
        or row["template_operation_id"] <= 0
        or row["template_status"] != "active"
    ):
        return "建立批次外协周期记录时没有有效的模板工序。请核对来源后从工艺模板更新工序。"
    if not is_ref(row["template_operation_ref"]):
        return "批次外协周期记录缺少模板工序来源编号，请联系维护人员核对。"
    return None


def require_context(row: Mapping[str, Any], *, operation_id, part_no, sequence) -> None:
    problem = context_problem(row, operation_id=operation_id, part_no=part_no, sequence=sequence)
    if problem:
        raise ValidationError(problem, field="external_context")


def group_from_context(row):
    """冻结外协组的公开展示形状：整组周期在这里由微秒换成公开天数（未合并的组没有整组周期）。"""
    if row["group_id"] is None:
        return None
    total_us = row["total_us"]
    return {
        "ref": row["group_ref"],
        "business_code": row["group_id"],
        "merge_mode": row["merge_mode"],
        "total_days": None if total_us is None else us_to_days(total_us),
        "start_sequence": row["start_sequence"],
        "end_sequence": row["end_sequence"],
    }


SUPPLIER_CONFLICT = "合并外协段的供应商与保存的规则不一致。请核对整段供应商后，从工艺模板预览更新批次工序。"


def merged_supplier_problem(context, supplier_id, check):
    """Constant work per operation; all member traversal happens once in merged_members."""
    if context["merge_mode"] != "merged":
        return None
    if check is None:
        return "找不到合并外协段的完整成员资料，不能猜测供应商和周期。"
    if check["problem"]:
        return check["problem"]
    if check["supplier_id"] != supplier_id:
        return SUPPLIER_CONFLICT
    return None
