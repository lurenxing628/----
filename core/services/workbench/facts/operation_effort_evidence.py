"""Read saved runtime decomposition separately from archived work standards."""

from typing import Callable, NoReturn

from core.models.duration import standard_demand_us
from core.models.enums import (
    OperationEffortBasis,
    OperationQuantityBasis,
    OperationRequirementRole,
    OperationSetupState,
    SourceType,
)
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_RUN_RECORD_TASKS
from core.models.workbench_run_candidate import reference
from core.models.workbench_run_effort import RUNTIME_EFFORT_ITEM_KEYS
from core.shared.strict_parse import is_stored_number

from .candidate_values import bounded_size, corrupt

_DURATIONS = ("setup_standard_us", "processing_standard_us", "required_standard_us", "external_cycle_us")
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
    basis = OperationEffortBasis.RUNTIME_REQUIREMENT_V1.value
    if type(record) is not dict or record.get("effort_basis") != basis or type(record.get("items")) is not list:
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
        if type(item) is not dict or item.keys() != RUNTIME_EFFORT_ITEM_KEYS:
            on_corrupt()
        try:
            ref = reference(item["operation_ref"], stored=True)
        except WorkbenchCommandRejected:
            if on_corrupt is corrupt:
                raise
            on_corrupt()
        op_id = item["op_id"]
        if (
            ref in result
            or type(op_id) is not int
            or op_id < 1
            or item["source"] not in (SourceType.INTERNAL.value, SourceType.EXTERNAL.value)
            or item["effort_basis"] != basis
            or item["requirement_role"] not in roles
            or item["setup_state"] not in states
            or item["quantity_basis"] not in bases
            or item["execution_quantity_basis"] not in bases
            or (identities is not None and identities.get(ref) != op_id)
            or (known_identities is not None and ref in known_identities and known_identities[ref] != op_id)
        ):
            on_corrupt()
        for field in _DURATIONS:
            # Whole non-negative microseconds (setup + unit × quantity, or the external cycle).
            value = item[field]
            if value is not None and (type(value) is not int or value < 0):
                on_corrupt()
        for field in _QUANTITIES:
            # One entry's exact count, copied from the admitted batch quantity and execution projection.
            value = item[field]
            if value is not None and not is_stored_number(value, integer=True):
                on_corrupt()
        gaps = item["data_gaps"]
        if type(gaps) is not list or any(type(gap) is not dict for gap in gaps):
            on_corrupt()
        result[ref] = item
    return result


def archived_standard_effort(operation, execution):
    """Keep the existing standard/AJ-target projection distinct from runtime work.

    ``operation`` carries its stored ``source``, ``setup_us`` and ``unit_us`` (``NULL`` or whole non-negative
    microseconds by the table ``CHECK``); ``execution`` its ``target_quantity`` and ``remaining_quantity`` (None for an
    operation never arranged, ``_operation_standard``)."""
    setup, unit = operation["setup_us"], operation["unit_us"]
    target = execution["target_quantity"]
    internal = operation["source"] == SourceType.INTERNAL.value
    total = (
        standard_demand_us(setup, unit, target)
        if internal and setup is not None and unit is not None and type(target) is int
        else None
    )
    return {
        "basis": "archived_operation_standard",
        "setup_standard_us": setup if internal else None,
        "unit_standard_us": unit if internal else None,
        "target_quantity": target,
        "remaining_quantity": execution["remaining_quantity"],
        "standard_total_us": total,
        "state": "complete" if total is not None else "not_applicable" if not internal else "unavailable",
        "reason": None
        if total is not None
        else {
            "code": "external_cycle" if not internal else "standard_effort_missing",
            "message": "外协按周期安排。" if not internal else "归档工序标准工时或执行目标量缺失。",
        },
    }
