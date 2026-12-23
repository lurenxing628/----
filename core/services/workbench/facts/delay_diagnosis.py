"""Single kernel contributor and decoder for ``BIT_DELAY_DIAGNOSIS``.

Joins ``DeliveryRequest`` inside one ``ProjectFrame`` (always run outside SQLite transactions):
registers isolated ``DelaySources`` (with ``AnchorUs`` decoupled from ``req.Windows``), batch
``DelayTargets`` / ``DelayNodes`` / ``DelayNodeSegments`` / ``DelayPredecessors`` / ``DelayGates``,
and decodes the kernel's integer microsecond buckets, capacity proofs and Top-3 focuses into the
unified structured diagnosis payload.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

from core.infrastructure.wire_codec import (
    BIT_DELAY_DIAGNOSIS,
    DELAY_FOCUS_MACHINE,
    DELAY_FOCUS_OPERATOR,
    DELAY_FOCUS_PROCESS,
    DelayGateInputRow,
    DelayNodeInputRow,
    DelayNodeSegmentInputRow,
    DelayPredecessorInputRow,
    DelaySourceInputRow,
    DelaySourceMemberInputRow,
    DelayTargetInputRow,
    ProjectResponse,
)
from core.models.duration import DAY_US
from core.models.enums import DeliveryCompletionState, DeliveryRisk
from core.models.workbench_load_limits import MAX_CALENDAR_DATES

from .delay_diagnosis_copy import (
    attach_check_targets,
    build_actual_overdue_diagnosis,
    build_non_kernel_diagnosis,
    format_kernel_planned_diagnosis,
    needs_delay_diagnosis,
)
from .delivery_projection import DeliveryProjection
from .project_frame import ProjectFrame


@dataclass(frozen=True)
class DelayArrangementMeta:
    """Host metadata for one arrangement registered in ``ProjectFrame.arrangements``."""

    operation_ref: str
    label: str


@dataclass(frozen=True)
class DelaySourceMember:
    """One occupancy segment belonging to a ``DelaySource`` (isolated by ``source_idx``)."""

    operation_ref: str
    start_us: int
    end_us: int
    machine_key: Optional[str]
    operator_key: Optional[str]
    is_actual: bool
    label: str = ""


@dataclass(frozen=True)
class DelaySegmentResources:
    """Host-side permanent resource refs, display labels and public ``occupied_segments`` index."""

    machine_ref: Optional[str] = None
    machine_label: Optional[str] = None
    operator_ref: Optional[str] = None
    operator_label: Optional[str] = None
    segment_index: Optional[int] = None


@dataclass(frozen=True)
class DelayNodeSegmentSpec:
    """One resource segment of a ``DelayNodeSpec`` (actual report segment or planned reservation)."""

    start_us: int
    end_us: int
    machine_key: Optional[str]
    operator_key: Optional[str]
    is_actual: bool
    resources: DelaySegmentResources


@dataclass(frozen=True)
class DelayNodeSpec:
    """One operation node inside a batch's delay diagnosis target."""

    operation_ref: str
    label: str
    start_us: int
    end_us: int
    machine_key: Optional[str]
    operator_key: Optional[str]
    role: int
    urgent: bool
    predecessor_op_refs: Tuple[str, ...] = ()
    gates: Tuple[Tuple[int, int], ...] = ()
    group_key: Optional[str] = None
    work_us: Optional[int] = None
    first_start_us: Optional[int] = None
    segments: Tuple[DelayNodeSegmentSpec, ...] = ()
    source: str = "internal"
    machine_ref: Optional[str] = None
    machine_label: Optional[str] = None
    operator_ref: Optional[str] = None
    operator_label: Optional[str] = None
    task_ref: Optional[str] = None
    row_ref: Optional[str] = None
    report_ref: Optional[str] = None


@dataclass(frozen=True)
class _RegisteredSource:
    anchor_us: int
    members: Tuple[DelaySourceMember, ...]


@dataclass(frozen=True)
class _RegisteredTarget:
    dlv_batch_idx: int
    source_idx: int
    batch_ref: str
    basis: str
    nodes: Tuple[DelayNodeSpec, ...]
    missing: int
    deferred_ops: Tuple[Mapping[str, Any], ...]
    unplanned_ops: Tuple[Mapping[str, Any], ...]
    actual_candidates: Tuple[Tuple[int, Mapping[str, Any]], ...]
    unresolved_reason: Optional[str]


