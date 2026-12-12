"""Real scheduler calendar and duration math over exact snapshot-local inputs."""

from dataclasses import replace
from typing import Any, Dict, Mapping, Optional, Union, cast

from core.algorithm_runtime.internal_slot import estimate_internal_slot
from core.algorithm_runtime.operation_effort import external_operation_effort, internal_operation_effort
from core.models.scheduler_public_errors import CALENDAR_NO_WORKING_TIME
from core.models.target_quantity import target_quantity
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_trial import reject
from core.services.scheduler.run.schedule_input_builder import algo_operation
from core.services.workbench.facts.stored_algo_inputs import stored_batch, stored_batch_operation
from core.services.workbench.facts.zero_duration import PointEventError, estimate_point_event
from core.shared.strict_parse import is_stored_number


def original_duration(original, *, effort, point_proven):
    """The source's own requirement of ``original``'s work, whichever side reads it: an external operation's calendar
    days, an internal one's standard hours over its source-time target (``effort``, ``prepare_slot_work``). Zero
    standard hours stand only with a proven point event.

    ``point_proven``: the caller holds a valid point witness of the row (``TrialSide.witness``). The task projection
    passes either side's, the original arrangement's or a current completed point that still stands; a reservation's
    estimate (``schedule_row_constraints``) and an edit (``TrialValidator.adjusted``) pass the original side's.
    """
    op = original["operation"]
    if op["source"] == "external":
        return {"basis": "calendar_days", "days": effort.external_cycle_days, "total_hours": None, "quantity": None}
    quantity = effort.target_quantity
    total = effort.required_standard_hours
    if total == 0 and not point_proven:
        reject("zero_or_invalid_duration", "零工时工序的归档依据缺失。", 422)
    return {"basis": "effective_processing_hours", "setup_hours": op["setup_hours"],
            "unit_hours": op["unit_hours"], "quantity": quantity, "total_hours": total}


def effective_slot_quantity(original: Mapping[str, Any], slot_quantity: Optional[int]) -> Optional[int]:
    """Normalized slot quantity key within one trial evaluation: external rows ignore slot_quantity (None);
    internal rows resolve None to the admitted source target quantity while preserving explicit 0."""
    if original["operation"]["source"] == "external":
        return None
    return original["execution"]["target_quantity"] if slot_quantity is None else slot_quantity


def prepare_slot_work(original, *, execution: Mapping[str, Any], slot_quantity: Optional[int]):
    """Build ``(algo_op, batch_model, effort)`` once for the same operation-local standard requirement.

    ``execution`` is the current execution projection (supplying ``target_quantity``/``target_basis``/
    ``remaining_quantity``); ``slot_quantity`` is the caller's settled slot quantity for this timepoint (current
    paused remainder on the live draft side, saved scenario slot quantity on reopen, or ``None`` to use the
    admitted source target quantity).
    """
    op, batch, orig_execution = original["operation"], original["batch"], original["execution"]
    remaining = execution["remaining_quantity"]
    _original_target(op, batch, orig_execution)
    batch_model = stored_batch(batch)
    if op["source"] == "external":
        algo_op = algo_operation(stored_batch_operation(op), original["external_group"])
        result = external_operation_effort(algo_op, batch_model, remaining_quantity=remaining)
        if result.external_cycle_days is None:
            reject("external_duration_unknown", "原外协周期缺失或无效，不能推测完工时间。", 422)
        return algo_op, batch_model, replace(
            result,
            execution_target_quantity=execution["target_quantity"],
            execution_quantity_basis=execution["target_basis"],
        )
    # 不是外协就是自制：活表 BatchOperations.source 有值域 CHECK，草稿原始行读入时按同一值域准入。
    if not is_stored_number(op["setup_hours"]) or not is_stored_number(op["unit_hours"]):
        reject("hours_missing", "原准备工时或单件工时缺失。", 422)
    algo_op = algo_operation(stored_batch_operation(op), None)
    effective_qty = cast(int, effective_slot_quantity(original, slot_quantity))
    effort = internal_operation_effort(
        algo_op, batch_model, remaining_quantity=remaining, slot_quantity=effective_qty
    )
    return algo_op, batch_model, replace(
        effort,
        execution_target_quantity=execution["target_quantity"],
        execution_quantity_basis=execution["target_basis"],
    )


def row_duration_result(
    original,
    *,
    execution: Mapping[str, Any],
    slot_quantity: Optional[int],
    point_proven: bool,
    prepared: Optional[Any],
) -> Union[Dict[str, Any], WorkbenchCommandRejected]:
    """Resolve one row's duration dict or its domain rejection for a caller-settled ``slot_quantity``."""
    try:
        if prepared is not None:
            if isinstance(prepared, WorkbenchCommandRejected):
                return prepared
            _, _, effort = prepared
        else:
            _, _, effort = prepare_slot_work(original, execution=execution, slot_quantity=slot_quantity)
        return original_duration(original, effort=effort, point_proven=point_proven)
    except WorkbenchCommandRejected as exc:
        return exc


def _original_target(op, batch, execution):
    quantity = execution["target_quantity"]
    basis, target = target_quantity(op["piece_id"], batch["quantity"])
    if not is_stored_number(quantity, integer=True) or quantity != target or execution["target_basis"] != basis:
        reject("piece_quantity_unknown" if basis == "piece" else "quantity_unknown",
               "原分件或批次目标量缺失。", 422)


def estimate(engine, arrangement, *, algo_op, batch_model, start, duration):
    """Estimate a slot with precomputed ``(algo_op, batch_model, duration)`` and the snapshot-local calendar."""
    if duration["basis"] == "calendar_days":
        return start, engine.add_calendar_days(start, duration["days"])
    if arrangement["machine_ref"] is None or arrangement["operator_ref"] is None:
        reject("resource_required", "请选择设备和人员。", 422)
    if duration["total_hours"] == 0:
        try:
            return estimate_point_event(engine, setup_hours=duration["setup_hours"],
                unit_hours=duration["unit_hours"], quantity=duration["quantity"],
                machine_id=arrangement["machine_id"], operator_id=arrangement["operator_id"],
                priority=batch_model.priority, start=start)
        except PointEventError as exc:
            reject(exc.code, str(exc), 422)
    slot = estimate_internal_slot(calendar=engine, op=algo_op,
        batch=batch_model,
        machine_id=arrangement["machine_id"], operator_id=arrangement["operator_id"], base_time=start,
        prev_end=start, machine_timeline=(), operator_timeline=(), machine_downtimes=(),
        end_dt_exclusive=None, last_op_type_by_machine=None, abort_after=None,
        total_hours_base=duration["total_hours"])
    if slot.window_block_code == CALENDAR_NO_WORKING_TIME:
        reject("calendar_unproven", "原工时、真实班次或日期无效，未用默认数补齐。", 422)
    return slot.start_time, slot.end_time
