"""The saved standard requirement, its actual allocation and coverage summaries."""

from collections import defaultdict
from typing import Any, Dict, List, Mapping, Optional, Tuple

from core.models.enums import OperationQuantityBasis, OperationRequirementRole, OperationSetupState, SourceType
from core.models.workbench_run_effort import hours_or_none

PREPARATION_METRIC_VERSION = "decision-preparation-v4"
PREPARATION_METRICS = (
    ("pending_setup_hours", "本次准备标准工时需求", "setup_standard_us", "pending", False),
    ("scheduled_setup_hours", "新安排准备标准工时", "setup_standard_us", "scheduled", True),
    ("unplanned_setup_hours", "其他未安排准备标准工时", "setup_standard_us", "unplanned", False),
    ("deferred_setup_hours", "缺料未安排准备标准工时", "setup_standard_us", "deferred", False),
    ("pending_processing_hours", "本次加工标准工时需求", "processing_standard_us", "pending", False),
    ("scheduled_processing_hours", "新安排加工标准工时", "processing_standard_us", "scheduled", False),
    ("unplanned_processing_hours", "其他未安排加工标准工时", "processing_standard_us", "unplanned", False),
    ("deferred_processing_hours", "缺料未安排加工标准工时", "processing_standard_us", "deferred", False),
)
#: 每道工序的标准工时（整数微秒）与分角色汇总里它们的公开小时键：行、汇总与持久层都是整数微秒，公开出口换一次小时。
_STANDARD_FIELDS = (
    ("setup_standard_us", "setup_standard_hours"),
    ("processing_standard_us", "processing_standard_hours"),
    ("required_standard_us", "required_standard_hours"),
)
#: 运行需求项照抄到工时账本行的字段；执行目标与剩余量取这一侧的执行投影（``_execution_fields``）。
_FIELDS = (
    "source",
    "quantity_basis",
    "target_quantity",
    "setup_standard_us",
    "processing_standard_us",
    "required_standard_us",
    "setup_state",
    "requirement_role",
    "external_cycle_us",
    "external_group_id",
    "external_merge_mode",
    "effort_basis",
)
ALLOCATIONS = ("new_schedule", "unplanned", "deferred", "retained", "execution", "completed", "external", "unknown")
_GROUPS = {
    "pending": ("new_schedule", "unplanned", "deferred", "unknown"),
    "scheduled": ("new_schedule", "unknown"),
    "unplanned": ("unplanned",),
    "deferred": ("deferred",),
}
_ROLES = (
    OperationRequirementRole.RETAINED.value,
    OperationRequirementRole.EXECUTION.value,
    OperationRequirementRole.COMPLETED.value,
)
_RUNTIME_ALLOCATIONS = (OperationRequirementRole.NEW_SCHEDULE.value,) + _ROLES
_NON_STANDARD_STATES = ("not_applicable", "retained_continuation")


def operation_allocation(runtime, *, arranged, source, deferred, available, closed_out=False):
    """Where one operation's work went on one side: the side's saved runtime requirement ``runtime`` (None when its
    ledger records none), whether the side ``arranged`` the operation, the operation's ``source`` there (the
    runtime's, else its arrangement's), and whether its batch had ``closed_out`` whole at that side's point in time.

    The one allocation rule of the decision, candidate and trial views. Without a side to read (``available`` False)
    the allocation is unknown. An unarranged operation whose batch closed out whole (``closed_out``) or whose saved
    requirement role is ``completed`` stays ``completed``; otherwise it is ``deferred`` when it waits for material
    and ``unplanned`` otherwise; an arranged one is external when its source is, otherwise the runtime's requirement
    role, unknown without one.
    """
    if not available:
        return "unknown"
    if not arranged:
        if closed_out or (
            runtime is not None and runtime["requirement_role"] == OperationRequirementRole.COMPLETED.value
        ):
            return OperationRequirementRole.COMPLETED.value
        return "deferred" if deferred else "unplanned"
    if source == SourceType.EXTERNAL.value:
        return "external"
    role = runtime["requirement_role"] if runtime is not None else None
    return role if role in _RUNTIME_ALLOCATIONS else "unknown"


