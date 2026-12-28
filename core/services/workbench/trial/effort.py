"""Saved trial requirement lineage and each row's standard work; geometry never manufactures runtime work."""

from typing import AbstractSet, Any, Dict, Mapping, NamedTuple, Optional, Tuple, Union

from core.models.duration import us_to_days, us_to_hours
from core.models.enums import (
    OperationEffortBasis,
    OperationQuantityBasis,
    OperationRequirementRole,
    OperationSetupState,
    SourceType,
)
from core.models.workbench_run_effort import OperationEffort
from core.services.scheduler.execution.execution_fact_provider import ExecutionFact
from core.services.workbench.facts.candidate_facts import operation_type_identity
from core.services.workbench.facts.operation_effort_evidence import saved_operation_efforts
from core.services.workbench.facts.plan_closeout import is_valid_completed_execution
from core.services.workbench.facts.stored_algo_inputs import stored_batch_operation
from core.services.workbench.facts.trial_origin import invalid_trial_snapshot
from core.services.workbench.run.input_effort import (
    continuation_operation_effort,
    external_operation_effort,
    inherited_runtime_data_gaps,
    internal_operation_effort,
)
from core.shared.strict_parse import is_stored_number

from .arrangements import is_new_slot


class WorkRejection(NamedTuple):
    """工时准备、原工时与槽位工时判定的轻量拒绝值（码、文案），只读核对与投影层全程按纯值传递，不造异常栈帧；
    变成命令拒绝时一律是 422（``TrialValidator.admit_adjustment``）。"""

    code: str
    message: str


def original_duration(original, *, effort, point_proven) -> Union[Dict[str, Any], WorkRejection]:
    """The source's own requirement of ``original``'s work, whichever side reads it, in whole microseconds: an
    external operation's calendar cycle, an internal one's standard work over its source-time target (``effort``,
    ``prepare_slot_work``). Zero standard work stands only with a proven point event, else it is rejected
    (``WorkRejection``). ``public_duration`` publishes it.

    ``point_proven``: the caller holds a valid point witness of the row (``TrialSide.witness``). The task projection
    passes either side's, the original arrangement's or a current completed point that still stands; a reservation's
    estimate (``TrialValidator.draft_row_work``) and an edit (``TrialValidator.admit_adjustment``) pass the original
    side's.
    """
    op = original["operation"]
    if op["source"] == "external":
        return {"basis": "calendar_days", "cycle_us": effort.external_cycle_us, "total_us": None, "quantity": None}
    quantity = effort.target_quantity
    total = effort.required_standard_us
    if total == 0 and not point_proven:
        return WorkRejection("zero_or_invalid_duration", "零工时工序的归档依据缺失。")
    return {
        "basis": "effective_processing_hours",
        "setup_us": op["setup_us"],
        "unit_us": op["unit_us"],
        "quantity": quantity,
        "total_us": total,
    }


def public_duration(duration: Mapping[str, Any]) -> Dict[str, Any]:
    """``original_duration``'s published shape: an external cycle in days, internal work in hours."""
    if duration["basis"] == "calendar_days":
        return {
            "basis": "calendar_days",
            "days": us_to_days(duration["cycle_us"]),
            "total_hours": None,
            "quantity": None,
        }
    return {
        "basis": duration["basis"],
        "setup_hours": us_to_hours(duration["setup_us"]),
        "unit_hours": us_to_hours(duration["unit_us"]),
        "quantity": duration["quantity"],
        "total_hours": us_to_hours(duration["total_us"]),
    }


def effective_slot_quantity(
    original: Mapping[str, Any],
    slot_quantity: Optional[int],
    *,
    source_execution: Mapping[str, Any],
) -> Optional[int]:
    """Normalized slot quantity key within one trial evaluation: external rows ignore slot_quantity (None);
    internal rows resolve None to the admitted source target quantity while preserving explicit 0."""
    if original["operation"]["source"] == "external":
        return None
    return source_execution["target_quantity"] if slot_quantity is None else slot_quantity


