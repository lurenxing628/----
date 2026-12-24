"""Execution target authority and explicit data-quality classification."""

from typing import Any, Mapping

from core.models.target_quantity import target_quantity
from core.models.workbench_execution import ExecutionProjection

INVALID_CODES = frozenset(("quantity_exceeded", "operation_retired"))


def gap(code, message, **fields):
    return {"code": code, "message": message, **fields}


def quantity_exceeds(known, target):
    """累计已知完工数量超过目标数量（``quantity_exceeded``）；目标数量未知时不算超报。"""
    return target is not None and known > target


def operation_target(operation):
    gaps = []
    basis, target = target_quantity(operation["piece_id"], operation["batch_quantity"])
    if target is None:
        gaps.append(
            gap("target_quantity_unknown", "这道工序的计划应做数量缺失或无效，无法计算剩余数量，请核对批次数量。")
        )
    if not operation["identity_active"]:
        gaps.append(
            gap(
                "operation_retired",
                "这道工序已被删除，原来的报工记录仍留在旧工序上，不会自动转到同序号的新工序，请核对工艺。",
            )
        )
    return target, basis, gaps


def classify_quality(gaps, *, has_records):
    if any(item["code"] in INVALID_CODES for item in gaps):
        return "invalid"
    return "incomplete" if gaps or not has_records else "complete"


def recordable(operation: Mapping[str, Any], projection: ExecutionProjection) -> bool:
    """Whether recording may act now on the operation of ``projection``, a version's projection measured against the
    work its task row froze (``ledger_reader.project_archived_operation``), judged on the live ``operation`` row: it
    has an in-use task in the current plan and its known completed quantity does not exceed the live target
    (``quantity_exceeded``). The in-use task rows admit only a valid operation identity (``in_use_schedule_row_sql``),
    so an operation with one is never retired. A projection measured against the live operation already carries this
    judgement in its ``data_quality``."""
    if projection.current_task_ref is None:
        return False
    _basis, target = target_quantity(operation["piece_id"], operation["batch_quantity"])
    return not quantity_exceeds(projection.known_completed_quantity, target)
