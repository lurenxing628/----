"""Execution target authority and explicit data-quality classification."""

from core.models.target_quantity import target_quantity

INVALID_CODES = frozenset(("quantity_exceeded", "operation_retired"))


def gap(code, message, **fields):
    return {"code": code, "message": message, **fields}


def operation_target(operation):
    gaps = []
    basis, target = target_quantity(operation["piece_id"], operation["batch_quantity"])
    if target is None:
        gaps.append(gap("target_quantity_unknown", "这道工序的目标数量缺失或无效，系统算不出剩余数量，请核对批次数量。"))
    if not operation["identity_active"]:
        gaps.append(gap("operation_retired", "这道工序已被删除，原来的报工记录仍留在旧工序上，不会自动转到同序号的新工序，请核对工艺。"))
    return target, basis, gaps


def classify_quality(gaps, *, has_records):
    if any(item["code"] in INVALID_CODES for item in gaps):
        return "invalid"
    return "incomplete" if gaps or not has_records else "complete"