def prepare_slot_work(
    original,
    *,
    execution: Mapping[str, Any],
    source_execution: Mapping[str, Any],
    slot_quantity: Optional[int],
) -> Union[OperationEffort, WorkRejection]:
    """The operation-local standard requirement of ``original``'s work on one settled slot quantity, or the
    rejection (``WorkRejection``) of a source target or work it cannot be built on.

    ``execution`` is the current execution projection (supplying ``target_quantity``/``target_basis``/
    ``remaining_quantity``); ``source_execution`` is the source-time execution snapshot (from
    ``origin.source_execution[op_ref]``); ``slot_quantity`` is the slot quantity ``effective_slot_quantity`` settled
    for this timepoint (None for an external row): a check's cache (``SlotWorkCache``) settles it once for its key,
    a reopened scenario (``slot_hours_result``) for its single preparation.
    """
    op = original["operation"]
    target = _original_target(original["batch"], source_execution)
    if isinstance(target, WorkRejection):
        return target
    basis, quantity = target
    remaining = execution["remaining_quantity"]
    if op["source"] == "external":
        result = external_operation_effort(
            stored_batch_operation(op),
            target_quantity=quantity,
            quantity_basis=basis,
            remaining_quantity=remaining,
            external_context=original["external_group"],
            execution_target_quantity=execution["target_quantity"],
            execution_quantity_basis=execution["target_basis"],
        )
        if result.external_cycle_us is None:
            return WorkRejection("external_duration_unknown", "原外协周期缺失或无效，不能推测完工时间。")
        return result
    # 不是外协就是自制：活表 BatchOperations.source 有值域 CHECK，草稿原始行读入时按同一值域准入。
    if not is_stored_number(op["setup_us"], integer=True) or not is_stored_number(op["unit_us"], integer=True):
        return WorkRejection("hours_missing", "原准备工时或单件工时缺失。")
    return internal_operation_effort(
        stored_batch_operation(op),
        target_quantity=quantity,
        quantity_basis=basis,
        remaining_quantity=remaining,
        slot_quantity=slot_quantity,
        execution_target_quantity=execution["target_quantity"],
        execution_quantity_basis=execution["target_basis"],
    )


class SlotWorkCache:
    """一次核对（一个 ``TrialValidator``）里每行在每个计件量上的标准工作，按 ``(row_ref, effective_slot_quantity)``
    只准备一次（``prepare_slot_work``）：核对内一行的原工序与时点执行不变（有效行读现场执行，退出有效范围的行读建稿冻结
    的执行）。拖动与重放的准入、草稿核对的估时、任务投影与需求账本都从这里取；准备不成的记下它的拒绝值
    （``WorkRejection``）原样交回。重开已存方案每行只准备一次，不经缓存（``slot_hours_result``）。"""

    def __init__(self, source_execution: Mapping[str, Mapping[str, Any]]) -> None:
        self._source_execution = source_execution
        self._prepared: Dict[Tuple[str, Optional[int]], Union[OperationEffort, WorkRejection]] = {}

    def prepare(
        self,
        row,
        *,
        execution: Mapping[str, Any],
        slot_quantity: Optional[int],
    ) -> Union[OperationEffort, WorkRejection]:
        """``row`` 在 ``slot_quantity``（None 是来源目标量）上的标准工作，或它准备不成的拒绝值。"""
        src_exec = self._source_execution[row["operation_ref"]]
        effective_qty = effective_slot_quantity(row["original"], slot_quantity, source_execution=src_exec)
        key = (row["row_ref"], effective_qty)
        prepared = self._prepared.get(key)
        if prepared is None:
            prepared = prepare_slot_work(
                row["original"],
                execution=execution,
                source_execution=src_exec,
                slot_quantity=effective_qty,
            )
            self._prepared[key] = prepared
        return prepared


