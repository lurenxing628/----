"""The one standard-work formula; the run's internal slots consume what it yields, never recompute it."""

from typing import Optional, Tuple

from core.algorithm_contracts.operation_effort import OperationEffort
from core.algorithm_contracts.types import OpForScheduleAlgo
from core.models.batch import Batch
from core.models.batch_operation import BatchOperation
from core.models.enums import MergeMode, OperationRequirementRole, OperationSetupState, SourceType
from core.models.target_quantity import target_quantity


def standard_work_hours(setup_hours: float, unit_hours: float, quantity: int) -> Tuple[float, float, float]:
    """The one standard-work formula: (setup, processing, required) standard hours.

    Every input is a stored number already admitted at its read boundary (0..2**53-1), so the
    product and sum are finite and non-negative. ``float()`` is the representation the slot walk
    and the saved requirement ledger both use (a stored integer setup reads as ``2.0``).
    """
    setup = float(setup_hours)
    processing = float(unit_hours) * float(quantity)
    return setup, processing, setup + processing


def internal_operation_effort(
    op: OpForScheduleAlgo,
    batch: Batch,
    *,
    remaining_quantity: Optional[int],
    slot_quantity: int,
) -> OperationEffort:
    """Compute standard hours using explicit ``slot_quantity`` (remaining quantity for a paused remainder,
    full target quantity otherwise)."""
    basis, quantity = target_quantity(op.piece_id, batch.quantity)
    setup, processing, required = standard_work_hours(op.setup_hours, op.unit_hours, slot_quantity)
    return OperationEffort(
        op_id=op.id, batch_id=op.batch_id, piece_id=op.piece_id,
        source=SourceType.INTERNAL.value, target_quantity=quantity,
        remaining_quantity=remaining_quantity,
        slot_quantity=slot_quantity,
        setup_standard_hours=setup, processing_standard_hours=processing, required_standard_hours=required,
        setup_state=OperationSetupState.PENDING.value, quantity_basis=basis,
    )


def external_operation_effort(op: OpForScheduleAlgo, batch: Batch, *, remaining_quantity: Optional[int]) -> OperationEffort:
    """External calendar cycles remain separate from internal standard hours."""
    mode = op.ext_merge_mode
    basis, quantity = target_quantity(op.piece_id, batch.quantity)
    return OperationEffort(
        op_id=op.id, batch_id=op.batch_id, piece_id=op.piece_id,
        source=SourceType.EXTERNAL.value, target_quantity=quantity,
        remaining_quantity=remaining_quantity,
        setup_standard_hours=0.0, processing_standard_hours=0.0, required_standard_hours=0.0,
        setup_state=OperationSetupState.EXTERNAL.value, quantity_basis=basis,
        external_cycle_days=op.ext_group_total_days if mode == MergeMode.MERGED.value else op.ext_days,
        external_group_id=op.ext_group_id, external_merge_mode=mode,
    )


def continuation_operation_effort(
    op: BatchOperation,
    *,
    target_quantity: Optional[int],
    quantity_basis: str,
    remaining_quantity: Optional[int],
) -> OperationEffort:
    """在制续占按预计完工连续占机，本次排槽件数与标准工时需求均为空（全单定额独立展示；图按尾段时长计）。"""
    return OperationEffort(
        op_id=op.id,
        batch_id=op.batch_id,
        piece_id=op.piece_id,
        source=op.source,
        target_quantity=target_quantity,
        remaining_quantity=remaining_quantity,
        quantity_basis=quantity_basis,
        execution_target_quantity=target_quantity,
        execution_quantity_basis=quantity_basis,
        setup_standard_hours=None,
        processing_standard_hours=None,
        required_standard_hours=None,
        setup_state=OperationSetupState.RETAINED_IN_EXECUTION.value,
        requirement_role=OperationRequirementRole.RETAINED.value,
        data_gaps=(),
        slot_quantity=None,
    )