def _bounded_policy_days(min_us: int, max_us: int) -> Tuple[int, int]:
    """Compute a valid ``[first_day, last_day]`` calendar horizon capped at ``MAX_CALENDAR_DATES``."""
    first_day = min_us // DAY_US - 1
    last_day = (max_us - 1) // DAY_US if max_us > min_us else min_us // DAY_US
    if last_day - first_day + 1 > MAX_CALENDAR_DATES:
        last_day = first_day + MAX_CALENDAR_DATES - 1
    return first_day, last_day


class DelayDiagnosisRequest:
    """Batch collector for ``BIT_DELAY_DIAGNOSIS`` contributing to a shared ``ProjectFrame``."""

    def __init__(self) -> None:
        self._sources: List[_RegisteredSource] = []
        self._targets: List[_RegisteredTarget] = []
        self._machine_keys: Set[str] = set()
        self._operator_keys: Set[str] = set()
        self._arrangement_meta: Dict[int, DelayArrangementMeta] = {}
        self._segment_resources: Dict[Tuple[int, int], DelaySegmentResources] = {}

    @property
    def has_targets(self) -> bool:
        return bool(self._targets)

    @property
    def machine_keys(self) -> AbstractSet[str]:
        return self._machine_keys

    @property
    def operator_keys(self) -> AbstractSet[str]:
        return self._operator_keys

    def add_source(self, anchor_us: int, members: Sequence[DelaySourceMember]) -> int:
        """Register one isolated schedule source (e.g. one candidate or official plan) with its anchor."""
        for member in members:
            if member.machine_key is not None:
                self._machine_keys.add(member.machine_key)
            if member.operator_key is not None:
                self._operator_keys.add(member.operator_key)
        idx = len(self._sources)
        self._sources.append(_RegisteredSource(anchor_us=anchor_us, members=tuple(members)))
        return idx

    def add_target(
        self,
        *,
        dlv_batch_idx: int,
        source_idx: int,
        batch_ref: str,
        basis: str,
        nodes: Sequence[DelayNodeSpec],
        missing: int = 0,
        deferred_ops: Sequence[Mapping[str, Any]] = (),
        unplanned_ops: Sequence[Mapping[str, Any]] = (),
        actual_candidates: Sequence[Tuple[int, Mapping[str, Any]]] = (),
        unresolved_reason: Optional[str] = None,
    ) -> int:
        """Register one batch target linked to ``dlv_batch_idx`` and ``source_idx``."""
        ordered = tuple(sorted(nodes, key=lambda item: item.operation_ref))
        for node in ordered:
            if node.machine_key is not None:
                self._machine_keys.add(node.machine_key)
            if node.operator_key is not None:
                self._operator_keys.add(node.operator_key)
            for seg in node.segments:
                if seg.machine_key is not None:
                    self._machine_keys.add(seg.machine_key)
                if seg.operator_key is not None:
                    self._operator_keys.add(seg.operator_key)
        idx = len(self._targets)
        self._targets.append(
            _RegisteredTarget(
                dlv_batch_idx=dlv_batch_idx,
                source_idx=source_idx,
                batch_ref=batch_ref,
                basis=basis,
                nodes=ordered,
                missing=missing,
                deferred_ops=tuple(deferred_ops),
                unplanned_ops=tuple(unplanned_ops),
                actual_candidates=tuple(actual_candidates),
                unresolved_reason=unresolved_reason,
            )
        )
        return idx

    def contribute(self, frame: ProjectFrame) -> None:
        """Register ``BIT_DELAY_DIAGNOSIS`` tables and bounded policy days in ``frame``."""
        self._arrangement_meta = {}
        self._segment_resources = {}
        op_indices: Dict[str, int] = {}
        arr_cache: Dict[Tuple[int, int, int, Optional[str], Optional[str]], int] = {}

        def _register_arr(
            op_ref: str,
            start_us: int,
            end_us: int,
            machine_key: Optional[str],
            operator_key: Optional[str],
            meta: DelayArrangementMeta,
        ) -> int:
            op_idx = op_indices.setdefault(op_ref, len(op_indices))
            key = (start_us, end_us, op_idx, machine_key, operator_key)
            arr_idx = arr_cache.get(key)
            if arr_idx is None:
                arr_idx = frame.arrangement(start_us, end_us, op_idx, machine_key, operator_key)
                arr_cache[key] = arr_idx
                self._arrangement_meta[arr_idx] = meta
            return arr_idx

        delay_sources: List[DelaySourceInputRow] = []
        delay_source_members: List[DelaySourceMemberInputRow] = []
        min_us: Optional[int] = None
        max_us: Optional[int] = None

        for source in self._sources:
            min_us = source.anchor_us if min_us is None else min(min_us, source.anchor_us)
            max_us = source.anchor_us if max_us is None else max(max_us, source.anchor_us)
            delay_sources.append(DelaySourceInputRow(source.anchor_us, len(source.members)))
            for member in source.members:
                arr_idx = _register_arr(
                    member.operation_ref,
                    member.start_us,
                    member.end_us,
                    member.machine_key,
                    member.operator_key,
                    DelayArrangementMeta(
                        operation_ref=member.operation_ref,
                        label=member.label,
                    ),
                )
                delay_source_members.append(DelaySourceMemberInputRow(arr_idx, member.is_actual))

        delay_targets: List[DelayTargetInputRow] = []
        delay_nodes: List[DelayNodeInputRow] = []
        delay_node_segments: List[DelayNodeSegmentInputRow] = []
        delay_predecessors: List[DelayPredecessorInputRow] = []
        delay_gates: List[DelayGateInputRow] = []

        for target in self._targets:
            delay_targets.append(
                DelayTargetInputRow(
                    target.dlv_batch_idx,
                    target.source_idx,
                    len(target.nodes),
                    target.missing,
                )
            )
            pos_by_op = {node.operation_ref: local_idx for local_idx, node in enumerate(target.nodes)}
            group_ids: Dict[str, int] = {}
            for node in target.nodes:
                if min_us is None or node.start_us < min_us:
                    min_us = node.start_us
                if max_us is None or node.end_us > max_us:
                    max_us = node.end_us
                meta = DelayArrangementMeta(
                    operation_ref=node.operation_ref,
                    label=node.label,
                )
                arr_idx = _register_arr(
                    node.operation_ref,
                    node.start_us,
                    node.end_us,
                    node.machine_key,
                    node.operator_key,
                    meta,
                )
                self._segment_resources[(target.source_idx, arr_idx)] = DelaySegmentResources(
                    node.machine_ref,
                    node.machine_label,
                    node.operator_ref,
                    node.operator_label,
                )
                local_preds = [
                    DelayPredecessorInputRow(pos_by_op[pred_ref])
                    for pred_ref in node.predecessor_op_refs
                    if pred_ref in pos_by_op and pos_by_op[pred_ref] != pos_by_op[node.operation_ref]
                ]
                delay_predecessors.extend(local_preds)
                local_gates = [DelayGateInputRow(kind, release_us) for kind, release_us in node.gates]
                delay_gates.extend(local_gates)
                if node.group_key is not None:
                    group_plus_one = group_ids.setdefault(node.group_key, len(group_ids) + 1)
                else:
                    group_plus_one = 0
                for seg in node.segments:
                    seg_arr_idx = _register_arr(
                        node.operation_ref,
                        seg.start_us,
                        seg.end_us,
                        seg.machine_key,
                        seg.operator_key,
                        meta,
                    )
                    self._segment_resources[(target.source_idx, seg_arr_idx)] = seg.resources
                    delay_node_segments.append(DelayNodeSegmentInputRow(seg_arr_idx, seg.is_actual))
                delay_nodes.append(
                    DelayNodeInputRow(
                        arrangement_idx=arr_idx,
                        pred_count=len(local_preds),
                        gate_count=len(local_gates),
                        group_plus_one=group_plus_one,
                        role=node.role,
                        urgent=node.urgent,
                        has_work=node.work_us is not None,
                        work_us=0 if node.work_us is None else node.work_us,
                        has_first_start=node.first_start_us is not None,
                        first_start_us=0 if node.first_start_us is None else node.first_start_us,
                        seg_count=len(node.segments),
                    )
                )

        assert min_us is not None and max_us is not None
        first_day, last_day = _bounded_policy_days(min_us, max_us)
        frame.policy_days(first_day, last_day)
        frame.add(
            BIT_DELAY_DIAGNOSIS,
            delay_sources=delay_sources,
            delay_source_members=delay_source_members,
            delay_targets=delay_targets,
            delay_nodes=delay_nodes,
            delay_node_segments=delay_node_segments,
            delay_predecessors=delay_predecessors,
            delay_gates=delay_gates,
        )

    def decode(
        self,
        response: ProjectResponse,
        delivery_projection: DeliveryProjection,
    ) -> DelayDiagnosisProjection:
        """Decode the kernel's ``delay_*`` tables into per-target structured diagnosis dicts."""
        bucket_cursor = 0
        proof_cursor = 0
        focus_cursor = 0
        member_cursor = 0

        results_by_target: Dict[int, Dict[str, Any]] = {}
        for res in response.delay_results:
            target = self._targets[res.target_idx]
            buckets = response.delay_buckets[bucket_cursor : bucket_cursor + res.bucket_count]
            bucket_cursor += res.bucket_count
            proofs = response.delay_proofs[proof_cursor : proof_cursor + res.proof_count]
            proof_cursor += res.proof_count
            focuses = response.delay_focuses[focus_cursor : focus_cursor + res.focus_count]
            focus_cursor += res.focus_count

            focus_members: List[List[Union[DelayArrangementMeta, DelayNodeSpec]]] = []
            for focus in focuses:
                raw_members = response.delay_focus_members[member_cursor : member_cursor + focus.member_count]
                member_cursor += focus.member_count
                if focus.kind in (DELAY_FOCUS_MACHINE, DELAY_FOCUS_OPERATOR):
                    resolved: List[Union[DelayArrangementMeta, DelayNodeSpec]] = [
                        self._arrangement_meta[mem.index] for mem in raw_members
                    ]
                elif focus.kind == DELAY_FOCUS_PROCESS:
                    resolved = [target.nodes[mem.index] for mem in raw_members]
                else:
                    resolved = []
                focus_members.append(resolved)

            row = delivery_projection.row(target.dlv_batch_idx)
            verdict = delivery_projection.verdicts[target.dlv_batch_idx]
            if not needs_delay_diagnosis(row):
                continue

            if (
                row["completion_state"] == DeliveryCompletionState.COMPLETE.value
                and row["risk"] == DeliveryRisk.OVERDUE.value
                and row["delivery_source"] == "planned"
            ):
                focus_resources = [
                    self._segment_resources[(target.source_idx, focus.arrangement_idx)] for focus in focuses
                ]
                diag = format_kernel_planned_diagnosis(
                    basis=target.basis,
                    batch_ref=target.batch_ref,
                    delay_us=verdict.delay_us,
                    result=res,
                    buckets=buckets,
                    proofs=proofs,
                    focuses=focuses,
                    focus_members_by_focus=focus_members,
                    nodes=target.nodes,
                    focus_resources_by_focus=focus_resources,
                )
            elif (
                row["completion_state"] == DeliveryCompletionState.COMPLETE.value
                and row["risk"] == DeliveryRisk.OVERDUE.value
                and row["delivery_source"] in ("completed_actual", "closed_out_actual")
            ):
                matched_by_op: Dict[str, Mapping[str, Any]] = {}
                for fin_us, meta in target.actual_candidates:
                    if fin_us == verdict.finish_us:
                        op_ref = meta["operation_ref"]
                        if op_ref not in matched_by_op:
                            matched_by_op[op_ref] = meta
                focus_ops = [matched_by_op[op_ref] for op_ref in sorted(matched_by_op)]
                diag = build_actual_overdue_diagnosis(
                    basis=target.basis,
                    delay_us=verdict.delay_us,
                    finish_text=row["planned_finish"],
                    actual_basis="closed_out" if row["delivery_source"] == "closed_out_actual" else "fixed",
                    batch_ref=target.batch_ref,
                    focus_ops=focus_ops,
                )
            else:
                diag = build_non_kernel_diagnosis(
                    row,
                    basis=target.basis,
                    deferred_ops=target.deferred_ops,
                    unplanned_ops=target.unplanned_ops,
                    unresolved_reason=target.unresolved_reason,
                )
            if diag is not None:
                results_by_target[target.dlv_batch_idx] = diag

        return DelayDiagnosisProjection(results_by_target)


@dataclass(frozen=True)
class DelayDiagnosisProjection:
    """Decoded structured delay diagnosis payloads keyed by ``dlv_batch_idx``."""

    by_batch_idx: Mapping[int, Dict[str, Any]]

    def stored(self, dlv_batch_idx: int) -> Optional[Dict[str, Any]]:
        """Persisted-ready structured diagnosis (without ``check_targets``), or None when on-time."""
        return self.by_batch_idx.get(dlv_batch_idx)

    def public(
        self,
        dlv_batch_idx: int,
        *,
        carrier: str,
        nav_context: Mapping[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Public Contract B diagnosis DTO with dynamic ``check_targets`` attached."""
        return attach_check_targets(
            self.by_batch_idx.get(dlv_batch_idx),
            carrier=carrier,
            nav_context=nav_context,
        )
