"""Preserved arrangements use saved requirements, while pending slots use runtime input."""

from copy import deepcopy

from core.algorithm_runtime.operation_effort import internal_operation_effort
from core.models.workbench_execution import ExecutionProjection, OperationOpenPause
from core.services.scheduler.run.operation_effort import build_operation_efforts
from core.services.workbench.facts.retention import RetentionSource
from tests._support.algo_operations import make_algo_op, make_batch, make_batch_operation


def operation(op_id, *, piece=None, setup=2, unit=0.5):
    return make_algo_op(id=op_id, piece_id=piece, setup_hours=setup, unit_hours=unit)


def row(op):
    """The batch operation row that the algorithm input was built from."""
    return make_batch_operation(id=op.id, piece_id=op.piece_id, setup_hours=op.setup_hours, unit_hours=op.unit_hours)


def projection(
    *, target=10, basis="batch", remaining=10, state="unreported", first_start=None,
    open_pause=None, finish_estimate=None, has_effective_pause=False,
):
    """The run input reads one execution projection for every selected operation."""
    return ExecutionProjection(
        operation_ref="1" * 48, current_task_ref=None, comparison_task_ref=None, plan_identity=None,
        target_quantity=target, target_basis=basis, known_completed_quantity=target - remaining,
        quantity_complete=True, unknown_record_count=0, records_complete=True, first_actual_start=first_start,
        confirmed_finish=None, execution_state=state, completion_basis=None, data_quality="complete",
        remaining_quantity=remaining,
        open_pause=open_pause, finish_estimate=finish_estimate, has_effective_pause=has_effective_pause,
    )


def test_actual_slot_seed_and_skipped_roles_preserve_their_own_evidence():
    ops = [operation(1), operation(2), operation(4), operation(5), operation(6, piece="P6")]
    rows = [row(op) for op in ops]
    batch = make_batch(quantity=10)
    saved = internal_operation_effort(ops[1], batch, remaining_quantity=10, slot_quantity=10).to_dict()
    original = deepcopy(saved)
    # A current template edit must not rewrite the retained arrangement's original requirement.
    ops[1].setup_hours = ops[1].unit_hours = rows[1].setup_hours = rows[1].unit_hours = 99
    projections = {1: projection(), 2: projection(), 5: projection(),
                   4: projection(remaining=0, state="complete", first_start="2026-10-13T08:00:00"),
                   6: projection(target=1, basis="piece", remaining=1)}
    efforts = build_operation_efforts(
        operations=rows, batches={"B1": batch}, algo_operations=ops,
        operations_to_schedule=[ops[0], ops[4]],
        retention_source_by_op_id={
            1: RetentionSource.NONE, 2: RetentionSource.HOLD_WINDOW, 4: RetentionSource.NONE,
            5: RetentionSource.NONE, 6: RetentionSource.NONE,
        },
        execution_projections=projections, saved_efforts={2: saved}, slot_quantities={},
    )
    by_id = {row.op_id: row for row in efforts}
    assert len(by_id) == len(efforts) == 5
    assert by_id[1].required_standard_hours == 7 and by_id[1].requirement_role == "new_schedule"
    assert by_id[6].required_standard_hours == 2.5 and by_id[6].target_quantity == 1
    assert by_id[2].required_standard_hours == 7 and by_id[2].setup_state == "pending"
    assert by_id[2].requirement_role == "retained" and saved == original
    assert by_id[4].requirement_role == "completed" and by_id[4].setup_state == "already_completed"
    assert by_id[4].required_standard_hours is None and by_id[4].remaining_quantity == 0
    assert by_id[5].requirement_role == "not_scheduled" and by_id[5].required_standard_hours is None


def test_retained_demand_target_stays_with_saved_decomposition_after_current_target_changes():
    op = operation(1)
    saved = internal_operation_effort(op, make_batch(quantity=10), remaining_quantity=10, slot_quantity=10).to_dict()
    effort = build_operation_efforts(
        operations=[row(op)], batches={"B1": make_batch(quantity=20)}, algo_operations=[op],
        operations_to_schedule=[],
        retention_source_by_op_id={1: RetentionSource.HOLD_WINDOW},
        execution_projections={1: projection(target=20, remaining=20)}, saved_efforts={1: saved}, slot_quantities={},
    )[0]
    assert effort.requirement_role == "retained" and effort.required_standard_hours == 7
    assert effort.target_quantity == 10 and effort.quantity_basis == "batch"
    assert effort.execution_target_quantity == effort.remaining_quantity == 20 and effort.execution_quantity_basis == "batch"
    assert saved["target_quantity"] == 10 and saved["required_standard_hours"] == 7


def test_wip_continuation_leaves_run_standard_hours_none_while_paused_remainder_uses_remaining_quantity():
    cont_op = operation(1, setup=0.0, unit=0.25)
    paused_op = operation(2, setup=0.0, unit=1.0)
    batch = make_batch(quantity=3)
    old_saved = internal_operation_effort(cont_op, batch, remaining_quantity=3, slot_quantity=3).to_dict()
    pause = OperationOpenPause(pause_ref="a" * 48, paused_at="2026-09-10T10:00:00", reason="让机")
    efforts = build_operation_efforts(
        operations=[row(cont_op), row(paused_op)],
        batches={"B1": batch},
        algo_operations=[cont_op, paused_op],
        operations_to_schedule=[paused_op],
        retention_source_by_op_id={1: RetentionSource.WIP_CONTINUATION, 2: RetentionSource.NONE},
        execution_projections={
            1: projection(target=3, remaining=2, state="partial", finish_estimate="2026-09-10T16:00:00"),
            2: projection(target=3, remaining=2, state="partial", open_pause=pause, has_effective_pause=True),
        },
        saved_efforts={1: old_saved},
        slot_quantities={2: 2},
    )
    by_id = {item.op_id: item for item in efforts}
    cont = by_id[1]
    assert cont.requirement_role == "retained"
    assert cont.setup_state == "retained_in_execution"
    assert cont.slot_quantity is None
    assert cont.setup_standard_hours is None
    assert cont.processing_standard_hours is None
    assert cont.required_standard_hours is None
    assert cont.data_gaps == ()
    assert cont.target_quantity == 3 and cont.remaining_quantity == 2
    paused = by_id[2]
    assert paused.requirement_role == "new_schedule"
    assert paused.slot_quantity == 2
    assert paused.required_standard_hours == 2.0