def _original_target(batch, execution) -> Union[Tuple[str, int], WorkRejection]:
    """这道工序自己的批次目标 ``(依据, 目标量)``，建稿准入的目标量与依据就是它；不是时为拒绝值。"""
    quantity = execution["target_quantity"]
    basis = OperationQuantityBasis.BATCH.value
    target = batch["quantity"]
    if not is_stored_number(quantity, integer=True) or quantity != target or execution["target_basis"] != basis:
        return WorkRejection("quantity_unknown", "原批次目标量缺失。")
    return basis, target


def member_execution(
    op_ref: str,
    *,
    effective_refs: AbstractSet[str],
    live_execution: Mapping[str, Mapping[str, Any]],
    admission_execution: Mapping[str, Mapping[str, Any]],
) -> Mapping[str, Any]:
    """Single source of truth for one member's timepoint execution: live when effective, admission when exited/invalidated."""
    return live_execution[op_ref] if op_ref in effective_refs else admission_execution[op_ref]


def _apply_execution(
    value: Mapping[str, Any],
    execution: Mapping[str, Any],
    *,
    retained: bool = False,
) -> Dict[str, Any]:
    state_name = execution["execution_state"]
    external = value["source"] == SourceType.EXTERNAL.value
    updates: Dict[str, Any] = {
        "execution_target_quantity": execution["target_quantity"],
        "execution_quantity_basis": execution["target_basis"],
        "remaining_quantity": execution["remaining_quantity"],
    }
    if state_name == "complete":
        updates["requirement_role"] = OperationRequirementRole.COMPLETED.value
        updates["setup_state"] = (
            OperationSetupState.EXTERNAL.value if external else OperationSetupState.ALREADY_COMPLETED.value
        )
    elif retained:
        updates["requirement_role"] = (
            OperationRequirementRole.RETAINED.value
            if state_name == "unreported"
            else OperationRequirementRole.EXECUTION.value
        )
        if external:
            setup_state = OperationSetupState.EXTERNAL.value
        elif value["setup_standard_us"] is None:
            setup_state = OperationSetupState.UNKNOWN.value
        elif state_name != "unreported":
            setup_state = OperationSetupState.RETAINED_IN_EXECUTION.value
        else:
            setup_state = OperationSetupState.PENDING.value
        updates["setup_state"] = setup_state
    updates["data_gaps"] = list(
        inherited_runtime_data_gaps(
            source=value["source"],
            role=updates.get("requirement_role", value["requirement_role"]),
            required_standard_us=value["required_standard_us"],
            external_cycle_us=value["external_cycle_us"],
            saved=value,
        )
    )
    return dict(value, **updates)


def _paused_effort(row, execution: Mapping[str, Any], slot_quantity: Optional[int], prepared_slot_work: SlotWorkCache):
    """暂停余段按当前执行投影与剩余件数生成 ``new_schedule`` 账本项；工时准备不成（``WorkRejection``）时返回 None。"""
    effort = prepared_slot_work.prepare(row, execution=execution, slot_quantity=slot_quantity)
    if isinstance(effort, WorkRejection):
        return None
    return dict(effort.to_dict(), operation_ref=row["operation_ref"])


def _closed_out_unarranged(value, execution):
    external = value["source"] == SourceType.EXTERNAL.value
    updates: Dict[str, Any] = {
        "requirement_role": OperationRequirementRole.COMPLETED.value,
        "setup_state": OperationSetupState.EXTERNAL.value if external else OperationSetupState.ALREADY_COMPLETED.value,
        "execution_target_quantity": execution["target_quantity"],
        "execution_quantity_basis": execution["target_basis"],
        "remaining_quantity": 0,
    }
    if is_valid_completed_execution(execution):
        updates["data_gaps"] = []
    if not external:
        updates.update(
            setup_standard_us=0,
            processing_standard_us=0,
            required_standard_us=0,
        )
    return dict(value, **updates)


def _disposition_hold(fact: Optional[ExecutionFact]) -> Tuple[Optional[str], Optional[int]]:
    """``(kind, slot_quantity)`` of a paused remainder or WIP continuation disposition, ``(None, None)`` otherwise."""
    if fact is not None and fact.disposition_kind in ("paused", "continuation"):
        return fact.disposition_kind, fact.slot_quantity
    return None, None