def _execution_fields(execution) -> Dict[str, Any]:
    if execution is None:
        return {"execution_quantity_basis": None, "execution_target_quantity": None, "remaining_quantity": None}
    return {
        "execution_quantity_basis": execution["target_basis"],
        "execution_target_quantity": execution["target_quantity"],
        "remaining_quantity": execution["remaining_quantity"],
    }


def build_external_group_labels(entries) -> Dict[Tuple[str, str, Optional[str]], str]:
    """Map each real merged-external cycle key ``(batch_id, group_ref, piece_id)`` to a stable readable Chinese label
    ordered by earliest sequence (then ``group_ref``) within each ``(batch_id, piece_id)``."""
    first_seq: Dict[Tuple[str, str, Optional[str]], int] = {}
    for batch_id, group_ref, piece_id, seq in entries:
        if group_ref is None:
            continue
        key = (batch_id, group_ref, piece_id)
        if key not in first_seq or seq < first_seq[key]:
            first_seq[key] = seq
    by_scope: Dict[Tuple[str, Optional[str]], List[Tuple[int, str]]] = defaultdict(list)
    for (batch_id, group_ref, piece_id), seq in first_seq.items():
        by_scope[(batch_id, piece_id)].append((seq, group_ref))
    labels: Dict[Tuple[str, str, Optional[str]], str] = {}
    for (batch_id, piece_id), members in by_scope.items():
        members.sort()
        prefix = f"{batch_id} · 分件 {piece_id}" if piece_id is not None and piece_id != "" else batch_id
        for index, (_seq, group_ref) in enumerate(members, 1):
            labels[(batch_id, group_ref, piece_id)] = f"{prefix} · 外协组 {index}"
    return labels


def resolve_external_group_label(
    group_labels: Mapping[Tuple[str, str, Optional[str]], str],
    *,
    batch_id: str,
    group_ref: Optional[str],
    piece_id: Optional[str],
) -> Optional[str]:
    if group_ref is None:
        return None
    return group_labels[(batch_id, group_ref, piece_id)]


def with_external_group_label(effort: Mapping[str, Any], label: Optional[str]) -> Dict[str, Any]:
    return {**effort, "external_group_label": label}


def project_operation_effort(
    runtime,
    standard,
    *,
    allocation_state,
    source,
    execution: Optional[Mapping[str, Any]],
    evidence_source,
    source_available=True,
    external_group_label: Optional[str] = None,
) -> Dict[str, Any]:
    """The old standard remains visible without inventing a runtime split.

    execution is the operation's captured execution projection; every caller's execution snapshot covers its whole
    operation scope. Only an official plan's operation deleted before the run was admitted has none (``None``): the
    plan still names it, its execution at admission is unknown.
    """
    standard = standard or {
        "basis": "archived_operation_standard",
        "setup_standard_us": None,
        "unit_standard_us": None,
        "target_quantity": None,
        "remaining_quantity": None,
        "standard_total_us": None,
        "state": "unavailable",
        "reason": {"code": "standard_effort_missing", "message": "此来源未保存可核对的工序标准。"},
    }
    result: Dict[str, Any]
    if runtime is None:
        result = {field: None for field in _FIELDS}
        external = source_available and source == SourceType.EXTERNAL.value
        completed = source_available and execution is not None and execution["execution_state"] == "complete"
        result.update(
            source=source,
            quantity_basis=OperationQuantityBasis.UNKNOWN.value,
            **_execution_fields(execution),
            setup_state=(
                OperationSetupState.EXTERNAL.value
                if external
                else OperationSetupState.ALREADY_COMPLETED.value
                if completed
                else OperationSetupState.UNKNOWN.value
            ),
            requirement_role=OperationRequirementRole.COMPLETED.value if completed else "unknown",
            state="not_applicable" if external else "unavailable",
            data_gaps=(
                []
                if external
                else [
                    {
                        "field": "runtime_requirement",
                        "code": "runtime_requirement_missing" if source_available else "reference_required",
                        "message": "这条记录未分别保存准备和加工所需的标准工时。"
                        if source_available
                        else "此比较没有可用的对比基准安排。",
                    }
                ]
            ),
        )
    else:
        result = {field: runtime[field] for field in _FIELDS}
        result.update(_execution_fields(execution))
        result["data_gaps"] = runtime["data_gaps"]
        unknown = sum(result[field] is None for field, _key in _STANDARD_FIELDS)
        retained_continuation = (
            result["source"] != SourceType.EXTERNAL.value
            and unknown == 3
            and result["requirement_role"] == OperationRequirementRole.RETAINED.value
            and result["setup_state"] == OperationSetupState.RETAINED_IN_EXECUTION.value
            and not result["data_gaps"]
        )
        result["state"] = (
            "not_applicable"
            if result["source"] == SourceType.EXTERNAL.value
            else "retained_continuation"
            if retained_continuation
            else "unavailable"
            if unknown == 3
            else "partial"
            if unknown
            else "complete"
        )
    if (
        runtime is None
        and result["requirement_role"] == OperationRequirementRole.COMPLETED.value
        and allocation_state == "unknown"
    ):
        allocation_state = OperationRequirementRole.COMPLETED.value
    result.update(
        allocation_state=allocation_state,
        evidence_source=evidence_source,
        standard=standard,
        external_group_label=external_group_label,
    )
    return result


