"""Compact immutable structures for cached dashboard plan chassis and board payloads."""

from __future__ import annotations

from types import MappingProxyType
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from core.infrastructure.wire_codec import ProjectResponse, TaskDowntimeOverlapRow
from core.models.workbench_dashboard import empty_handling
from core.services.workbench.facts.zero_duration import point_event_dto
from core.shared.local_datetime import us_to_datetime, us_to_iso

_NO_OVERLAP = TaskDowntimeOverlapRow(0, 0, 0)
EMPTY_HANDLING_VIEW: Mapping[str, Any] = MappingProxyType(empty_handling())


class DashboardSegment(NamedTuple):
    """Compact frozen occupied segment on a dashboard task."""

    role: str
    start: str
    end: str
    machine_ref: Optional[str]
    machine_label: Optional[str]
    operator_ref: Optional[str]
    operator_label: Optional[str]


class DashboardTask(NamedTuple):
    """Compact immutable task combining projected fields and raw schedule columns consumed by dashboard views."""

    task_ref: str
    operation_ref: str
    batch_id: str
    seq: int
    op_code: str
    process_label: str
    source: str
    piece_id: Optional[str]
    quantity: Optional[int]
    remaining_quantity: Optional[int]
    batch_quantity: Optional[int]
    quantity_basis: Optional[str]
    quantity_reason: Optional[str]
    retention_reason: Optional[str]
    machine_id: Optional[str]
    machine_ref: Optional[str]
    machine_label: Optional[str]
    operator_ref: Optional[str]
    operator_label: Optional[str]
    supplier_ref: Optional[str]
    supplier_label: Optional[str]
    start_us: int
    end_us: int
    is_point_event: bool
    basis_unit_us: Optional[int]
    basis_quantity: Optional[int]
    occupied_segments: Tuple[DashboardSegment, ...]


class CompactDowntimeHits(NamedTuple):
    """Downtime overlap scan result referencing chassis tasks by integer index."""

    task_indices: Tuple[int, ...]
    response: ProjectResponse


class DashboardListEntry(NamedTuple):
    """Lightweight entry sufficient for list filtering, sorting, pagination and checked_item without full DTOs."""

    item_ref: str
    category: str
    subject: str
    handling: Optional[Dict[str, Any]]
    saved: Optional[Dict[str, Any]]
    anchor_ref: str
    source_state: str
    payload_key: Any


class CompactExecutionOp(NamedTuple):
    """Minimal live-operation fields required to project an actual-execution dashboard page item."""

    id: int
    op_code: str
    seq: int
    piece_id: Optional[str]
    source: str
    identity_active: bool
    batch_quantity: Optional[int]


class CompactBoardExecution(NamedTuple):
    """Compact execution facts retained on a cached ``DashboardBoard`` for page-level materialization."""

    operations: Dict[str, CompactExecutionOp]
    active_reports: Dict[str, Tuple[Dict[str, Any], ...]]