def preparation_dispositions(rows, dispositions: Mapping[int, ExecutionFact]) -> Dict[str, Dict[str, Any]]:
    """By operation ref, the paused remainder or WIP continuation disposition of each of ``rows`` that holds one in
    ``dispositions`` (``ExecutionAnchors.dispositions``), as ``{"kind", "slot_quantity"}``: a draft's creation records
    them in its admission (``admission["preparation_dispositions"]``) so a row later out of the trial's effective scope
    is settled by them (``operation_effort_ledger``)."""
    result = {}
    for row in rows:
        kind, slot_quantity = _disposition_hold(dispositions.get(row["original"]["operation"]["id"]))
        if kind is not None:
            result[row["operation_ref"]] = {"kind": kind, "slot_quantity": slot_quantity}
    return result


def _held(row, *, effective: bool, dispositions: Mapping[int, ExecutionFact], frozen_held):
    """``(kind, slot_quantity)`` of the paused remainder or WIP continuation ``row``'s preparation settles by: an
    effective row's from this check's ``ExecutionFact``, one out of the trial's effective scope from its draft's
    creation record (``frozen_held``); ``(None, None)`` for any other row."""
    if effective:
        return _disposition_hold(dispositions.get(row["original"]["operation"]["id"]))
    frozen = frozen_held.get(row["operation_ref"])
    return (None, None) if frozen is None else (frozen["kind"], frozen["slot_quantity"])


def operation_effort_ledger(
    rows,
    admission,
    *,
    trial_rows,
    before_efforts,
    unarranged_refs,
    effective_refs,
    dispositions: Mapping[int, ExecutionFact],
    live_execution: Mapping[str, Mapping[str, Any]],
    prepared_slot_work: SlotWorkCache,
) -> Optional[Dict[str, Any]]:
    """Collect source records or actual committed slot records, once per trial operation.

    ``before_efforts`` is the source's ledger already admitted with member ``op_id`` checks; ``unarranged_refs`` are
    the trial's unarranged source members (``TrialOrigin.unarranged``), keeping any out-of-scope source ledger rows
    out of the trial; ``effective_refs`` selects each unarranged member's timepoint execution (``member_execution``:
    ``live_execution`` for effective members, ``admission["execution"]`` for exited or invalidated background
    members). Each row reads its settled facts (``trial_rows``, ``TrialRowFacts``): its timepoint execution and its
    selected current arrangement. Unarranged members whose timepoint execution is complete emit
    ``_closed_out_unarranged`` when the source has a record; incomplete ones whose source record was ``completed`` keep
    no runtime item (never faking runtime hours from static standards). A non-anchored row its selected arrangement
    moved to a new slot with a committed effort keeps that slot's quantity and standard hours while syncing its
    timepoint execution quantities and completion role/state even if live production later pauses it; otherwise a
    paused remainder emits a ``new_schedule`` record over its ``slot_quantity``, a confirmed continuation
    ``continuation_operation_effort``, and retained/background rows sync from the source. An effective row is settled by
    this check's dispositions (``_held``); a row out of the trial's effective scope is frozen at its pre-replay base, so
    by the ones its draft's creation recorded (``admission["preparation_dispositions"]``).
    """
    admission_execution = admission["execution"]
    # 只有选定安排带工时证据的行（新排槽）进存储准入：先筛出这几行，再按它们建身份索引。
    slots = [row for row in rows if is_new_slot(trial_rows[row["operation_ref"]].arrangement)]
    current = (
        saved_operation_efforts(
            {
                "effort_basis": OperationEffortBasis.RUNTIME_REQUIREMENT_V1.value,
                "items": [trial_rows[row["operation_ref"]].arrangement["operation_effort"] for row in slots],
            },
            identities={row["operation_ref"]: row["original"]["operation"]["id"] for row in slots},
            on_corrupt=invalid_trial_snapshot,
        )
        if slots
        else {}
    )
    items = []
    for ref in unarranged_refs:
        item = before_efforts.get(ref)
        if item is None:
            continue
        execution = member_execution(
            ref,
            effective_refs=effective_refs,
            live_execution=live_execution,
            admission_execution=admission_execution,
        )
        if execution["execution_state"] == "complete":
            items.append(_closed_out_unarranged(item, execution))
        elif item["requirement_role"] != OperationRequirementRole.COMPLETED.value:
            items.append(_apply_execution(item, execution))
    for row in rows:
        held = _held(
            row,
            effective=row["operation_ref"] in effective_refs,
            dispositions=dispositions,
            frozen_held=admission["preparation_dispositions"],
        )
        value = _row_effort(
            row,
            trial_rows[row["operation_ref"]].execution,
            held,
            current=current,
            before_efforts=before_efforts,
            prepared_slot_work=prepared_slot_work,
        )
        if value is not None:
            items.append(value)
    if admission["source"]["operation_effort"] is None and not items:
        return None
    return {"effort_basis": OperationEffortBasis.RUNTIME_REQUIREMENT_V1.value, "items": items}