def metric_summary(rows, field, *, available=True):
    """The standard work of ``field`` (whole microseconds per row) over applicable ``rows``, summed exactly: ``value``
    and ``known_subtotal`` stay whole microseconds (``public_preparation_metrics`` publishes them in hours). Rows in
    ``_NON_STANDARD_STATES`` do not enter the standard-work denominator, and any remaining row whose value is None
    counts as unknown."""
    applicable = [row for row in rows if row["state"] not in _NON_STANDARD_STATES]
    known = [row[field] for row in applicable if row[field] is not None]
    total, unknown = len(applicable), len(applicable) - len(known)
    subtotal = sum(known)
    state = (
        "unavailable"
        if not available or unknown == total and unknown
        else "partial"
        if unknown
        else "not_applicable"
        if not applicable
        else "complete"
    )
    reason = (
        {"code": "reference_required", "message": "此比较没有可用的对比基准需求。"}
        if not available
        else {
            "code": "runtime_requirement_missing",
            "message": "部分工序未分别保存准备和加工所需的标准工时；已保存的工时与原工时定额分别列出。",
        }
        if unknown
        else None
    )
    return {
        "value": None if unknown or not available else subtotal,
        "known_subtotal": subtotal if available else None,
        "state": state,
        "known_count": total - unknown if available else 0,
        "unknown_count": unknown if available else total,
        "total_count": total,
        "scope": "full_admission",
        "metric_version": PREPARATION_METRIC_VERSION,
        "member_unit": "operation",
        "reason": reason,
        "covered_operation_refs": sorted(row["operation_ref"] for row in applicable if row[field] is not None)
        if available
        else [],
    }


def _internal(rows):
    return [row for row in rows if row["source"] != SourceType.EXTERNAL.value]


def _pending(internal):
    """The ``internal`` operations whose work went pending (``_GROUPS["pending"]``: newly scheduled, unplanned,
    deferred or of unknown allocation), in row order: the one member list of the pending standard hours and the
    demand."""
    return [row for row in internal if row["allocation_state"] in _GROUPS["pending"]]


def _demand(pending, *, available):
    return metric_summary(pending, "required_standard_us", available=available)


def _by_allocation(internal):
    return {name: [row for row in internal if row["allocation_state"] == name] for name in ALLOCATIONS}


def _metrics(internal, pending, by_allocation, *, available):
    """The preparation metrics (``PREPARATION_METRICS``) over the ``internal`` operations, their ``pending`` ones and
    their rows by allocation (``by_allocation``)."""
    selected_by_group = {}
    for group, allocations in _GROUPS.items():
        if group == "pending":
            selected_by_group[group] = pending
        elif not available and group in ("scheduled", "unplanned"):
            selected_by_group[group] = [
                row for row in internal if row["requirement_role"] in ("new_schedule", "unknown")
            ]
        else:
            selected = [row for name in allocations for row in by_allocation[name]]
            # A missing old runtime role cannot prove that an arranged operation was
            # newly scheduled; its unknown contribution remains in the scheduled view.
            if group == "scheduled":
                selected = [row for row in selected if row["allocation_state"] != "unknown" or row["arranged"]]
            selected_by_group[group] = selected
    values = {}
    for key, _label, field, group, _common in PREPARATION_METRICS:
        values[key] = metric_summary(selected_by_group[group], field, available=available)
        values[key]["coverage_groups"] = list(_GROUPS[group])
    return values


