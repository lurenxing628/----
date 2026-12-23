"""Preserved arrangements use saved requirements, while pending slots use runtime input."""

from copy import deepcopy

from core.models.duration import HOUR_US
from core.models.target_quantity import target_quantity
from core.models.workbench_execution import ExecutionProjection, OperationOpenPause
from core.models.workbench_run_effort import RUNTIME_EFFORT_ITEM_KEYS
from core.services.scheduler.execution.execution_fact_provider import ExecutionFact
from core.services.workbench.facts.retention import RetentionSource
from core.services.workbench.run.input_effort import build_operation_efforts, internal_operation_effort
from tests._support.algo_operations import make_batch, make_batch_operation


def operation(op_id, *, piece=None, setup=2 * HOUR_US, unit=HOUR_US // 2):
    return make_batch_operation(id=op_id, piece_id=piece, setup_us=setup, unit_us=unit)


def saved_item(op, batch, *, remaining, slot):
    """一条已准入的上一版需求账项：``OperationEffort.to_dict`` 加写入时补上的工序永久编号（``RUNTIME_EFFORT_ITEM_KEYS``）。"""
    basis, quantity = target_quantity(op.piece_id, batch.quantity)
    effort = internal_operation_effort(
        op,
        target_quantity=quantity,
        quantity_basis=basis,
        remaining_quantity=remaining,
        slot_quantity=slot,
        execution_target_quantity=quantity,
        execution_quantity_basis=basis,
    )
    item = {**effort.to_dict(), "operation_ref": format(op.id, "048x")}
    assert item.keys() == RUNTIME_EFFORT_ITEM_KEYS
    return item


def projection(
    *,
    target=10,
    basis="batch",
    remaining=10,
    state="unreported",
    first_start=None,
    open_pause=None,
    finish_estimate=None,
    has_effective_pause=False,
):
    """The run input reads one execution projection for every selected operation."""
    return ExecutionProjection(
        operation_ref="1" * 48,
        current_task_ref=None,
        comparison_task_ref=None,
        plan_identity=None,
        target_quantity=target,
        target_basis=basis,
        known_completed_quantity=target - remaining,
        quantity_complete=True,
        unknown_record_count=0,
        records_complete=True,
        first_actual_start=first_start,
        confirmed_finish=None,
        execution_state=state,
        completion_basis=None,
        data_quality="complete",
        remaining_quantity=remaining,
        open_pause=open_pause,
        finish_estimate=finish_estimate,
        has_effective_pause=has_effective_pause,
    )


def test_actual_slot_seed_and_skipped_roles_preserve_their_own_evidence():
    ops = [operation(1), operation(2), operation(4), operation(5), operation(6, piece="P6")]
    batch = make_batch(quantity=10)
    saved = saved_item(ops[1], batch, remaining=10, slot=10)
    original = deepcopy(saved)
    projections = {
        1: projection(),
        2: projection(),
        5: projection(),
        4: projection(remaining=0, state="complete", first_start="2026-10-13T08:00:00"),
        6: projection(target=1, basis="piece", remaining=1),
    }
    efforts = build_operation_efforts(
        operations=ops,
        batches={"B1": batch},
        operations_to_schedule=[ops[0], ops[4]],
        seed_op_ids={2},
        retention_source_by_op_id={
            1: RetentionSource.NONE,
            2: RetentionSource.HOLD_WINDOW,
            4: RetentionSource.NONE,
            5: RetentionSource.NONE,
            6: RetentionSource.NONE,
        },
        execution_projections=projections,
        saved_efforts={2: saved, 4: None},
        external_contexts={},
        execution_facts={},
    )
    by_id = {row.op_id: row for row in efforts}
    assert len(by_id) == len(efforts) == 5
    # 新排工序按各自整单目标排槽：批次 10 件，分件 1 件。
    assert by_id[1].required_standard_us == 7 * HOUR_US and by_id[1].requirement_role == "new_schedule"
    assert by_id[1].slot_quantity == 10
    assert by_id[6].required_standard_us == 5 * HOUR_US // 2 and by_id[6].target_quantity == by_id[6].slot_quantity == 1
    # 保留种子原样沿用上一版正式计算来源的目标量、工时分解与排槽件数，不改写传入的来源账项。
    retained = by_id[2]
    assert (
        (
            retained.target_quantity,
            retained.quantity_basis,
            retained.setup_standard_us,
            retained.processing_standard_us,
            retained.required_standard_us,
            retained.slot_quantity,
        )
        == (
            saved["target_quantity"],
            saved["quantity_basis"],
            saved["setup_standard_us"],
            saved["processing_standard_us"],
            saved["required_standard_us"],
            saved["slot_quantity"],
        )
        == (10, "batch", 2 * HOUR_US, 5 * HOUR_US, 7 * HOUR_US, 10)
    )
    assert retained.requirement_role == "retained" and retained.setup_state == "pending" and saved == original
    assert by_id[4].requirement_role == "completed" and by_id[4].setup_state == "already_completed"
    assert by_id[4].required_standard_us is None and by_id[4].remaining_quantity == 0
    # 上一版没有这道完工工序的账项：来源缺口与当前派生缺口各一条；未排工序只报没有进入本次需求构造。
    assert [gap["code"] for gap in by_id[4].data_gaps] == [
        "runtime_requirement_source_missing",
        "runtime_requirement_missing",
    ]
    assert by_id[5].requirement_role == "not_scheduled" and by_id[5].required_standard_us is None
    assert [gap["code"] for gap in by_id[5].data_gaps] == ["runtime_requirement_not_constructed"]
    assert by_id[1].data_gaps == by_id[2].data_gaps == by_id[6].data_gaps == ()


def test_wip_continuation_leaves_run_standard_work_none_while_paused_remainder_uses_remaining_quantity():
    cont_op = operation(1, setup=0, unit=HOUR_US // 4)
    paused_op = operation(2, setup=0, unit=HOUR_US)
    batch = make_batch(quantity=3)
    pause = OperationOpenPause(pause_ref="a" * 48, paused_at="2026-09-10T10:00:00", reason="让机")
    efforts = build_operation_efforts(
        operations=[cont_op, paused_op],
        batches={"B1": batch},
        operations_to_schedule=[paused_op],
        seed_op_ids={1},
        retention_source_by_op_id={1: RetentionSource.WIP_CONTINUATION, 2: RetentionSource.NONE},
        execution_projections={
            1: projection(target=3, remaining=2, state="partial", finish_estimate="2026-09-10T16:00:00"),
            2: projection(target=3, remaining=2, state="partial", open_pause=pause, has_effective_pause=True),
        },
        saved_efforts={},
        external_contexts={},
        execution_facts={2: ExecutionFact(op_id=2, disposition_kind="paused", slot_quantity=2)},
    )
    by_id = {item.op_id: item for item in efforts}
    cont = by_id[1]
    assert cont.requirement_role == "retained"
    assert cont.setup_state == "retained_in_execution"
    assert cont.slot_quantity is None
    assert cont.setup_standard_us is None
    assert cont.processing_standard_us is None
    assert cont.required_standard_us is None
    assert cont.data_gaps == ()
    assert cont.target_quantity == 3 and cont.remaining_quantity == 2
    paused = by_id[2]
    assert paused.requirement_role == "new_schedule"
    assert paused.slot_quantity == 2
    assert paused.required_standard_us == 2 * HOUR_US