def _row_effort(row, execution, held, *, current, before_efforts, prepared_slot_work) -> Optional[Dict[str, Any]]:
    """One trial row's runtime record (``operation_effort_ledger``): its committed new slot's, its paused remainder's
    or WIP continuation's (``held``), else its source record synced to ``execution``; None without one."""
    op_ref = row["operation_ref"]
    held_kind, slot_quantity = held
    if "execution_anchor" not in row["original"] and op_ref in current:
        return _apply_execution(current[op_ref], execution)
    if held_kind == "paused":
        return _paused_effort(row, execution, slot_quantity, prepared_slot_work)
    if held_kind is not None:
        effort = continuation_operation_effort(
            stored_batch_operation(row["original"]["operation"]),
            target_quantity=execution["target_quantity"],
            quantity_basis=execution["target_basis"],
            remaining_quantity=execution["remaining_quantity"],
        )
        return dict(effort.to_dict(), operation_ref=op_ref)
    original_value = before_efforts.get(op_ref)
    return None if original_value is None else _apply_execution(original_value, execution, retained=True)


def slot_hours_result(
    row: Mapping[str, Any],
    *,
    execution: Mapping[str, Any],
    source_execution: Mapping[str, Any],
    effort_item: Optional[Mapping[str, Any]],
    point_proven: bool,
    is_effective: bool,
    prepared_slot_work: Optional[SlotWorkCache],
) -> Union[Dict[str, Any], WorkRejection]:
    """Single source of truth for one trial row's displayed duration across live drafts and saved scenarios: its
    duration (``original_duration``) on the slot quantity its ledger item or its open pause settles, or the rejection
    (``WorkRejection``) that says why it is unknown. A draft's tasks reuse its check's work preparation
    (``prepared_slot_work``); a reopened scenario passes None and prepares each row's work directly, once."""
    slot_quantity: Optional[int] = None if effort_item is None else effort_item["slot_quantity"]
    if slot_quantity is None and is_effective and execution["open_pause"] is not None:
        slot_quantity = execution["remaining_quantity"]
    if prepared_slot_work is None:
        effort = prepare_slot_work(
            row["original"],
            execution=execution,
            source_execution=source_execution,
            slot_quantity=effective_slot_quantity(row["original"], slot_quantity, source_execution=source_execution),
        )
    else:
        effort = prepared_slot_work.prepare(row, execution=execution, slot_quantity=slot_quantity)
    if isinstance(effort, WorkRejection):
        return effort
    return original_duration(row["original"], effort=effort, point_proven=point_proven)


def slot_operation_types(rows, refs, work_types):
    """Each row's operation type, taken from its operation (``operation_type_identity``)."""
    result = {}
    for row in rows:
        ref, label = operation_type_identity(refs, work_types, row["original"]["operation"]["op_type_id"])
        result[row["operation_ref"]] = {"ref": ref, "label": label}
    return result
