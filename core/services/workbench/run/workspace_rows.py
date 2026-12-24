"""Compact immutable task/unplanned rows for cached candidate and reference workspace bases."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple, Union

from core.services.workbench.facts.zero_duration import overlaps, point_event_dto


class WorkspaceResource(NamedTuple):
    ref: str
    label: str

    def to_dict(self) -> Dict[str, str]:
        return {"ref": self.ref, "label": self.label}


class WorkspaceGap(NamedTuple):
    field: str
    code: str
    message: str

    def to_dict(self) -> Dict[str, str]:
        return {"field": self.field, "code": self.code, "message": self.message}


class WorkspaceSegment(NamedTuple):
    role: str
    start_dt: datetime
    end_dt: datetime
    machine: Optional[WorkspaceResource]
    operator: Optional[WorkspaceResource]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "role": self.role,
            "start": self.start_dt.isoformat(),
            "end": self.end_dt.isoformat(),
            "machine": None if self.machine is None else self.machine.to_dict(),
            "operator": None if self.operator is None else self.operator.to_dict(),
        }


class WorkspaceExecution(NamedTuple):
    target_quantity: Optional[int]
    known_completed_quantity: Optional[int]
    remaining_quantity: Optional[int]
    execution_state: Optional[str]
    data_quality: Optional[str]
    target_basis: Optional[str]
    extended: bool = False
    first_actual_start: Optional[str] = None
    confirmed_finish: Optional[str] = None
    unknown_record_count: Optional[int] = None
    records_complete: Optional[bool] = None
    quantity_complete: Optional[bool] = None
    completion_basis: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "target_quantity": self.target_quantity,
            "known_completed_quantity": self.known_completed_quantity,
            "remaining_quantity": self.remaining_quantity,
            "execution_state": self.execution_state,
            "data_quality": self.data_quality,
            "target_basis": self.target_basis,
        }
        if self.extended:
            result["first_actual_start"] = self.first_actual_start
            result["confirmed_finish"] = self.confirmed_finish
            result["unknown_record_count"] = self.unknown_record_count
            result["records_complete"] = self.records_complete
            result["quantity_complete"] = self.quantity_complete
            result["completion_basis"] = self.completion_basis
        return result


class WorkspaceStandardEffort(NamedTuple):
    basis: str
    setup_standard_hours: Optional[float]
    unit_standard_hours: Optional[float]
    target_quantity: Optional[int]
    remaining_quantity: Optional[int]
    standard_total_hours: Optional[float]
    state: str
    reason: Optional[Tuple[str, str]]
    has_evidence_source: bool
    evidence_source: Optional[Tuple[Tuple[str, Any], ...]]

    def to_dict(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "basis": self.basis,
            "setup_standard_hours": self.setup_standard_hours,
            "unit_standard_hours": self.unit_standard_hours,
            "target_quantity": self.target_quantity,
            "remaining_quantity": self.remaining_quantity,
            "standard_total_hours": self.standard_total_hours,
            "state": self.state,
            "reason": None if self.reason is None else {"code": self.reason[0], "message": self.reason[1]},
        }
        if self.has_evidence_source:
            result["evidence_source"] = None if self.evidence_source is None else dict(self.evidence_source)
        return result


class WorkspaceEffort(NamedTuple):
    source: Optional[str]
    quantity_basis: Optional[str]
    target_quantity: Optional[int]
    setup_standard_hours: Optional[float]
    processing_standard_hours: Optional[float]
    required_standard_hours: Optional[float]
    setup_state: Optional[str]
    requirement_role: Optional[str]
    external_cycle_days: Optional[float]
    external_group_id: Optional[str]
    external_group_label: Optional[str]
    external_merge_mode: Optional[str]
    effort_basis: Optional[str]
    execution_quantity_basis: Optional[str]
    execution_target_quantity: Optional[int]
    remaining_quantity: Optional[int]
    data_gaps: Tuple[WorkspaceGap, ...]
    state: str
    allocation_state: str
    evidence_source: Optional[Tuple[Tuple[str, Any], ...]]
    standard: WorkspaceStandardEffort

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "quantity_basis": self.quantity_basis,
            "target_quantity": self.target_quantity,
            "setup_standard_hours": self.setup_standard_hours,
            "processing_standard_hours": self.processing_standard_hours,
            "required_standard_hours": self.required_standard_hours,
            "setup_state": self.setup_state,
            "requirement_role": self.requirement_role,
            "external_cycle_days": self.external_cycle_days,
            "external_group_id": self.external_group_id,
            "external_group_label": self.external_group_label,
            "external_merge_mode": self.external_merge_mode,
            "effort_basis": self.effort_basis,
            "execution_quantity_basis": self.execution_quantity_basis,
            "execution_target_quantity": self.execution_target_quantity,
            "remaining_quantity": self.remaining_quantity,
            "data_gaps": [gap.to_dict() for gap in self.data_gaps],
            "state": self.state,
            "allocation_state": self.allocation_state,
            "evidence_source": None if self.evidence_source is None else dict(self.evidence_source),
            "standard": self.standard.to_dict(),
        }


class CandidateTaskRow(NamedTuple):
    operation_ref: str
    batch_ref: str
    batch_label: str
    part_label: str
    sequence: int
    process_label: str
    source: str
    supplier: Optional[WorkspaceResource]
    piece_id: Optional[str]
    quantity: Optional[int]
    batch_quantity: int
    due_date: Optional[str]
    due_state: str
    due_issue: Optional[str]
    execution_at_generation: Optional[WorkspaceExecution]
    data_gaps: Tuple[WorkspaceGap, ...]
    process_type_ref: Optional[str]
    process_type_label: Optional[str]
    row_ref: str
    is_point: bool
    retention_reason: Optional[str]
    machine: Optional[WorkspaceResource]
    operator: Optional[WorkspaceResource]
    occupied_machine_refs: Tuple[str, ...]
    occupied_operator_refs: Tuple[str, ...]
    occupied_segments: Tuple[WorkspaceSegment, ...]
    operation_effort: WorkspaceEffort
    start_dt: datetime
    end_dt: datetime
    history_bounds: Tuple[Tuple[datetime, datetime], ...]

    def overlaps_window(self, start: datetime, end: datetime) -> bool:
        return overlaps(self.start_dt, self.end_dt, start, end) or any(
            seg_start < end and seg_end > start for seg_start, seg_end in self.history_bounds
        )

    def sort_key(self, sort: str) -> Tuple[Any, ...]:
        if sort == "sequence":
            return self.sequence, self.operation_ref
        if sort == "start":
            return self.start_dt, self.operation_ref
        return self.end_dt, self.operation_ref

    def to_dict(self) -> Dict[str, Any]:
        task: Dict[str, Any] = {
            "operation_ref": self.operation_ref,
            "batch_ref": self.batch_ref,
            "batch_label": self.batch_label,
            "part_label": self.part_label,
            "sequence": self.sequence,
            "process_label": self.process_label,
            "source": self.source,
            "supplier": None if self.supplier is None else self.supplier.to_dict(),
            "piece_id": self.piece_id,
            "quantity": self.quantity,
            "batch_quantity": self.batch_quantity,
            "due_date": self.due_date,
            "due_state": self.due_state,
            "due_issue": self.due_issue,
            "execution_at_generation": (
                None if self.execution_at_generation is None else self.execution_at_generation.to_dict()
            ),
            "data_gaps": [gap.to_dict() for gap in self.data_gaps],
            "process_type_ref": self.process_type_ref,
            "process_type_label": self.process_type_label,
            "row_ref": self.row_ref,
            "start": self.start_dt.isoformat(),
            "end": self.end_dt.isoformat(),
            "retention_reason": self.retention_reason,
            "machine": None if self.machine is None else self.machine.to_dict(),
            "operator": None if self.operator is None else self.operator.to_dict(),
            "occupied_machine_refs": list(self.occupied_machine_refs),
            "occupied_operator_refs": list(self.occupied_operator_refs),
            "occupied_segments": [seg.to_dict() for seg in self.occupied_segments],
            "operation_effort": self.operation_effort.to_dict(),
        }
        if self.is_point:
            task.update(point_event_dto())
        return task


class ReferenceTaskRow(NamedTuple):
    operation_ref: str
    batch_ref: str
    batch_label: str
    part_label: str
    sequence: int
    process_label: str
    source: str
    supplier: Optional[WorkspaceResource]
    piece_id: Optional[str]
    quantity: Optional[int]
    batch_quantity: int
    due_date: Optional[str]
    due_state: str
    due_issue: Optional[str]
    execution_at_generation: Optional[WorkspaceExecution]
    data_gaps: Tuple[WorkspaceGap, ...]
    process_type_ref: Optional[str]
    process_type_label: Optional[str]
    row_ref: str
    is_point: bool
    elapsed_hours: float
    effective_processing_hours: Optional[float]
    retention_reason: Optional[str]
    plan_ref: str
    task_ref: str
    official_version: int
    basis_kind: str
    machine: Optional[WorkspaceResource]
    operator: Optional[WorkspaceResource]
    occupied_machine_refs: Tuple[str, ...]
    occupied_operator_refs: Tuple[str, ...]
    occupied_segments: Tuple[WorkspaceSegment, ...]
    operation_effort: WorkspaceEffort
    start_dt: datetime
    end_dt: datetime

    def overlaps_window(self, start: datetime, end: datetime) -> bool:
        return overlaps(self.start_dt, self.end_dt, start, end) or any(
            seg.start_dt < end and seg.end_dt > start for seg in self.occupied_segments
        )

    def to_dict(self) -> Dict[str, Any]:
        task: Dict[str, Any] = {
            "operation_ref": self.operation_ref,
            "batch_ref": self.batch_ref,
            "batch_label": self.batch_label,
            "part_label": self.part_label,
            "sequence": self.sequence,
            "process_label": self.process_label,
            "source": self.source,
            "supplier": None if self.supplier is None else self.supplier.to_dict(),
            "piece_id": self.piece_id,
            "quantity": self.quantity,
            "batch_quantity": self.batch_quantity,
            "due_date": self.due_date,
            "due_state": self.due_state,
            "due_issue": self.due_issue,
            "execution_at_generation": (
                None if self.execution_at_generation is None else self.execution_at_generation.to_dict()
            ),
            "data_gaps": [gap.to_dict() for gap in self.data_gaps],
            "process_type_ref": self.process_type_ref,
            "process_type_label": self.process_type_label,
            "row_ref": self.row_ref,
            "start": self.start_dt.isoformat(),
            "end": self.end_dt.isoformat(),
            "elapsed_hours": self.elapsed_hours,
            "effective_processing_hours": self.effective_processing_hours,
            "retention_reason": self.retention_reason,
            "plan_ref": self.plan_ref,
            "task_ref": self.task_ref,
            "official_version": self.official_version,
            "basis_kind": self.basis_kind,
            "machine": None if self.machine is None else self.machine.to_dict(),
            "operator": None if self.operator is None else self.operator.to_dict(),
            "occupied_machine_refs": list(self.occupied_machine_refs),
            "occupied_operator_refs": list(self.occupied_operator_refs),
            "occupied_segments": [seg.to_dict() for seg in self.occupied_segments],
            "operation_effort": self.operation_effort.to_dict(),
        }
        if self.is_point:
            task.update(point_event_dto())
        return task


class WorkspaceUnplannedRow(NamedTuple):
    operation_ref: str
    batch_ref: str
    batch_label: str
    part_label: str
    sequence: int
    process_label: str
    source: str
    supplier: Optional[WorkspaceResource]
    piece_id: Optional[str]
    quantity: Optional[int]
    batch_quantity: int
    due_date: Optional[str]
    due_state: str
    due_issue: Optional[str]
    execution_at_generation: Optional[WorkspaceExecution]
    data_gaps: Tuple[WorkspaceGap, ...]
    process_type_ref: Optional[str]
    process_type_label: Optional[str]
    status: str
    reason: Tuple[str, str]
    operation_effort: WorkspaceEffort

    def sequence_order(self) -> Tuple[int, str]:
        return self.sequence, self.operation_ref

    def to_dict(self) -> Dict[str, Any]:
        return {
            "operation_ref": self.operation_ref,
            "batch_ref": self.batch_ref,
            "batch_label": self.batch_label,
            "part_label": self.part_label,
            "sequence": self.sequence,
            "process_label": self.process_label,
            "source": self.source,
            "supplier": None if self.supplier is None else self.supplier.to_dict(),
            "piece_id": self.piece_id,
            "quantity": self.quantity,
            "batch_quantity": self.batch_quantity,
            "due_date": self.due_date,
            "due_state": self.due_state,
            "due_issue": self.due_issue,
            "execution_at_generation": (
                None if self.execution_at_generation is None else self.execution_at_generation.to_dict()
            ),
            "data_gaps": [gap.to_dict() for gap in self.data_gaps],
            "process_type_ref": self.process_type_ref,
            "process_type_label": self.process_type_label,
            "row_ref": None,
            "status": self.status,
            "reason": {"code": self.reason[0], "message": self.reason[1]},
            "occupied_machine_refs": [],
            "occupied_operator_refs": [],
            "occupied_segments": [],
            "operation_effort": self.operation_effort.to_dict(),
        }


class WorkspaceRowInterner:
    """Build-time local interning table released immediately after compact base construction."""

    def __init__(self) -> None:
        self._strings: Dict[str, str] = {}
        self._resources: Dict[Tuple[str, str], WorkspaceResource] = {}
        self._ref_tuples: Dict[Tuple[str, ...], Tuple[str, ...]] = {}
        self._gaps: Dict[Tuple[str, str, str], WorkspaceGap] = {}
        self._gap_tuples: Dict[Tuple[WorkspaceGap, ...], Tuple[WorkspaceGap, ...]] = {}
        self._executions: Dict[WorkspaceExecution, WorkspaceExecution] = {}
        self._evidence_sources: Dict[Tuple[Tuple[str, Any], ...], Tuple[Tuple[str, Any], ...]] = {}
        self._standards: Dict[WorkspaceStandardEffort, WorkspaceStandardEffort] = {}
        self._efforts: Dict[WorkspaceEffort, WorkspaceEffort] = {}
        self._reasons: Dict[Tuple[str, str], Tuple[str, str]] = {}

    def intern_str(self, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cached = self._strings.get(value)
        if cached is None:
            self._strings[value] = value
            return value
        return cached

    def intern_req_str(self, value: str) -> str:
        cached = self._strings.get(value)
        if cached is None:
            self._strings[value] = value
            return value
        return cached

    def intern_resource(self, raw: Optional[Mapping[str, Any]]) -> Optional[WorkspaceResource]:
        if raw is None:
            return None
        ref = self.intern_req_str(raw["ref"])
        label = self.intern_req_str(raw["label"])
        key = (ref, label)
        cached = self._resources.get(key)
        if cached is None:
            cached = WorkspaceResource(ref, label)
            self._resources[key] = cached
        return cached

    def intern_ref_tuple(self, refs: Sequence[str]) -> Tuple[str, ...]:
        if not refs:
            return ()
        key = tuple(self.intern_req_str(ref) for ref in refs)
        cached = self._ref_tuples.get(key)
        if cached is None:
            self._ref_tuples[key] = key
            return key
        return cached

    def intern_reason(self, raw: Mapping[str, Any]) -> Tuple[str, str]:
        key = (self.intern_req_str(raw["code"]), self.intern_req_str(raw["message"]))
        cached = self._reasons.get(key)
        if cached is None:
            self._reasons[key] = key
            return key
        return cached

    def intern_gaps(self, raw_gaps: Sequence[Mapping[str, Any]]) -> Tuple[WorkspaceGap, ...]:
        if not raw_gaps:
            return ()
        items: List[WorkspaceGap] = []
        for raw in raw_gaps:
            key = (
                self.intern_req_str(raw["field"]),
                self.intern_req_str(raw["code"]),
                self.intern_req_str(raw["message"]),
            )
            cached_gap = self._gaps.get(key)
            if cached_gap is None:
                cached_gap = WorkspaceGap(*key)
                self._gaps[key] = cached_gap
            items.append(cached_gap)
        tuple_key = tuple(items)
        cached_tuple = self._gap_tuples.get(tuple_key)
        if cached_tuple is None:
            self._gap_tuples[tuple_key] = tuple_key
            return tuple_key
        return cached_tuple

    def intern_execution(self, raw: Optional[Mapping[str, Any]], *, extended: bool) -> Optional[WorkspaceExecution]:
        if raw is None:
            return None
        if extended:
            entry = WorkspaceExecution(
                target_quantity=raw["target_quantity"],
                known_completed_quantity=raw["known_completed_quantity"],
                remaining_quantity=raw["remaining_quantity"],
                execution_state=self.intern_str(raw["execution_state"]),
                data_quality=self.intern_str(raw["data_quality"]),
                target_basis=self.intern_str(raw["target_basis"]),
                extended=True,
                first_actual_start=self.intern_str(raw["first_actual_start"]),
                confirmed_finish=self.intern_str(raw["confirmed_finish"]),
                unknown_record_count=raw["unknown_record_count"],
                records_complete=raw["records_complete"],
                quantity_complete=raw["quantity_complete"],
                completion_basis=self.intern_str(raw["completion_basis"]),
            )
        else:
            entry = WorkspaceExecution(
                target_quantity=raw["target_quantity"],
                known_completed_quantity=raw["known_completed_quantity"],
                remaining_quantity=raw["remaining_quantity"],
                execution_state=self.intern_str(raw["execution_state"]),
                data_quality=self.intern_str(raw["data_quality"]),
                target_basis=self.intern_str(raw["target_basis"]),
            )
        cached = self._executions.get(entry)
        if cached is None:
            self._executions[entry] = entry
            return entry
        return cached

    def intern_evidence_source(self, raw: Optional[Mapping[str, Any]]) -> Optional[Tuple[Tuple[str, Any], ...]]:
        if raw is None:
            return None
        items = tuple(
            (
                self.intern_req_str(key),
                self.intern_req_str(value) if type(value) is str else value,
            )
            for key, value in raw.items()
        )
        cached = self._evidence_sources.get(items)
        if cached is None:
            self._evidence_sources[items] = items
            return items
        return cached

    def intern_standard(self, raw: Mapping[str, Any]) -> WorkspaceStandardEffort:
        raw_reason = raw["reason"]
        has_evidence = "evidence_source" in raw
        entry = WorkspaceStandardEffort(
            basis=self.intern_req_str(raw["basis"]),
            setup_standard_hours=raw["setup_standard_hours"],
            unit_standard_hours=raw["unit_standard_hours"],
            target_quantity=raw["target_quantity"],
            remaining_quantity=raw["remaining_quantity"],
            standard_total_hours=raw["standard_total_hours"],
            state=self.intern_req_str(raw["state"]),
            reason=None if raw_reason is None else self.intern_reason(raw_reason),
            has_evidence_source=has_evidence,
            evidence_source=self.intern_evidence_source(raw["evidence_source"]) if has_evidence else None,
        )
        cached = self._standards.get(entry)
        if cached is None:
            self._standards[entry] = entry
            return entry
        return cached

    def intern_effort(self, raw: Mapping[str, Any]) -> WorkspaceEffort:
        entry = WorkspaceEffort(
            source=self.intern_str(raw["source"]),
            quantity_basis=self.intern_str(raw["quantity_basis"]),
            target_quantity=raw["target_quantity"],
            setup_standard_hours=raw["setup_standard_hours"],
            processing_standard_hours=raw["processing_standard_hours"],
            required_standard_hours=raw["required_standard_hours"],
            setup_state=self.intern_str(raw["setup_state"]),
            requirement_role=self.intern_str(raw["requirement_role"]),
            external_cycle_days=raw["external_cycle_days"],
            external_group_id=self.intern_str(raw["external_group_id"]),
            external_group_label=self.intern_str(raw["external_group_label"]),
            external_merge_mode=self.intern_str(raw["external_merge_mode"]),
            effort_basis=self.intern_str(raw["effort_basis"]),
            execution_quantity_basis=self.intern_str(raw["execution_quantity_basis"]),
            execution_target_quantity=raw["execution_target_quantity"],
            remaining_quantity=raw["remaining_quantity"],
            data_gaps=self.intern_gaps(raw["data_gaps"]),
            state=self.intern_req_str(raw["state"]),
            allocation_state=self.intern_req_str(raw["allocation_state"]),
            evidence_source=self.intern_evidence_source(raw["evidence_source"]),
            standard=self.intern_standard(raw["standard"]),
        )
        cached = self._efforts.get(entry)
        if cached is None:
            self._efforts[entry] = entry
            return entry
        return cached

    def intern_segments(self, raw_segments: Sequence[Mapping[str, Any]]) -> Tuple[WorkspaceSegment, ...]:
        if not raw_segments:
            return ()
        return tuple(
            WorkspaceSegment(
                role=self.intern_req_str(seg["role"]),
                start_dt=datetime.fromisoformat(seg["start"]),
                end_dt=datetime.fromisoformat(seg["end"]),
                machine=self.intern_resource(seg["machine"]),
                operator=self.intern_resource(seg["operator"]),
            )
            for seg in raw_segments
        )

    def pack_candidate_task(
        self,
        row: Mapping[str, Any],
        effort_dto: Mapping[str, Any],
        *,
        interval: Tuple[datetime, datetime],
        history_bounds: Tuple[Tuple[datetime, datetime], ...],
    ) -> CandidateTaskRow:
        start_dt, end_dt = interval
        return CandidateTaskRow(
            operation_ref=row["operation_ref"],
            batch_ref=self.intern_req_str(row["batch_ref"]),
            batch_label=self.intern_req_str(row["batch_label"]),
            part_label=self.intern_req_str(row["part_label"]),
            sequence=row["sequence"],
            process_label=self.intern_req_str(row["process_label"]),
            source=self.intern_req_str(row["source"]),
            supplier=self.intern_resource(row["supplier"]),
            piece_id=self.intern_str(row["piece_id"]),
            quantity=row["quantity"],
            batch_quantity=row["batch_quantity"],
            due_date=self.intern_str(row["due_date"]),
            due_state=self.intern_req_str(row["due_state"]),
            due_issue=self.intern_str(row["due_issue"]),
            execution_at_generation=self.intern_execution(row["execution_at_generation"], extended=False),
            data_gaps=self.intern_gaps(row["data_gaps"]),
            process_type_ref=self.intern_str(row["process_type_ref"]),
            process_type_label=self.intern_str(row["process_type_label"]),
            row_ref=row["row_ref"],
            is_point="event_kind" in row,
            retention_reason=self.intern_str(row["retention_reason"]),
            machine=self.intern_resource(row["machine"]),
            operator=self.intern_resource(row["operator"]),
            occupied_machine_refs=self.intern_ref_tuple(row["occupied_machine_refs"]),
            occupied_operator_refs=self.intern_ref_tuple(row["occupied_operator_refs"]),
            occupied_segments=self.intern_segments(row["occupied_segments"]),
            operation_effort=self.intern_effort(effort_dto),
            start_dt=start_dt,
            end_dt=end_dt,
            history_bounds=history_bounds,
        )

    def pack_reference_task(
        self,
        row: Mapping[str, Any],
        effort_dto: Mapping[str, Any],
        *,
        interval: Tuple[datetime, datetime],
    ) -> ReferenceTaskRow:
        start_dt, end_dt = interval
        return ReferenceTaskRow(
            operation_ref=row["operation_ref"],
            batch_ref=self.intern_req_str(row["batch_ref"]),
            batch_label=self.intern_req_str(row["batch_label"]),
            part_label=self.intern_req_str(row["part_label"]),
            sequence=row["sequence"],
            process_label=self.intern_req_str(row["process_label"]),
            source=self.intern_req_str(row["source"]),
            supplier=self.intern_resource(row["supplier"]),
            piece_id=self.intern_str(row["piece_id"]),
            quantity=row["quantity"],
            batch_quantity=row["batch_quantity"],
            due_date=self.intern_str(row["due_date"]),
            due_state=self.intern_req_str(row["due_state"]),
            due_issue=self.intern_str(row["due_issue"]),
            execution_at_generation=self.intern_execution(row["execution_at_generation"], extended=True),
            data_gaps=self.intern_gaps(row["data_gaps"]),
            process_type_ref=self.intern_str(row["process_type_ref"]),
            process_type_label=self.intern_str(row["process_type_label"]),
            row_ref=row["row_ref"],
            is_point="event_kind" in row,
            elapsed_hours=row["elapsed_hours"],
            effective_processing_hours=row["effective_processing_hours"],
            retention_reason=self.intern_str(row["retention_reason"]),
            plan_ref=self.intern_req_str(row["plan_ref"]),
            task_ref=row["task_ref"],
            official_version=row["official_version"],
            basis_kind=self.intern_req_str(row["basis_kind"]),
            machine=self.intern_resource(row["machine"]),
            operator=self.intern_resource(row["operator"]),
            occupied_machine_refs=self.intern_ref_tuple(row["occupied_machine_refs"]),
            occupied_operator_refs=self.intern_ref_tuple(row["occupied_operator_refs"]),
            occupied_segments=self.intern_segments(row["occupied_segments"]),
            operation_effort=self.intern_effort(effort_dto),
            start_dt=start_dt,
            end_dt=end_dt,
        )

    def pack_unplanned(
        self,
        row: Mapping[str, Any],
        effort_dto: Mapping[str, Any],
    ) -> WorkspaceUnplannedRow:
        return WorkspaceUnplannedRow(
            operation_ref=row["operation_ref"],
            batch_ref=self.intern_req_str(row["batch_ref"]),
            batch_label=self.intern_req_str(row["batch_label"]),
            part_label=self.intern_req_str(row["part_label"]),
            sequence=row["sequence"],
            process_label=self.intern_req_str(row["process_label"]),
            source=self.intern_req_str(row["source"]),
            supplier=self.intern_resource(row["supplier"]),
            piece_id=self.intern_str(row["piece_id"]),
            quantity=row["quantity"],
            batch_quantity=row["batch_quantity"],
            due_date=self.intern_str(row["due_date"]),
            due_state=self.intern_req_str(row["due_state"]),
            due_issue=self.intern_str(row["due_issue"]),
            execution_at_generation=self.intern_execution(row["execution_at_generation"], extended=False),
            data_gaps=self.intern_gaps(row["data_gaps"]),
            process_type_ref=self.intern_str(row["process_type_ref"]),
            process_type_label=self.intern_str(row["process_type_label"]),
            status=self.intern_req_str(row["status"]),
            reason=self.intern_reason(row["reason"]),
            operation_effort=self.intern_effort(effort_dto),
        )


def compact_task_span(
    tasks: Sequence[Union[CandidateTaskRow, ReferenceTaskRow]],
) -> Optional[Dict[str, str]]:
    if not tasks:
        return None
    min_start = tasks[0].start_dt
    max_end = tasks[0].end_dt
    for row in tasks:
        if row.start_dt < min_start:
            min_start = row.start_dt
        if row.end_dt > max_end:
            max_end = row.end_dt
        for seg in row.occupied_segments:
            if seg.start_dt < min_start:
                min_start = seg.start_dt
            if seg.end_dt > max_end:
                max_end = seg.end_dt
    return {"start": min_start.isoformat(), "end": max_end.isoformat()}
