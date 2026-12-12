"""Read saved runtime decomposition separately from archived work standards."""

from typing import Callable, NoReturn

from core.algorithm_contracts.operation_effort import RUNTIME_REQUIREMENT_BASIS
from core.models.enums import OperationQuantityBasis, OperationRequirementRole, OperationSetupState, SourceType
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_RUN_RECORD_TASKS
from core.models.workbench_run_candidate import reference
from core.shared.strict_parse import is_exact_non_negative_number, is_stored_number

from .candidate_values import bounded_size, corrupt

_HOURS = ("setup_standard_hours", "processing_standard_hours", "required_standard_hours", "external_cycle_days")
_QUANTITIES = ("target_quantity", "remaining_quantity", "execution_target_quantity")


def saved_operation_efforts(
    record,
    *,
    identities=None,
    known_identities=None,
    on_corrupt: Callable[[], NoReturn] = corrupt,
):
    """A missing historical ledger stays missing; malformed identities reject it.

    ``identities`` enforces strict membership plus ``op_id`` match (every saved item must belong to it);
    ``known_identities`` checks ``op_id`` only for refs present in it, allowing wider source ledgers."""
    if record is None:
        return {}
    if type(record) is not dict or record.get("effort_basis") != RUNTIME_REQUIREMENT_BASIS or type(record.get("items")) is not list:
        on_corrupt()
    try:
        bounded_size(len(record["items"]), MAX_RUN_RECORD_TASKS)
    except WorkbenchCommandRejected:
        if on_corrupt is corrupt:
            raise
        on_corrupt()
    result = {}
    roles = {item.value for item in OperationRequirementRole}
    states = {item.value for item in OperationSetupState}
    bases = {item.value for item in OperationQuantityBasis}
    for item in record["items"]:
        if type(item) is not dict:
            on_corrupt()
        try:
            ref = reference(item.get("operation_ref"), stored=True)
        except WorkbenchCommandRejected:
            if on_corrupt is corrupt:
                raise
            on_corrupt()
        op_id = item.get("op_id")
        if (ref in result or type(op_id) is not int or op_id < 1 or item.get("source") not in (SourceType.INTERNAL.value, SourceType.EXTERNAL.value)
                or item.get("effort_basis") != RUNTIME_REQUIREMENT_BASIS or item.get("requirement_role") not in roles
                or item.get("setup_state") not in states or item.get("quantity_basis") not in bases
                or item.get("execution_quantity_basis", OperationQuantityBasis.UNKNOWN.value) not in bases
                or (identities is not None and identities.get(ref) != op_id)
                or (known_identities is not None and ref in known_identities and known_identities[ref] != op_id)):
            on_corrupt()
        for field in _HOURS:
            # Derived (quantity × unit hours + setup): finite and non-negative, not one entry's upper bound.
            value = item.get(field)
            if value is not None and not is_exact_non_negative_number(value):
                on_corrupt()
        for field in _QUANTITIES:
            # One entry's exact count, copied from the admitted batch quantity and execution projection.
            value = item.get(field)
            if value is not None and not is_stored_number(value, integer=True):
                on_corrupt()
        gaps = item.get("data_gaps")
        if type(gaps) is not list or any(type(gap) is not dict for gap in gaps):
            on_corrupt()
        result[ref] = item
    return result


def archived_standard_effort(operation, execution):
    """Keep the existing standard/AJ-target projection distinct from runtime work."""
    raw_setup, raw_unit = operation.get("setup_hours"), operation.get("unit_hours")
    setup = raw_setup if is_exact_non_negative_number(raw_setup) else None
    unit = raw_unit if is_exact_non_negative_number(raw_unit) else None
    target = execution.get("target_quantity")
    internal = operation.get("source") == SourceType.INTERNAL.value
    total = setup + unit * target if internal and setup is not None and unit is not None and type(target) is int else None
    return {"basis": "archived_operation_standard", "setup_standard_hours": setup if internal else None,
            "unit_standard_hours": unit if internal else None, "target_quantity": target, "remaining_quantity": execution.get("remaining_quantity"),
            "standard_total_hours": total, "state": "complete" if total is not None else "not_applicable" if not internal else "unavailable",
            "reason": None if total is not None else {"code": "external_cycle" if not internal else "standard_effort_missing",
                "message": "外协按周期安排。" if not internal else "归档工序标准工时或执行目标量缺失。"}}
