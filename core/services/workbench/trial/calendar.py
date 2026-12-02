"""Real scheduler calendar and duration math over exact snapshot-local inputs."""

from core.algorithm_runtime.internal_slot import estimate_internal_slot
from core.algorithm_runtime.operation_effort import external_operation_effort, internal_operation_effort
from core.models.target_quantity import target_quantity
from core.models.workbench_trial import reject
from core.services.scheduler.run.schedule_input_builder import algo_operation
from core.services.workbench.facts.stored_algo_inputs import stored_batch, stored_batch_operation
from core.services.workbench.facts.zero_duration import PointEventError, estimate_point_event
from core.shared.strict_parse import is_stored_number


def original_duration(original, *, effort, point_proven):
    """Saved zero-hour work requires a frozen point witness.

    ``point_proven``: the draft read boundary (``constraints._admitted_interval``) proved the original
    arrangement a point event, i.e. the row has an original point witness.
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


def prepare_slot_work(original):
    """Build ``(algo_op, batch_model, effort)`` once for the same operation-local standard requirement."""
    op, batch, execution = original["operation"], original["batch"], original["execution"]
    remaining = execution["remaining_quantity"]
    _original_target(op, batch, execution)
    batch_model = stored_batch(batch)
    if op["source"] == "external":
        algo_op = algo_operation(stored_batch_operation(op), original["external_group"])
        result = external_operation_effort(algo_op, batch_model, remaining_quantity=remaining)
        if result.external_cycle_days is None:
            reject("external_duration_unknown", "原外协周期缺失或无效，不能推测完工时间。", 422)
        return algo_op, batch_model, result
    # 不是外协就是自制：活表 BatchOperations.source 有值域 CHECK，草稿原始行读入时按同一值域准入。
    if not is_stored_number(op["setup_hours"]) or not is_stored_number(op["unit_hours"]):
        reject("hours_missing", "原准备工时或单件工时缺失。", 422)
    algo_op = algo_operation(stored_batch_operation(op), None)
    return algo_op, batch_model, internal_operation_effort(algo_op, batch_model, remaining_quantity=remaining)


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
    if slot.end_time <= slot.start_time:
        reject("duration_precision_unsupported", "这道工序有实际工时，但计算结果没有形成正时长，不能按零工时工序保存。", 422)
    return slot.start_time, slot.end_time
