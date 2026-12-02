"""Saved trial requirement lineage; geometry never manufactures runtime work."""

from core.algorithm_contracts.operation_effort import RUNTIME_REQUIREMENT_BASIS
from core.models.enums import OperationRequirementRole, OperationSetupState, SourceType
from core.services.workbench.facts.candidate_facts import operation_type_identity
from core.services.workbench.facts.operation_effort_evidence import saved_operation_efforts
from core.services.workbench.facts.plan_closeout import is_valid_completed_execution
from core.services.workbench.facts.trial_origin import invalid_trial_snapshot

from .arrangements import same_arrangement


def retained_role(execution_state):
    """保留行的角色只看本工序建稿受理时的台账四态：合并外协组的整组实绩锚不代表组内未报工成员已开工。"""
    if execution_state == "complete":
        return OperationRequirementRole.COMPLETED.value
    if execution_state == "unreported":
        return OperationRequirementRole.RETAINED.value
    return OperationRequirementRole.EXECUTION.value  # 台账另两态 started、partial：本工序已有报工、尚未完工


def _retained(value, execution):
    role = retained_role(execution["execution_state"])
    state = (OperationSetupState.EXTERNAL.value if value["source"] == SourceType.EXTERNAL.value
             else OperationSetupState.ALREADY_COMPLETED.value if role == OperationRequirementRole.COMPLETED.value
             else OperationSetupState.RETAINED_IN_EXECUTION.value
             if role == OperationRequirementRole.EXECUTION.value and value["setup_standard_hours"] is not None
             else value["setup_state"])
    updates = {
        "execution_target_quantity": execution["target_quantity"],
        "execution_quantity_basis": execution["target_basis"],
        "remaining_quantity": execution["remaining_quantity"],
        "requirement_role": role,
        "setup_state": state,
    }
    if is_valid_completed_execution(execution):
        updates["data_gaps"] = []
    return dict(value, **updates)


def _closed_out_unarranged(value, execution):
    external = value["source"] == SourceType.EXTERNAL.value
    updates = {
        "requirement_role": OperationRequirementRole.COMPLETED.value,
        "setup_state": OperationSetupState.EXTERNAL.value if external else OperationSetupState.ALREADY_COMPLETED.value,
        "execution_target_quantity": execution["target_quantity"],
        "execution_quantity_basis": execution["target_basis"],
        "remaining_quantity": 0,
        "data_gaps": [],
    }
    if not external:
        updates.update(
            setup_standard_hours=0.0,
            processing_standard_hours=0.0,
            required_standard_hours=0.0,
        )
    return dict(value, **updates)


def operation_effort_ledger(rows, admission, *, before_efforts, closed_out_refs):
    """Collect source records or actual committed slot records, once per operation.

    ``before_efforts`` is the source's ledger admitted by operation. Returns the ledger as a draft stores it (None
    when neither the source nor any slot records one) and the same records by operation: each was admitted when it
    was collected, a retained one is built from an admitted source record.
    """
    source = admission["source"]["operation_effort"]
    current_items = [row["current"]["operation_effort"] for row in rows if "operation_effort" in row["current"]]
    current = saved_operation_efforts({"effort_basis": RUNTIME_REQUIREMENT_BASIS, "items": current_items},
                                      identities={row["operation_ref"]: row["original"]["operation"]["id"] for row in rows},
                                      on_corrupt=invalid_trial_snapshot)
    arranged = {row["operation_ref"] for row in rows}
    items = []
    for ref, item in before_efforts.items():
        if ref in arranged:
            continue
        if ref in closed_out_refs:
            items.append(_closed_out_unarranged(item, admission["execution"][ref]))
        elif item["requirement_role"] != OperationRequirementRole.COMPLETED.value:
            items.append(item)
    for row in rows:
        value = current.get(row["operation_ref"])
        if value is None and (row["original"].get("execution_anchor") is not None
                              or same_arrangement(row["current"], row["original"]["arrangement"])):
            original_value = before_efforts.get(row["operation_ref"])
            value = (_retained(original_value, admission["execution"][row["operation_ref"]])
                     if original_value is not None else None)
        if value is not None:
            if value["op_id"] != row["original"]["operation"]["id"]:
                invalid_trial_snapshot()
            items.append(value)
    admitted = {item["operation_ref"]: item for item in items}
    if source is None and not items:
        return None, admitted
    return {"effort_basis": RUNTIME_REQUIREMENT_BASIS, "items": items}, admitted


def slot_operation_types(rows, refs, work_types):
    """Each row's operation type, taken from its operation (``operation_type_identity``)."""
    result = {}
    for row in rows:
        ref, label = operation_type_identity(refs, work_types, row["original"]["operation"]["op_type_id"])
        result[row["operation_ref"]] = {"ref": ref, "label": label}
    return result