def preparation_metrics(rows, *, available=True):
    """The preparation metrics over ``rows`` alone, as ``preparation_summary`` reports them under ``metrics``, for a
    reader that takes none of its role totals, coverage or demand."""
    internal = _internal(rows)
    return _metrics(internal, _pending(internal), _by_allocation(internal), available=available)


def preparation_summary(rows, *, available=True):
    """Each internal permanent operation belongs to one actual allocation group."""
    internal = _internal(rows)
    pending = _pending(internal)
    by_allocation = _by_allocation(internal)
    roles = {}
    for role in _ROLES:
        selected = [row for row in rows if row["requirement_role"] == role]
        standard_rows = [row for row in selected if row["source"] != SourceType.EXTERNAL.value]
        roles[role] = {
            "count": len(selected),
            **{key: metric_summary(standard_rows, field, available=available) for field, key in _STANDARD_FIELDS},
        }
    coverage = {name: [row["operation_ref"] for row in by_allocation[name]] for name in ALLOCATIONS}
    return {
        "metrics": _metrics(internal, pending, by_allocation, available=available),
        "role_totals": roles,
        "coverage": coverage,
        "demand": _demand(pending, available=available),
    }


def preparation_demand(rows, *, available=True):
    """The work still to arrange over ``rows``: the required standard work (whole microseconds) of their pending
    internal operations (``_pending``), as ``preparation_summary`` reports it."""
    return _demand(_pending(_internal(rows)), available=available)


def preparation_delta(selected, previous):
    """``selected - previous`` of two preparation metrics in whole microseconds. Work demand over a different set of
    counted operations is a neutral change that keeps its actual difference; the same set with a zero difference is
    equal. ``public_preparation_delta`` publishes it in hours."""
    value, reference = selected["value"], previous["value"]
    same = (
        selected["total_count"] == previous["total_count"]
        and selected["covered_operation_refs"] == previous["covered_operation_refs"]
    )
    state = "unavailable" if value is None or reference is None else "comparable" if same else "different_coverage"
    difference = value - reference if value is not None and reference is not None else None
    result = {
        "value": difference,
        "state": state,
        "direction": "equal" if difference == 0 and same else "neutral",
        "reference_value": reference,
        "selected_value": value,
    }
    if state == "different_coverage":
        result["reason"] = {
            "code": "preparation_allocation_changed",
            "message": "两侧计入的工序不同，工时按各自范围汇总。",
        }
    return result


_COVERAGE_FIELDS = ("covered_batch_refs", "covered_operation_refs", "covered_resource_refs")
#: 一项准备工时汇总与一项差值里以整数微秒保存的数：公开出口各换一次小时。
_METRIC_US = ("value", "known_subtotal")
_DELTA_US = ("value", "reference_value", "selected_value")


def preparation_metric_hours(item):
    """One preparation metric (``metric_summary``) with its whole microseconds in public hours, every other field as
    it is, its member lists included."""
    return {name: hours_or_none(value) if name in _METRIC_US else value for name, value in item.items()}


def public_preparation_metric(item):
    """One preparation metric's public shape: its member reference lists stripped, its whole microseconds in hours;
    the scalar ``member_unit`` stays."""
    return {
        name: hours_or_none(value) if name in _METRIC_US else value
        for name, value in item.items()
        if name not in _COVERAGE_FIELDS
    }


def public_preparation_metrics(values):
    return {key: public_preparation_metric(item) for key, item in values.items()}


def public_preparation_roles(roles):
    return {
        role: {key: value if key == "count" else public_preparation_metric(value) for key, value in items.items()}
        for role, items in roles.items()
    }


def public_preparation_delta(delta):
    """One preparation difference (``preparation_delta``) with its exact whole-microsecond numbers in public hours."""
    return {name: hours_or_none(value) if name in _DELTA_US else value for name, value in delta.items()}