def make_string_interner() -> Callable[[Optional[str]], Optional[str]]:
    """Build-time local string interning pool released once chassis or board construction ends."""
    pool: Dict[str, str] = {}

    def intern(value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return pool.setdefault(value, value)

    return intern


def _intern_req(intern: Callable[[Optional[str]], Optional[str]], value: str) -> str:
    result = intern(value)
    assert result is not None
    return result


def _compact_segments(
    raw_segments: Sequence[Mapping[str, Any]],
    intern: Callable[[Optional[str]], Optional[str]],
) -> Tuple[DashboardSegment, ...]:
    if not raw_segments:
        return ()
    result: List[DashboardSegment] = []
    for seg in raw_segments:
        machine = seg["machine"]
        operator = seg["operator"]
        result.append(
            DashboardSegment(
                role=_intern_req(intern, seg["role"]),
                start=seg["start"],
                end=seg["end"],
                machine_ref=None if machine is None else intern(machine["ref"]),
                machine_label=None if machine is None else intern(machine["label"]),
                operator_ref=None if operator is None else intern(operator["ref"]),
                operator_label=None if operator is None else intern(operator["label"]),
            )
        )
    return tuple(result)


def compact_task(
    task: Mapping[str, Any],
    raw: Mapping[str, Any],
    intern: Callable[[Optional[str]], Optional[str]],
) -> DashboardTask:
    return DashboardTask(
        task_ref=_intern_req(intern, task["task_ref"]),
        operation_ref=_intern_req(intern, task["operation_ref"]),
        batch_id=_intern_req(intern, task["batch_id"]),
        seq=task["sequence"],
        op_code=_intern_req(intern, raw["op_code"]),
        process_label=_intern_req(intern, task["process_label"]),
        source=_intern_req(intern, raw["source"]),
        piece_id=intern(task["piece_id"]),
        quantity=task["quantity"],
        remaining_quantity=task["remaining_quantity"],
        batch_quantity=task["batch_quantity"],
        quantity_basis=intern(task["quantity_basis"]),
        quantity_reason=intern(task["quantity_reason"]),
        retention_reason=intern(task["retention_reason"]),
        machine_id=intern(raw["machine_id"]),
        machine_ref=intern(task["machine_ref"]),
        machine_label=intern(raw["machine_label"]),
        operator_ref=intern(task["operator_ref"]),
        operator_label=intern(raw["operator_label"]),
        supplier_ref=intern(task["supplier_ref"]),
        supplier_label=intern(task["supplier_label"]),
        start_us=raw["start_us"],
        end_us=raw["end_us"],
        is_point_event=bool(raw["is_point_event"]),
        basis_unit_us=raw["basis_unit_us"],
        basis_quantity=raw["basis_quantity"],
        occupied_segments=_compact_segments(task["occupied_segments"], intern),
    )


def compact_tasks_and_planned(
    tasks: Sequence[Mapping[str, Any]],
    task_rows: Sequence[Mapping[str, Any]],
    planned_tasks: Sequence[Mapping[str, Any]],
    planned_task_rows: Sequence[Mapping[str, Any]],
    intern: Callable[[Optional[str]], Optional[str]],
) -> Tuple[Tuple[DashboardTask, ...], Tuple[DashboardTask, ...]]:
    """Compact physical and planned-basis tasks, sharing identical instances whenever possible."""
    physical = tuple(compact_task(task, raw, intern) for task, raw in zip(tasks, task_rows))
    if planned_tasks is tasks and planned_task_rows is task_rows:
        return physical, physical
    by_raw_id = {id(raw): item for raw, item in zip(task_rows, physical)}
    planned: List[DashboardTask] = []
    for p_task, p_raw in zip(planned_tasks, planned_task_rows):
        existing = by_raw_id.get(id(p_raw))
        if existing is not None:
            planned.append(
                existing._replace(occupied_segments=()) if existing.occupied_segments else existing
            )
        else:
            planned.append(compact_task(p_task, p_raw, intern))
    return physical, tuple(planned)


def compact_downtime_response(response: ProjectResponse) -> ProjectResponse:
    """Intern zero-overlap rows inside ``ProjectResponse`` to avoid thousands of duplicate tuple instances."""
    overlaps = tuple(
        _NO_OVERLAP if row.union_overlap_us == 0 and row.hit_count == 0 else row
        for row in response.task_overlaps
    )
    return response._replace(task_overlaps=overlaps)


def segment_to_dto(seg: DashboardSegment) -> Dict[str, Any]:
    return {
        "role": seg.role,
        "start": seg.start,
        "end": seg.end,
        "machine": None if seg.machine_ref is None else {"ref": seg.machine_ref, "label": seg.machine_label},
        "operator": None if seg.operator_ref is None else {"ref": seg.operator_ref, "label": seg.operator_label},
    }


def task_to_analysis_dto(task: DashboardTask, *, plan_ref: str, batch_ref: str) -> Dict[str, Any]:
    """Reconstruct the public analysis task DTO for a page-sized slice of compact tasks."""
    start_iso = us_to_iso(task.start_us)
    end_iso = start_iso if task.is_point_event else us_to_iso(task.end_us)
    start_dt, end_dt = us_to_datetime(task.start_us), us_to_datetime(task.end_us)
    dto: Dict[str, Any] = {
        "task_ref": task.task_ref,
        "operation_ref": task.operation_ref,
        "plan_ref": plan_ref,
        "batch_id": task.batch_id,
        "sequence": task.seq,
        "process_label": task.process_label,
        "source": task.source,
        "piece_id": task.piece_id,
        "quantity": task.quantity,
        "remaining_quantity": task.remaining_quantity,
        "batch_quantity": task.batch_quantity,
        "quantity_basis": task.quantity_basis,
        "quantity_reason": task.quantity_reason,
        "retention_reason": task.retention_reason,
        "slot_quantity": None,
        "required_standard_hours": None,
        "machine_ref": task.machine_ref,
        "machine_label": task.machine_label,
        "operator_ref": task.operator_ref,
        "operator_label": task.operator_label,
        "supplier_ref": task.supplier_ref,
        "supplier_label": task.supplier_label,
        "start": start_iso,
        "end": end_iso,
        "occupied_segments": [segment_to_dto(seg) for seg in task.occupied_segments],
        "batch_ref": batch_ref,
        "span_hours": (end_dt - start_dt).total_seconds() / 3600,
    }
    if task.is_point_event:
        dto.update(point_event_dto())
    return dto


def task_downtime_dicts(task: DashboardTask, plan_ref: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    start_iso = us_to_iso(task.start_us)
    end_iso = start_iso if task.is_point_event else us_to_iso(task.end_us)
    task_dict = {
        "plan_ref": plan_ref,
        "task_ref": task.task_ref,
        "operation_ref": task.operation_ref,
        "machine_ref": task.machine_ref,
        "start": start_iso,
        "end": end_iso,
        "batch_id": task.batch_id,
        "process_label": task.process_label,
    }
    raw_dict = {
        "machine_id": task.machine_id,
        "source": task.source,
    }
    return task_dict, raw_dict


def task_actual_dicts(task: DashboardTask, plan_ref: Optional[str]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    start_iso = us_to_iso(task.start_us)
    end_iso = start_iso if task.is_point_event else us_to_iso(task.end_us)
    task_dict = {
        "plan_ref": plan_ref,
        "task_ref": task.task_ref,
        "operation_ref": task.operation_ref,
        "batch_id": task.batch_id,
        "process_label": task.process_label,
        "start": start_iso,
        "end": end_iso,
    }
    raw_dict = {
        "source": task.source,
        "start_us": task.start_us,
        "end_us": task.end_us,
        "basis_unit_us": task.basis_unit_us,
        "basis_quantity": task.basis_quantity,
    }
    return task_dict, raw_dict


def task_external_row(task: DashboardTask) -> Dict[str, Any]:
    return {
        "source": task.source,
        "operation_ref": task.operation_ref,
        "start_us": task.start_us,
        "end_us": task.end_us,
        "batch_id": task.batch_id,
        "piece_id": task.piece_id,
        "seq": task.seq,
        "op_code": task.op_code,
        "op_type_name": task.process_label,
        "supplier_ref": task.supplier_ref,
        "supplier_label": task.supplier_label,
    }


def task_delivery_row(task: DashboardTask) -> Dict[str, Any]:
    return {
        "task_ref": task.task_ref,
        "start_us": task.start_us,
        "end_us": task.end_us,
    }


def entry_identity(entry: DashboardListEntry) -> Dict[str, Any]:
    """Reconstruct the full 5-column ``WorkbenchDashboardItems`` identity dict from a compact list entry."""
    cat = entry.category
    anchor = entry.anchor_ref
    return {
        "item_ref": entry.item_ref,
        "category": cat,
        "batch_ref": anchor if cat in ("delivery", "material") else None,
        "task_ref": anchor if cat in ("actual", "downtime") else None,
        "outsourcing_ref": anchor if cat == "external" else None,
    }


def compact_execution_facts(
    execution_facts: Optional[Mapping[str, Any]],
    op_refs: FrozenSet[str],
) -> Optional[CompactBoardExecution]:
    """Retain only minimal per-operation fields and active reports needed to materialize listed actual items."""
    if execution_facts is None or not op_refs:
        return None
    intern = make_string_interner()
    raw_ops = execution_facts["operations"]
    raw_reports = execution_facts["active_reports"]
    operations: Dict[str, CompactExecutionOp] = {}
    active_reports: Dict[str, Tuple[Dict[str, Any], ...]] = {}
    for ref in op_refs:
        op = raw_ops[ref]
        operations[ref] = CompactExecutionOp(
            id=op["id"],
            op_code=_intern_req(intern, op["op_code"]),
            seq=op["seq"],
            piece_id=intern(op["piece_id"]),
            source=_intern_req(intern, op["source"]),
            identity_active=bool(op["identity_active"]),
            batch_quantity=op["batch_quantity"],
        )
        rows = raw_reports.get(ref)
        if rows:
            active_reports[ref] = tuple(rows)
    return CompactBoardExecution(operations=operations, active_reports=active_reports)


def single_op_execution_facts(board_exec: CompactBoardExecution, op_ref: str) -> Dict[str, Any]:
    """Build a single-operation execution facts dict for ``project_actual_operation`` on one page item."""
    op = board_exec.operations[op_ref]
    reports = board_exec.active_reports.get(op_ref)
    return {
        "plan": None,
        "operations": {
            op_ref: {
                "id": op.id,
                "op_code": op.op_code,
                "seq": op.seq,
                "piece_id": op.piece_id,
                "source": op.source,
                "operation_ref": op_ref,
                "identity_active": op.identity_active,
                "batch_quantity": op.batch_quantity,
            }
        },
        "active_loaded": frozenset((op_ref,)),
        "active_reports": {op_ref: reports} if reports else {},
        "reports": {},
        "voids": {},
        "current_tasks": {},
        "comparison_tasks": {},
        "latest_pauses": {},
        "finish_estimates": {},
        "effective_paused": frozenset(),
    }
