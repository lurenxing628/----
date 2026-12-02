"""Capture requirements after the run has separated slots from retained seeds."""

from __future__ import annotations

from dataclasses import replace
from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Sequence

from core.algorithm_contracts.operation_effort import OperationEffort
from core.algorithm_contracts.types import OpForScheduleAlgo
from core.algorithm_runtime.operation_effort import external_operation_effort, internal_operation_effort
from core.models.batch import Batch
from core.models.batch_operation import BatchOperation
from core.models.enums import OperationQuantityBasis, OperationRequirementRole, OperationSetupState, SourceType
from core.models.workbench_execution import ExecutionProjection


def _saved_field(saved: Optional[Mapping[str, Any]], field: str) -> Any:
    """An operation without a saved source, or with only a missing-source marker, has no saved value."""
    return None if saved is None else saved.get(field)


def _gap(field: str, code: str, message: str) -> Dict[str, str]:
    return {"field": field, "code": code, "message": message}


def _role(op_id: int, slots: AbstractSet[int], retained_op_ids: AbstractSet[int],
          projection: ExecutionProjection) -> str:
    """执行保护只把已完工工序沿用成种子，已报工未完工的工序在建工时账之前就被拒绝重排。"""
    if projection.execution_state == "complete":
        return OperationRequirementRole.COMPLETED.value
    if op_id in slots:
        return OperationRequirementRole.NEW_SCHEDULE.value
    if op_id in retained_op_ids:
        return OperationRequirementRole.RETAINED.value
    return OperationRequirementRole.NOT_SCHEDULED.value


def _seed_effort(op: BatchOperation, role: str, saved: Optional[Mapping[str, Any]],
                 projection: ExecutionProjection) -> OperationEffort:
    known = _saved_field(saved, "required_standard_hours") is not None
    source: str = op.source
    state = (OperationSetupState.EXTERNAL.value if source == SourceType.EXTERNAL.value else
             OperationSetupState.ALREADY_COMPLETED.value if role == OperationRequirementRole.COMPLETED.value else
             _saved_field(saved, "setup_state") if known else OperationSetupState.UNKNOWN.value)
    gaps = tuple(_saved_field(saved, "data_gaps") or ())
    if not known and source != SourceType.EXTERNAL.value:
        gap = (_gap("runtime_requirement", "runtime_requirement_not_constructed", "工序未进入本次排槽需求构造，实际标准需求未知。")
               if role == OperationRequirementRole.NOT_SCHEDULED.value else
               _gap("runtime_requirement", "runtime_requirement_missing", "原安排未保存实际标准需求分解，准备和加工工时未知。"))
        gaps += (gap,)
    cycle = _saved_field(saved, "external_cycle_days")
    if source == SourceType.EXTERNAL.value and cycle is None:
        gap = (_gap("external_cycle_days", "external_cycle_not_constructed", "工序未进入本次外协排槽需求构造，实际外协周期未知。")
               if role == OperationRequirementRole.NOT_SCHEDULED.value else
               _gap("external_cycle_days", "external_cycle_missing", "原安排未保存外协周期依据。"))
        gaps += (gap,)
    return OperationEffort(
        op_id=op.id, batch_id=op.batch_id, piece_id=op.piece_id, source=source,
        target_quantity=_saved_field(saved, "target_quantity"), remaining_quantity=projection.remaining_quantity,
        quantity_basis=_saved_field(saved, "quantity_basis") or OperationQuantityBasis.UNKNOWN.value,
        execution_target_quantity=projection.target_quantity, execution_quantity_basis=projection.target_basis,
        setup_standard_hours=_saved_field(saved, "setup_standard_hours"),
        processing_standard_hours=_saved_field(saved, "processing_standard_hours"),
        required_standard_hours=_saved_field(saved, "required_standard_hours"), setup_state=state,
        requirement_role=role, external_cycle_days=cycle, external_group_id=_saved_field(saved, "external_group_id"),
        external_merge_mode=_saved_field(saved, "external_merge_mode"), data_gaps=gaps,
    )


def build_operation_efforts(
    *, operations: Sequence[BatchOperation], batches: Mapping[str, Batch], algo_operations: Sequence[OpForScheduleAlgo],
    operations_to_schedule: Sequence[OpForScheduleAlgo], retained_op_ids: AbstractSet[int],
    execution_projections: Mapping[int, ExecutionProjection], saved_efforts: Mapping[int, Mapping[str, Any]],
) -> List[OperationEffort]:
    """One item per input operation; saved seed decomposition stays immutable.

    ``retained_op_ids`` is the run's fixed set of retained arrangements (``SeedPreparation.frozen_op_ids``: hold window,
    plan locks and merged external members derived from their group's actuals). ``saved_efforts`` must come from the
    authenticated source of that retained arrangement. The caller binds permanent operation references when saving.
    """
    algo = {op.id: op for op in algo_operations}
    slots = {op.id for op in operations_to_schedule}
    result = []
    for op in operations:
        projection = execution_projections[op.id]
        role = _role(op.id, slots, retained_op_ids, projection)
        if role != OperationRequirementRole.NEW_SCHEDULE.value:
            result.append(_seed_effort(op, role, saved_efforts.get(op.id), projection))
            continue
        # 排槽工序来自本次输入构建：所属批次必在本次批次里，来源只会是自制或外协。
        runtime_op = algo[op.id]
        batch = batches[runtime_op.batch_id]
        remaining = projection.remaining_quantity
        if runtime_op.source == SourceType.INTERNAL.value:
            effort = internal_operation_effort(runtime_op, batch, remaining_quantity=remaining)
        else:
            effort = external_operation_effort(runtime_op, batch, remaining_quantity=remaining)
        result.append(replace(effort, requirement_role=role, execution_target_quantity=projection.target_quantity,
                              execution_quantity_basis=projection.target_basis))
    return result
