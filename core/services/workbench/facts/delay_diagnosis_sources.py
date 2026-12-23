"""Shared evidence builders mapping run, official-plan, trial and report archives into ``DelayDiagnosisRequest``.

Stays strictly within the read-only facts layer (zero imports of ``core.algorithms`` or
``core.services.scheduler``).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time
from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from core.infrastructure.wire_codec import (
    DELAY_GATE_FIXED,
    DELAY_GATE_MATERIAL,
    DELAY_GATE_PAUSE,
    DELAY_GATE_READY,
    DELAY_MISSING_EFFORT,
    DELAY_MISSING_EXECUTION,
    DELAY_MISSING_RELEASE,
    DELAY_MISSING_TOPOLOGY,
    DELAY_ROLE_ACTUAL,
    DELAY_ROLE_CONTINUATION,
    DELAY_ROLE_EXTERNAL,
    DELAY_ROLE_EXTERNAL_ACTUAL,
    DELAY_ROLE_EXTERNAL_FIXED,
    DELAY_ROLE_PAUSED,
    DELAY_ROLE_PLANNED,
    DELAY_ROLE_RETAINED,
    DELAY_ROLE_WIP_UNPROVEN,
    OCC_ROLE_ACTUAL,
    OCC_ROLE_OUTSIDE_ACTUAL,
    OCC_ROLE_TRIAL_ACTUAL,
)
from core.models.batch import RUSH_BATCH_PRIORITIES
from core.models.calendar_periods import PeriodFactsCache
from core.models.enums import RetentionReason, ScheduleBasisKind, SourceType
from core.models.workbench_piece_adoption import PieceAdoptionBlocked
from core.models.workbench_preflight import admit_run_window
from core.models.workbench_run_effort import OperationEffort
from core.shared.local_datetime import datetime_to_us, us_to_datetime
from core.shared.stored_dates import stored_day

from .archived_calendar import ArchivedCalendar, captured_calendar_tables
from .arrangement_segments import (
    ArrangementSegment,
    HistorySegment,
    arrangement_segments,
    has_public_segments,
)
from .calendar_inputs import CalendarContextEncoder, CalendarRows, unread_calendar_encoder
from .candidate_delivery import ClosedOutDelivery
from .delay_diagnosis import (
    DelayDiagnosisProjection,
    DelayDiagnosisRequest,
    DelayNodeSegmentSpec,
    DelayNodeSpec,
    DelaySegmentResources,
    DelaySourceMember,
)
from .delivery_projection import DeliveryProjection, DeliveryRequest, DeliveryTask
from .gantt_graph import frozen_process_relations
from .history_documents import FrozenSegment
from .plan_closeout import is_valid_completed_execution
from .project_frame import ProjectFrame
from .trial_source_candidate import CandidateTrialSource
from .trial_source_official import OfficialTrialSource

_RETAINED_REASONS = frozenset(
    (
        RetentionReason.HOLD_WINDOW.value,
        RetentionReason.BATCH_PINNED.value,
        RetentionReason.BASELINE_FILL.value,
        RetentionReason.REPORT_PROTECTED.value,
    )
)

_PROVEN_WORK_ROLES = frozenset(
    (
        DELAY_ROLE_PLANNED,
        DELAY_ROLE_PAUSED,
        DELAY_ROLE_RETAINED,
    )
)

_ACTUAL_OCC_ROLES = frozenset(
    (
        OCC_ROLE_TRIAL_ACTUAL,
        OCC_ROLE_OUTSIDE_ACTUAL,
        OCC_ROLE_ACTUAL,
    )
)

_CALENDAR_CAPTURE_TABLES = (
    "WorkbenchCalendarDefaults",
    "WorkCalendar",
    "OperatorCalendar",
    "WorkbenchOperatorProfiles",
    "WorkbenchShiftProfiles",
    "WorkbenchShiftPatternDays",
)


def _day_start_us(day: date) -> int:
    return datetime_to_us(datetime.combine(day, time.min))


def _op_label(seq: Any, process_label: Optional[str], piece_id: Optional[str] = None) -> str:
    base = f"第{seq}序 {process_label or '工序'}"
    return f"{base}（件 {piece_id}）" if piece_id else base


def _pause_release_us(paused_at_iso: Optional[str], last_seg_end_us: Optional[int]) -> Optional[int]:
    if not paused_at_iso:
        return None
    paused_us = datetime_to_us(datetime.fromisoformat(paused_at_iso))
    return paused_us if last_seg_end_us is None else max(paused_us, last_seg_end_us)


def _exit_report_ref(execution: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Return ``report_ref`` of the latest completion report matching ``max(actual_end)``."""
    if execution is None:
        return None
    reports = execution.get("reports") or ()
    best_key: Optional[Tuple[int, bool, int]] = None
    best_ref: Optional[str] = None
    for idx, rep in enumerate(reports):
        end_raw = rep.get("actual_end")
        if not end_raw:
            continue
        end_us = datetime_to_us(datetime.fromisoformat(end_raw))
        start_raw = rep.get("actual_start")
        is_positive = bool(start_raw) and end_us > datetime_to_us(datetime.fromisoformat(start_raw))
        key = (end_us, is_positive, idx)
        if best_key is None or key > best_key:
            best_key = key
            best_ref = rep.get("report_ref")
    return best_ref


def _actual_meta(
    op_ref: str,
    label: str,
    *,
    task_ref: Optional[str] = None,
    report_ref: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "operation_ref": op_ref,
        "label": label,
        "task_ref": task_ref,
        "report_ref": report_ref,
    }


def _node_role_from_run(
    *,
    source: str,
    retention_reason: str,
    is_actual: bool,
    is_paused: bool,
    is_fixed_external: bool,
) -> int:
    if source == SourceType.EXTERNAL.value:
        if is_actual:
            return DELAY_ROLE_EXTERNAL_ACTUAL
        if is_fixed_external or retention_reason == RetentionReason.GROUP_DERIVED.value:
            return DELAY_ROLE_EXTERNAL_FIXED
        return DELAY_ROLE_EXTERNAL
    if is_actual:
        return DELAY_ROLE_ACTUAL
    if retention_reason == RetentionReason.WIP_CONTINUATION.value:
        return DELAY_ROLE_CONTINUATION
    if is_paused:
        return DELAY_ROLE_PAUSED
    if retention_reason in _RETAINED_REASONS:
        return DELAY_ROLE_RETAINED
    return DELAY_ROLE_PLANNED


def _merged_external_group_key_from_effort(
    source: str,
    effort: Optional[Mapping[str, Any]],
    piece_id: Optional[str],
) -> Optional[str]:
    if source != SourceType.EXTERNAL.value or effort is None:
        return None
    if effort.get("external_merge_mode") == "merged" and effort.get("external_group_id"):
        return f"{effort['external_group_id']}:{piece_id}"
    return None


def run_process_relations(facts: Any) -> Tuple[Dict[str, List[str]], int]:
    """Process predecessor refs for all archived operations of ``facts``."""
    try:
        relations = frozen_process_relations(
            facts.tables["BatchOperations"],
            facts.tables["Batches"],
            facts.operation_refs,
        )
        return relations, 0
    except PieceAdoptionBlocked:
        return {}, DELAY_MISSING_TOPOLOGY


def _expand_task_segments(
    task: Mapping[str, Any],
    interval: Tuple[datetime, datetime],
    segments: Sequence[ArrangementSegment],
    *,
    key_by_ref: Mapping[Tuple[str, str], str],
    is_actual_op: bool,
) -> Tuple[Tuple[DelayNodeSegmentSpec, ...], Optional[int]]:
    """Convert one task's typed ``ArrangementSegment`` sequence into kernel segments and max actual end_us."""
    if task["source"] != SourceType.INTERNAL.value:
        return (), None
    public_segments = has_public_segments(segments)
    specs: List[DelayNodeSegmentSpec] = []
    last_actual_end: Optional[int] = None
    for seg in segments:
        s_us = datetime_to_us(seg.start)
        e_us = datetime_to_us(seg.end)
        m_info = seg.machine
        o_info = seg.operator
        m_ref = m_info["ref"] if m_info is not None else None
        m_label = m_info["label"] if m_info is not None else None
        o_ref = o_info["ref"] if o_info is not None else None
        o_label = o_info["label"] if o_info is not None else None
        m_key = key_by_ref.get(("machine", m_ref)) if m_ref else None
        o_key = key_by_ref.get(("operator", o_ref)) if o_ref else None
        is_actual = seg.role == "actual"
        if is_actual and (last_actual_end is None or e_us > last_actual_end):
            last_actual_end = e_us
        specs.append(
            DelayNodeSegmentSpec(
                s_us,
                e_us,
                m_key,
                o_key,
                is_actual,
                resources=DelaySegmentResources(
                    m_ref,
                    m_label,
                    o_ref,
                    o_label,
                    segment_index=seg.index if public_segments else None,
                ),
            )
        )
    has_planned = any(not spec.is_actual for spec in specs)
    if not is_actual_op and not has_planned and interval[1] >= interval[0]:
        m_info = task["machine"]
        o_info = task["operator"]
        m_ref = m_info["ref"] if m_info is not None else None
        m_label = m_info["label"] if m_info is not None else None
        o_ref = o_info["ref"] if o_info is not None else None
        o_label = o_info["label"] if o_info is not None else None
        specs.append(
            DelayNodeSegmentSpec(
                datetime_to_us(interval[0]),
                datetime_to_us(interval[1]),
                key_by_ref.get(("machine", m_ref)) if m_ref else None,
                key_by_ref.get(("operator", o_ref)) if o_ref else None,
                False,
                resources=DelaySegmentResources(m_ref, m_label, o_ref, o_label, segment_index=None),
            )
        )
    return tuple(specs), last_actual_end


def _run_source_members(
    tasks: Sequence[Mapping[str, Any]],
    intervals: Mapping[str, Tuple[datetime, datetime]],
    segments_by_row: Mapping[str, Sequence[ArrangementSegment]],
    *,
    key_by_ref: Mapping[Tuple[str, str], str],
    actual_op_refs: AbstractSet[str],
    extra_actual_members: Sequence[DelaySourceMember] = (),
) -> Tuple[List[DelaySourceMember], Dict[str, Tuple[Tuple[DelayNodeSegmentSpec, ...], Optional[int]]]]:
    """Build source occupancy members and per-op expanded segments for one candidate/official side."""
    members: List[DelaySourceMember] = list(extra_actual_members)
    segs_by_op: Dict[str, Tuple[Tuple[DelayNodeSegmentSpec, ...], Optional[int]]] = {}
    for task in tasks:
        row_ref = task["row_ref"]
        op_ref = task["operation_ref"]
        interval = intervals[row_ref]
        specs, last_actual_end = _expand_task_segments(
            task,
            interval,
            segments_by_row[row_ref],
            key_by_ref=key_by_ref,
            is_actual_op=op_ref in actual_op_refs,
        )
        segs_by_op[op_ref] = (specs, last_actual_end)
        label = _op_label(task["sequence"], task.get("process_label"), task.get("piece_id"))
        for spec in specs:
            if spec.end_us <= spec.start_us:
                continue
            members.append(
                DelaySourceMember(
                    operation_ref=op_ref,
                    start_us=spec.start_us,
                    end_us=spec.end_us,
                    machine_key=spec.machine_key,
                    operator_key=spec.operator_key,
                    is_actual=spec.is_actual,
                    label=label,
                )
            )
    return members, segs_by_op


def _unarranged_actual_source_members(
    facts: Any,
    occupied_by_op: Mapping[str, Sequence[Tuple[datetime, datetime, Dict[str, str], Dict[str, str]]]],
    covered_op_refs: Set[str],
    *,
    key_by_ref: Mapping[Tuple[str, str], str],
) -> List[DelaySourceMember]:
    """Every valid historical actual segment of operations not carried by the candidate's own tasks.

    Covers outside-scope completed actuals, paused unscheduled history segments, and closed-out actuals
    so the kernel never issues false ``sufficient_capacity`` proofs against real resource occupancy.
    """
    members: List[DelaySourceMember] = []
    for op_ref in sorted(occupied_by_op):
        if op_ref in covered_op_refs:
            continue
        segments = occupied_by_op[op_ref]
        if not segments:
            continue
        op = facts.operation(op_ref)
        label = _op_label(op["seq"], op["op_type_name"], op["piece_id"])
        for start_dt, end_dt, machine, operator in segments:
            members.append(
                DelaySourceMember(
                    operation_ref=op_ref,
                    start_us=datetime_to_us(start_dt),
                    end_us=datetime_to_us(end_dt),
                    machine_key=key_by_ref.get(("machine", machine["ref"])),
                    operator_key=key_by_ref.get(("operator", operator["ref"])),
                    is_actual=True,
                    label=label,
                )
            )
    return members


def _work_us_for_run_op(
    role: int,
    op: Mapping[str, Any],
    effort_item: Optional[Mapping[str, Any]],
) -> Optional[int]:
    if role not in _PROVEN_WORK_ROLES or op["source"] != SourceType.INTERNAL.value:
        return None
    if effort_item is not None:
        req_us = effort_item.get("required_standard_us")
        if type(req_us) is int and req_us >= 0:
            return req_us
    return None


def _run_node_gates(
    *,
    ready_us: Optional[int],
    disp_row: Optional[Mapping[str, Any]],
    execution: Optional[Mapping[str, Any]],
    last_actual_end: Optional[int],
    pred_refs: Sequence[str],
    in_batch_op_refs: Set[str],
    facts: Any,
) -> Tuple[Tuple[int, int], ...]:
    gates: List[Tuple[int, int]] = []
    if ready_us is not None:
        gates.append((DELAY_GATE_READY, ready_us))
    if disp_row is not None:
        mat_date = disp_row.get("material_ready_date")
        if mat_date:
            mat_day = stored_day(mat_date)
            if mat_day is not None:
                gates.append((DELAY_GATE_MATERIAL, _day_start_us(mat_day)))
    if execution is not None and execution.get("open_pause") is not None:
        release = _pause_release_us(execution["open_pause"].get("paused_at"), last_actual_end)
        if release is not None:
            gates.append((DELAY_GATE_PAUSE, release))
    for pred_ref in pred_refs:
        if pred_ref in in_batch_op_refs:
            continue
        pred_exec = facts.execution.get(pred_ref)
        if pred_exec is not None and pred_exec.get("confirmed_finish"):
            gates.append((DELAY_GATE_FIXED, datetime_to_us(datetime.fromisoformat(pred_exec["confirmed_finish"]))))
    return tuple(gates)


def closed_out_actual_candidates(
    facts: Any,
    closed_out: ClosedOutDelivery,
) -> Dict[str, Tuple[Tuple[int, Mapping[str, Any]], ...]]:
    """Build per-batch closed-out actual finish candidates once from ``ClosedOutDelivery`` for all run candidates."""
    by_batch: Dict[str, Tuple[Tuple[int, Mapping[str, Any]], ...]] = {}
    for batch_id, tasks in closed_out.tasks_by_batch.items():
        items: List[Tuple[int, Mapping[str, Any]]] = []
        for task in tasks:
            op_ref = task.operation_ref
            op = facts.operation(op_ref)
            label = _op_label(op["seq"], op["op_type_name"], op["piece_id"])
            items.append(
                (
                    task.finish_us,
                    _actual_meta(op_ref, label, report_ref=_exit_report_ref(facts.execution.get(op_ref))),
                )
            )
        by_batch[batch_id] = tuple(items)
    return by_batch


def register_run_candidate_delay(
    diag_request: DelayDiagnosisRequest,
    *,
    facts: Any,
    settings: Mapping[str, Any],
    anchor_us: int,
    tasks: Sequence[Mapping[str, Any]],
    intervals: Mapping[str, Tuple[datetime, datetime]],
    segments_by_row: Mapping[str, Sequence[ArrangementSegment]],
    batch_indices: Mapping[str, int],
    disposition: Mapping[str, Mapping[str, Any]],
    deferred_refs: AbstractSet[str],
    actual_refs: AbstractSet[str],
    closed_out_refs: AbstractSet[str],
    closed_out_actuals_by_batch: Mapping[str, Sequence[Tuple[int, Mapping[str, Any]]]],
    occupied_by_op: Mapping[str, Sequence[Tuple[datetime, datetime, Dict[str, str], Dict[str, str]]]],
    efforts_by_op: Mapping[str, Mapping[str, Any]],
    relations_cache: Tuple[Dict[str, List[str]], int],
    key_by_ref: Mapping[Tuple[str, str], str],
    defer_reason_by_op_id: Mapping[int, str],
) -> None:
    """Register one run candidate's source & all its batches into ``diag_request``."""
    relations, topo_missing = relations_cache
    covered_op_refs = {task["operation_ref"] for task in tasks}
    extra_members = _unarranged_actual_source_members(facts, occupied_by_op, covered_op_refs, key_by_ref=key_by_ref)
    members, segs_by_op = _run_source_members(
        tasks,
        intervals,
        segments_by_row,
        key_by_ref=key_by_ref,
        actual_op_refs=actual_refs,
        extra_actual_members=extra_members,
    )
    source_idx = diag_request.add_source(anchor_us, members)

    tasks_by_batch: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for task in tasks:
        tasks_by_batch[task["batch_ref"]].append(task)
    ready_check = bool(settings.get("ready_check"))

    for batch_ref, dlv_idx in batch_indices.items():
        batch_id = facts.batch_id(batch_ref)
        batch = facts.related("Batches", batch_id)
        urgent = batch["priority"] in RUSH_BATCH_PRIORITIES
        ready_day = stored_day(batch["ready_date"]) if ready_check else None
        ready_us = _day_start_us(ready_day) if ready_day is not None else None

        batch_tasks = tasks_by_batch.get(batch_ref, [])
        in_batch_ops = {task["operation_ref"] for task in batch_tasks}
        nodes: List[DelayNodeSpec] = []
        missing_mask = topo_missing
        for task in batch_tasks:
            op_ref = task["operation_ref"]
            row_ref = task["row_ref"]
            op = facts.operation(op_ref)
            disp_row = disposition.get(op_ref)
            execution = facts.execution.get(op_ref)
            start_dt, end_dt = intervals[row_ref]
            segs, last_actual_end = segs_by_op[op_ref]
            role = _node_role_from_run(
                source=task["source"],
                retention_reason=task["retention_reason"],
                is_actual=op_ref in actual_refs,
                is_paused=disp_row is not None and disp_row.get("execution_disposition") == "paused",
                is_fixed_external=disp_row is not None and bool(disp_row.get("external_execution_cycle")),
            )
            work_us = _work_us_for_run_op(role, op, efforts_by_op.get(op_ref))
            if role in _PROVEN_WORK_ROLES and op["source"] == SourceType.INTERNAL.value and work_us is None:
                missing_mask |= DELAY_MISSING_EFFORT
            first_start_us = None
            if execution is not None and execution.get("first_actual_start"):
                first_start_us = datetime_to_us(datetime.fromisoformat(execution["first_actual_start"]))
            pred_refs = tuple(relations.get(op_ref, ()))
            gates = _run_node_gates(
                ready_us=ready_us,
                disp_row=disp_row,
                execution=execution,
                last_actual_end=last_actual_end,
                pred_refs=pred_refs,
                in_batch_op_refs=in_batch_ops,
                facts=facts,
            )
            ext_ctx = facts.external_contexts.get(op["id"]) if op["source"] == SourceType.EXTERNAL.value else None
            group_key = (
                f"{ext_ctx['group_ref']}:{op['piece_id']}"
                if ext_ctx is not None and ext_ctx.get("merge_mode") == "merged" and ext_ctx.get("group_ref")
                else None
            )
            m_info = task["machine"]
            o_info = task["operator"]
            m_ref = m_info["ref"] if m_info is not None else None
            o_ref = o_info["ref"] if o_info is not None else None
            nodes.append(
                DelayNodeSpec(
                    operation_ref=op_ref,
                    label=_op_label(task["sequence"], task.get("process_label"), task.get("piece_id")),
                    start_us=datetime_to_us(start_dt),
                    end_us=datetime_to_us(end_dt),
                    machine_key=key_by_ref.get(("machine", m_ref)) if m_ref else None,
                    operator_key=key_by_ref.get(("operator", o_ref)) if o_ref else None,
                    role=role,
                    urgent=urgent,
                    predecessor_op_refs=pred_refs,
                    gates=gates,
                    group_key=group_key,
                    work_us=work_us,
                    first_start_us=first_start_us,
                    segments=segs,
                    source=task["source"],
                    machine_ref=m_ref,
                    machine_label=m_info["label"] if m_info is not None else None,
                    operator_ref=o_ref,
                    operator_label=o_info["label"] if o_info is not None else None,
                    row_ref=row_ref,
                    report_ref=_exit_report_ref(execution) if op_ref in actual_refs else None,
                )
            )

        all_batch_ops = facts.operation_refs_by_batch.get(batch_id, frozenset())
        deferred_ops: List[Dict[str, Any]] = []
        unplanned_ops: List[Dict[str, Any]] = []
        actual_candidates: List[Tuple[int, Mapping[str, Any]]] = [
            (
                node.end_us,
                _actual_meta(
                    node.operation_ref,
                    node.label,
                    task_ref=node.task_ref,
                    report_ref=node.report_ref,
                ),
            )
            for node in nodes
        ]
        actual_candidates.extend(closed_out_actuals_by_batch.get(batch_id, ()))
        for op_ref in sorted(all_batch_ops):
            if op_ref in in_batch_ops or op_ref in closed_out_refs:
                continue
            op = facts.operation(op_ref)
            label = _op_label(op["seq"], op["op_type_name"], op["piece_id"])
            if op_ref in deferred_refs:
                disp_row = disposition[op_ref]
                deferred_ops.append(
                    {
                        "operation_ref": op_ref,
                        "label": label,
                        "reason": defer_reason_by_op_id[op["id"]],
                        "material_ready_date": disp_row["material_ready_date"],
                    }
                )
            else:
                unplanned_ops.append({"operation_ref": op_ref, "label": label})

        diag_request.add_target(
            dlv_batch_idx=dlv_idx,
            source_idx=source_idx,
            batch_ref=batch_ref,
            basis="run_admission",
            nodes=nodes,
            missing=missing_mask,
            deferred_ops=deferred_ops,
            unplanned_ops=unplanned_ops,
            actual_candidates=actual_candidates,
        )


def register_run_official_delay(
    diag_request: DelayDiagnosisRequest,
    *,
    facts: Any,
    official_details: Mapping[str, Any],
    batch_indices: Mapping[str, int],
) -> None:
    """Register the admission official reference side into ``diag_request`` (same archived calendar frame)."""
    if official_details["identity"]["state"] != "available" or facts.baseline_history is None:
        return
    docs = facts.history_documents(facts.baseline_history)
    dates, _hold = admit_run_window(docs.material_policy)
    anchor_us = datetime_to_us(dates.start)
    key_by_ref = facts.archived_capture.entity_keys_by_ref
    tasks = official_details["tasks"]
    intervals = official_details["task_intervals"]
    seed_op_refs = {
        task["operation_ref"] for task in tasks if task["basis_kind"] == ScheduleBasisKind.EXECUTION_SEED.value
    }
    members, segs_by_op = _run_source_members(
        tasks,
        intervals,
        official_details["segments_by_row"],
        key_by_ref=key_by_ref,
        actual_op_refs=seed_op_refs,
    )
    source_idx = diag_request.add_source(anchor_us, members)

    archive = facts.baseline_archive
    relations = archive.relations
    efforts = docs.operation_effort or {}
    rows_by_op = {row["operation_ref"]: row for row in archive.rows}
    archive_heads_by_ref = {head["batch_ref"]: head for head in archive.batches.values()}
    deferred_by_op = archive.deferred
    tasks_by_batch: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for task in tasks:
        tasks_by_batch[task["batch_ref"]].append(task)

    for batch_ref, dlv_idx in batch_indices.items():
        head = archive_heads_by_ref.get(batch_ref)
        if head is not None:
            priority = head["priority"]
        else:
            priority = facts.related("Batches", facts.batch_id(batch_ref))["priority"]
        urgent = priority in RUSH_BATCH_PRIORITIES

        batch_tasks = tasks_by_batch.get(batch_ref, [])
        nodes: List[DelayNodeSpec] = []
        # Official reference in a run's admission read model does not hold historical release dates.
        missing_mask = DELAY_MISSING_RELEASE
        for task in batch_tasks:
            op_ref = task["operation_ref"]
            row_ref = task["row_ref"]
            sched_row = rows_by_op[op_ref]
            start_dt, end_dt = intervals[row_ref]
            segs, _last_actual = segs_by_op[op_ref]
            is_seed = op_ref in seed_op_refs
            is_paused = sched_row["pause_ref"] is not None
            if is_paused:
                missing_mask |= DELAY_MISSING_EXECUTION
            role = _node_role_from_run(
                source=task["source"],
                retention_reason=task["retention_reason"],
                is_actual=is_seed,
                is_paused=is_paused,
                is_fixed_external=task["basis_kind"] == ScheduleBasisKind.GROUP_ACTUAL_DERIVED.value,
            )
            eff = efforts.get(op_ref)
            work_us = (
                eff["required_standard_us"]
                if role in _PROVEN_WORK_ROLES
                and task["source"] == SourceType.INTERNAL.value
                and eff is not None
                and eff["required_standard_us"] is not None
                else None
            )
            if role in _PROVEN_WORK_ROLES and task["source"] == SourceType.INTERNAL.value and work_us is None:
                missing_mask |= DELAY_MISSING_EFFORT
            first_start_us = sched_row["first_actual_start_us"]
            m_info = task["machine"]
            o_info = task["operator"]
            m_ref = m_info["ref"] if m_info is not None else None
            o_ref = o_info["ref"] if o_info is not None else None
            nodes.append(
                DelayNodeSpec(
                    operation_ref=op_ref,
                    label=_op_label(task["sequence"], task.get("process_label"), task.get("piece_id")),
                    start_us=datetime_to_us(start_dt),
                    end_us=datetime_to_us(end_dt),
                    machine_key=key_by_ref.get(("machine", m_ref)) if m_ref else None,
                    operator_key=key_by_ref.get(("operator", o_ref)) if o_ref else None,
                    role=role,
                    urgent=urgent,
                    predecessor_op_refs=tuple(relations[op_ref]),
                    gates=(),
                    group_key=_merged_external_group_key_from_effort(task["source"], eff, task.get("piece_id")),
                    work_us=work_us,
                    first_start_us=first_start_us,
                    segments=segs,
                    source=task["source"],
                    machine_ref=m_ref,
                    machine_label=m_info["label"] if m_info is not None else None,
                    operator_ref=o_ref,
                    operator_label=o_info["label"] if o_info is not None else None,
                    task_ref=task["task_ref"],
                    row_ref=row_ref,
                    report_ref=sched_row["exit_report_ref"],
                )
            )

        deferred_ops = [
            {
                "operation_ref": op_ref,
                "label": _op_label(row["seq"], row["op_type_name"], row["piece_id"]),
                "reason": row["reason"],
                "material_ready_date": None,
            }
            for op_ref, row in sorted(deferred_by_op.items())
            if row["batch_ref"] == batch_ref
        ]
        actual_candidates = [
            (
                node.end_us,
                _actual_meta(
                    node.operation_ref,
                    node.label,
                    task_ref=node.task_ref,
                    report_ref=node.report_ref,
                ),
            )
            for node in nodes
        ]
        diag_request.add_target(
            dlv_batch_idx=dlv_idx,
            source_idx=source_idx,
            batch_ref=batch_ref,
            basis="run_admission",
            nodes=nodes,
            missing=missing_mask,
            deferred_ops=deferred_ops,
            actual_candidates=actual_candidates,
        )


def run_delivery_and_diagnosis_frame(
    delivery_request: DeliveryRequest,
    diag_request: DelayDiagnosisRequest,
    *,
    calendar_encoder: Any,
) -> Tuple[DeliveryProjection, DelayDiagnosisProjection]:
    """Run ``DeliveryRequest`` + ``DelayDiagnosisRequest`` in a single ``ProjectFrame`` outside SQLite."""
    if not diag_request.has_targets:
        return delivery_request.project(), DelayDiagnosisProjection({})
    frame = ProjectFrame(diag_request.machine_keys, diag_request.operator_keys)
    frame.calendar(calendar_encoder)
    delivery_request.contribute(frame)
    diag_request.contribute(frame)
    response = frame.run()
    delivery_proj = delivery_request.decode(response)
    diag_proj = diag_request.decode(response, delivery_proj)
    return delivery_proj, diag_proj


def project_archived_calendar_delivery_and_diagnosis(
    delivery_request: DeliveryRequest,
    diag_request: DelayDiagnosisRequest,
    *,
    facts: Any,
    source_ref: Any,
) -> Tuple[DeliveryProjection, DelayDiagnosisProjection]:
    """Run delivery + diagnosis on ``facts``'s archived calendar in one kernel call."""
    archived_cal = ArchivedCalendar(captured_calendar_tables(facts.archived_capture), source_ref=source_ref)
    return run_delivery_and_diagnosis_frame(
        delivery_request,
        diag_request,
        calendar_encoder=archived_cal.calendar_encoder(),
    )


def build_official_plan_diagnosis_frame(
    delivery_request: DeliveryRequest,
    *,
    anchor_us: int,
    batch_indices: Mapping[str, int],
    batch_heads_by_ref: Mapping[str, Mapping[str, Any]],
    version_rows: Sequence[Mapping[str, Any]],
    deferred_rows: Sequence[Mapping[str, Any]],
    relations: Mapping[str, Sequence[str]],
    parsed_frozen_segments: Mapping[str, Sequence[FrozenSegment]],
    operation_effort: Optional[Mapping[str, Mapping[str, Any]]],
    base_missing: int,
) -> Tuple[DeliveryProjection, DelayDiagnosisProjection]:
    """Run official-plan delivery + delay diagnosis in its own historical frame (separate from live capacity)."""
    diag_request = DelayDiagnosisRequest()

    members: List[DelaySourceMember] = []
    segs_by_op: Dict[str, Tuple[DelayNodeSegmentSpec, ...]] = {}
    rows_by_batch: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    machine_refs: Set[str] = set()

    for row in version_rows:
        op_ref = row["operation_ref"]
        rows_by_batch[row["batch_id"]].append(row)
        row_m_ref = row["machine_ref"]
        row_o_ref = row["operator_ref"]
        if row_m_ref:
            machine_refs.add(row_m_ref)
        specs: List[DelayNodeSegmentSpec] = []
        if row["source"] == SourceType.INTERNAL.value:
            history = tuple(
                HistorySegment(
                    start=seg.start,
                    end=seg.end,
                    machine={"ref": seg.machine_ref, "label": seg.machine_label},
                    operator={"ref": seg.operator_ref, "label": seg.operator_label},
                    report_ref=seg.report_ref,
                )
                for seg in parsed_frozen_segments.get(op_ref, ())
            )
            expanded = arrangement_segments(
                source=row["source"],
                retention_reason=row["retention_reason"],
                interval=(us_to_datetime(row["start_us"]), us_to_datetime(row["end_us"])),
                machine=None if row_m_ref is None else {"ref": row_m_ref, "label": row["machine_label"]},
                operator=None if row_o_ref is None else {"ref": row_o_ref, "label": row["operator_label"]},
                history=history,
            )
            public_segments = has_public_segments(expanded)
            for seg in expanded:
                s_us, e_us = datetime_to_us(seg.start), datetime_to_us(seg.end)
                m_ref = seg.machine["ref"] if seg.machine is not None else None
                m_label = seg.machine["label"] if seg.machine is not None else None
                o_ref = seg.operator["ref"] if seg.operator is not None else None
                o_label = seg.operator["label"] if seg.operator is not None else None
                if m_ref:
                    machine_refs.add(m_ref)
                specs.append(
                    DelayNodeSegmentSpec(
                        s_us,
                        e_us,
                        m_ref,
                        o_ref,
                        seg.role == "actual",
                        resources=DelaySegmentResources(
                            m_ref,
                            m_label,
                            o_ref,
                            o_label,
                            segment_index=seg.index if public_segments else None,
                        ),
                    )
                )
            if (
                row["basis_kind"] != ScheduleBasisKind.EXECUTION_SEED.value
                and not any(not spec.is_actual for spec in specs)
                and row["end_us"] >= row["start_us"]
            ):
                specs.append(
                    DelayNodeSegmentSpec(
                        row["start_us"],
                        row["end_us"],
                        row_m_ref,
                        row_o_ref,
                        False,
                        resources=DelaySegmentResources(
                            row_m_ref,
                            row["machine_label"],
                            row_o_ref,
                            row["operator_label"],
                            segment_index=None,
                        ),
                    )
                )
        segs_by_op[op_ref] = tuple(specs)
        label = _op_label(row["seq"], row["op_type_name"], row["piece_id"])
        for spec in specs:
            if spec.end_us <= spec.start_us:
                continue
            members.append(
                DelaySourceMember(
                    operation_ref=op_ref,
                    start_us=spec.start_us,
                    end_us=spec.end_us,
                    machine_key=spec.machine_key,
                    operator_key=spec.operator_key,
                    is_actual=spec.is_actual,
                    label=label,
                )
            )

    source_idx = diag_request.add_source(anchor_us, members)
    efforts = operation_effort or {}
    deferred_by_batch: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for drow in deferred_rows:
        deferred_by_batch[drow["batch_ref"]].append(
            {
                "operation_ref": drow["operation_ref"],
                "label": _op_label(drow["seq"], drow["op_type_name"], drow["piece_id"]),
                "reason": drow["reason"],
                "material_ready_date": None,
            }
        )

    for batch_ref, dlv_idx in batch_indices.items():
        head = batch_heads_by_ref[batch_ref]
        batch_id = head["batch_id"]
        urgent = head["priority"] in RUSH_BATCH_PRIORITIES
        batch_rows = rows_by_batch.get(batch_id, [])
        nodes: List[DelayNodeSpec] = []
        missing_mask = base_missing
        for row in batch_rows:
            op_ref = row["operation_ref"]
            segs = segs_by_op[op_ref]
            is_seed = row["basis_kind"] == ScheduleBasisKind.EXECUTION_SEED.value
            pause_ref = row["pause_ref"]
            if pause_ref is not None:
                missing_mask |= DELAY_MISSING_EXECUTION
            role = _node_role_from_run(
                source=row["source"],
                retention_reason=row["retention_reason"],
                is_actual=is_seed,
                is_paused=pause_ref is not None,
                is_fixed_external=row["basis_kind"] == ScheduleBasisKind.GROUP_ACTUAL_DERIVED.value,
            )
            eff = efforts.get(op_ref)
            work_us: Optional[int] = None
            if role in _PROVEN_WORK_ROLES and row["source"] == SourceType.INTERNAL.value:
                if eff is not None and eff["required_standard_us"] is not None:
                    work_us = eff["required_standard_us"]
                elif role != DELAY_ROLE_PAUSED and op_ref not in parsed_frozen_segments and row["quantity"] is not None:
                    std_us = row["setup_us"] + row["unit_us"] * row["quantity"]
                    if std_us >= 0:
                        work_us = std_us
                if work_us is None:
                    missing_mask |= DELAY_MISSING_EFFORT
            first_start_us = row["first_actual_start_us"]
            row_m_ref = row["machine_ref"]
            row_o_ref = row["operator_ref"]
            nodes.append(
                DelayNodeSpec(
                    operation_ref=op_ref,
                    label=_op_label(row["seq"], row["op_type_name"], row["piece_id"]),
                    start_us=row["start_us"],
                    end_us=row["end_us"],
                    machine_key=row_m_ref,
                    operator_key=row_o_ref,
                    role=role,
                    urgent=urgent,
                    predecessor_op_refs=tuple(relations[op_ref]),
                    gates=(),
                    group_key=_merged_external_group_key_from_effort(row["source"], eff, row["piece_id"]),
                    work_us=work_us,
                    first_start_us=first_start_us,
                    segments=segs,
                    source=row["source"],
                    machine_ref=row_m_ref,
                    machine_label=row["machine_label"],
                    operator_ref=row_o_ref,
                    operator_label=row["operator_label"],
                    task_ref=row["task_ref"],
                    report_ref=row["exit_report_ref"],
                )
            )
        actual_candidates = [
            (
                node.end_us,
                _actual_meta(
                    node.operation_ref,
                    node.label,
                    task_ref=node.task_ref,
                    report_ref=node.report_ref,
                ),
            )
            for node in nodes
        ]
        diag_request.add_target(
            dlv_batch_idx=dlv_idx,
            source_idx=source_idx,
            batch_ref=batch_ref,
            basis="official_archive",
            nodes=nodes,
            missing=missing_mask,
            deferred_ops=deferred_by_batch.get(batch_ref, ()),
            actual_candidates=actual_candidates,
        )

    active_machines = {m_ref: {"machine_id": m_ref, "status": "active"} for m_ref in machine_refs}
    encoder = unread_calendar_encoder(active_machines, {})
    return run_delivery_and_diagnosis_frame(delivery_request, diag_request, calendar_encoder=encoder)


def _trial_live_calendar_encoder(live: Mapping[str, Any], *, needs_downtimes: bool) -> Any:
    """Build the trial diagnosis calendar encoder from the check's live capture (same stamp, live K & downtimes)."""
    capture = live["capture"]
    machines_by_id = {row["machine_id"]: row for row in capture.table("Machines")}
    operators_by_id = {row["operator_id"]: row for row in capture.table("Operators")}
    if not all(capture.holds(name) for name in _CALENDAR_CAPTURE_TABLES):
        return unread_calendar_encoder(machines_by_id, operators_by_id)
    downtimes = (
        live["preflight_facts"].captured_tables(("MachineDowntimes",))["MachineDowntimes"] if needs_downtimes else ()
    )
    cal_rows = CalendarRows(
        defaults=capture.table("WorkbenchCalendarDefaults"),
        global_days=capture.table("WorkCalendar"),
        personal_days=capture.table("OperatorCalendar"),
        operator_shifts={
            row["operator_id"]: row["shift_profile_id"] for row in capture.table("WorkbenchOperatorProfiles")
        },
        shift_profiles={row["profile_id"]: row for row in capture.table("WorkbenchShiftProfiles")},
        shift_patterns=capture.table("WorkbenchShiftPatternDays"),
        machines=machines_by_id,
        operators=operators_by_id,
        downtimes=downtimes,
    )
    return CalendarContextEncoder(cal_rows, PeriodFactsCache())


def _trial_live_op_labels(live: Mapping[str, Any], origin: Any) -> Dict[str, str]:
    labels: Dict[str, str] = {}
    for op_ref, op in live["execution_operations"].items():
        labels[op_ref] = _op_label(op["seq"], op.get("op_type_name"), op.get("piece_id"))
    for op_ref, member in origin.unarranged.items():
        op = member["operation"]
        labels.setdefault(op_ref, _op_label(op["seq"], op.get("op_type_name"), op.get("piece_id")))
    return labels


def _trial_missing_ops(
    batch_member_refs: AbstractSet[str],
    op_by_ref: Mapping[str, Mapping[str, Any]],
    arranged_ops: AbstractSet[str],
    *,
    deferred_refs: AbstractSet[str],
    closed_out_refs: AbstractSet[str],
    deferred_reason_and_date: Mapping[str, Tuple[Optional[str], Optional[str]]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    deferred_ops: List[Dict[str, Any]] = []
    unplanned_ops: List[Dict[str, Any]] = []
    missing_refs = batch_member_refs - arranged_ops - (batch_member_refs & closed_out_refs)
    for op_ref in sorted(missing_refs):
        op = op_by_ref[op_ref]
        label = _op_label(op["seq"], op.get("op_type_name"), op.get("piece_id"))
        if op_ref in deferred_refs:
            reason, ready_date = deferred_reason_and_date.get(op_ref, (None, None))
            deferred_ops.append(
                {
                    "operation_ref": op_ref,
                    "label": label,
                    "reason": reason,
                    "material_ready_date": ready_date,
                }
            )
        else:
            unplanned_ops.append({"operation_ref": op_ref, "label": label})
    return deferred_ops, unplanned_ops


def attach_trial_delay_diagnosis(
    *,
    delivery_request: DeliveryRequest,
    before_indices: Mapping[str, int],
    after_indices: Mapping[str, int],
    before_tasks: Mapping[str, Sequence[DeliveryTask]],
    after_tasks: Mapping[str, Sequence[DeliveryTask]],
    members: Mapping[str, AbstractSet[str]],
    rows: Sequence[Mapping[str, Any]],
    evaluation: Any,
    origin: Any,
    live: Mapping[str, Any],
    labels: Any,
    before_extra_actuals: Sequence[Any],
    closed_out_unarranged_refs: Set[str],
    unresolved_reasons_by_batch: Mapping[str, str],
    basis: str = "trial_live",
) -> Tuple[DeliveryProjection, DelayDiagnosisProjection]:
    """Run trial both-sides delivery + delay diagnosis in ONE ``ProjectFrame`` with ``SourceIdx`` isolation.

    Uses the current check's live calendar, operator concurrency ``K``, downtimes, full ``DraftOccupancy``,
    material release dates and ``prepared_slot_work`` (paused remainders included).
    """
    diag_request = DelayDiagnosisRequest()
    anchor_us = datetime_to_us(origin.source.dates.start)
    live_keys = live["preflight_facts"].entity_keys_by_ref
    is_candidate_origin = isinstance(origin.source, CandidateTrialSource)
    is_official_origin = isinstance(origin.source, OfficialTrialSource)
    trial_rows = evaluation.trial_intervals.rows
    paused_remainders = evaluation.paused_remainders
    material_ready_days = evaluation.material_ready_days
    unarranged_materials = evaluation.unarranged_materials
    live_execution = live["execution"]
    op_labels = _trial_live_op_labels(live, origin)
    op_by_ref: Dict[str, Mapping[str, Any]] = {
        origin.refs_by_op_id[op["id"]]: op
        for batch in origin.batches.values()
        for op in origin.operations[batch["batch_id"]]
    }
    before_efforts = origin.before_efforts
    before_disp = origin.source.disposition if is_candidate_origin else {}
    before_source_exec = origin.source_execution
    official_deferred_reasons: Mapping[str, Optional[str]] = (
        origin.source.document.get("deferred_reasons") or {} if is_official_origin else {}
    )

    def _live_key(kind: str, ref: Optional[str]) -> Optional[str]:
        return None if ref is None else live_keys.get((kind, ref))

    def _seg_resources(
        row: Mapping[str, Any],
        m_ref: Optional[str],
        o_ref: Optional[str],
        *,
        is_after: bool,
        new_slot: bool,
        actual_index: Optional[int],
    ) -> DelaySegmentResources:
        if is_after:
            m_label = labels.current_resource("machine", m_ref, new_slot=new_slot).label
            o_label = labels.current_resource("operator", o_ref, new_slot=new_slot).label
        else:
            m_label = labels.original_resource(row, "machine", m_ref, actual_index=actual_index).label
            o_label = labels.original_resource(row, "operator", o_ref, actual_index=actual_index).label
        return DelaySegmentResources(
            machine_ref=m_ref,
            machine_label=m_label,
            operator_ref=o_ref,
            operator_label=o_label,
            segment_index=None,
        )

    def _trial_role(side_role: str, *, is_external: bool, is_paused: bool) -> int:
        if is_external:
            if side_role == "completed_actual":
                return DELAY_ROLE_EXTERNAL_ACTUAL
            if side_role == "merged_external_actual":
                return DELAY_ROLE_EXTERNAL_FIXED
            return DELAY_ROLE_EXTERNAL
        if side_role == "completed_actual":
            return DELAY_ROLE_ACTUAL
        if side_role == "wip_continuation":
            return DELAY_ROLE_CONTINUATION
        if side_role == "wip_unproven":
            return DELAY_ROLE_WIP_UNPROVEN
        if is_paused:
            return DELAY_ROLE_PAUSED
        return DELAY_ROLE_PLANNED

    def _register_side(
        side_rows: Sequence[Mapping[str, Any]],
        indices: Mapping[str, int],
        side_tasks: Mapping[str, Sequence[DeliveryTask]],
        *,
        is_after: bool,
    ) -> bool:
        side_needs_downtimes = False
        source_members: List[DelaySourceMember] = []
        covered_ops: Set[str] = set()
        nodes_by_batch: Dict[str, List[DelayNodeSpec]] = defaultdict(list)
        missing_by_batch: Dict[str, int] = defaultdict(int)
        if not is_after and is_official_origin:
            for batch_ref in indices:
                missing_by_batch[batch_ref] |= DELAY_MISSING_RELEASE
        for row in side_rows:
            op_ref = row["operation_ref"]
            covered_ops.add(op_ref)
            original = row["original"]
            batch_ref = original["batch_ref"]
            op = original["operation"]
            settled = trial_rows[op_ref]
            side = settled.current if is_after else settled.original
            arr = settled.arrangement if is_after else original["arrangement"]
            is_new = is_after and ("operation_effort" in arr)
            is_external = op["source"] != SourceType.INTERNAL.value
            label = _op_label(op["seq"], op.get("op_type_name"), op.get("piece_id"))
            seg_specs: List[DelayNodeSegmentSpec] = []
            last_history_end_us: Optional[int] = None
            for seg_idx, (s_dt, e_dt, m_ref, o_ref) in enumerate(side.history_segments):
                s_us, e_us = datetime_to_us(s_dt), datetime_to_us(e_dt)
                if e_us <= s_us:
                    continue
                if last_history_end_us is None or e_us > last_history_end_us:
                    last_history_end_us = e_us
                m_key = _live_key("machine", m_ref)
                o_key = _live_key("operator", o_ref)
                seg_res = _seg_resources(row, m_ref, o_ref, is_after=is_after, new_slot=False, actual_index=seg_idx)
                seg_specs.append(DelayNodeSegmentSpec(s_us, e_us, m_key, o_key, True, resources=seg_res))
                source_members.append(DelaySourceMember(op_ref, s_us, e_us, m_key, o_key, True, label=label))
            is_seed_segs = side.role == "completed_actual"
            for seg_idx, (s_dt, e_dt, m_ref, o_ref) in enumerate(side.segments):
                s_us, e_us = datetime_to_us(s_dt), datetime_to_us(e_dt)
                if e_us <= s_us:
                    continue
                m_key = _live_key("machine", m_ref)
                o_key = _live_key("operator", o_ref)
                seg_res = _seg_resources(
                    row,
                    m_ref,
                    o_ref,
                    is_after=is_after,
                    new_slot=(not is_seed_segs) and is_new,
                    actual_index=seg_idx if is_seed_segs else None,
                )
                seg_specs.append(DelayNodeSegmentSpec(s_us, e_us, m_key, o_key, is_seed_segs, resources=seg_res))
                source_members.append(DelaySourceMember(op_ref, s_us, e_us, m_key, o_key, is_seed_segs, label=label))
            m_ref = arr.get("machine_ref")
            o_ref = arr.get("operator_ref")
            node_res = _seg_resources(row, m_ref, o_ref, is_after=is_after, new_slot=is_new, actual_index=None)
            if (
                not is_external
                and not is_seed_segs
                and not any(not spec.is_actual for spec in seg_specs)
                and side.span[1] >= side.span[0]
            ):
                seg_specs.append(
                    DelayNodeSegmentSpec(
                        datetime_to_us(side.span[0]),
                        datetime_to_us(side.span[1]),
                        _live_key("machine", m_ref),
                        _live_key("operator", o_ref),
                        False,
                        resources=node_res,
                    )
                )
            if batch_ref not in indices:
                continue
            if not is_external and any(
                not spec.is_actual and spec.machine_key is not None and spec.end_us > spec.start_us
                for spec in seg_specs
            ):
                side_needs_downtimes = True
            gates: List[Tuple[int, int]] = []
            if is_after:
                paused = paused_remainders.get(op_ref)
                is_paused = paused is not None
                if paused is not None:
                    gates.append((DELAY_GATE_PAUSE, datetime_to_us(paused.pause_release_at)))
                if side.role == "planned" and origin.source.settings.get("ready_check"):
                    ready = evaluation.batch_ready_dates[original["batch"]["batch_id"]]
                    if ready.start_at is not None:
                        gates.append((DELAY_GATE_READY, datetime_to_us(ready.start_at)))
                mat_date = material_ready_days.get(op_ref)
                if mat_date:
                    mat_day = stored_day(mat_date)
                    if mat_day is not None:
                        gates.append((DELAY_GATE_MATERIAL, _day_start_us(mat_day)))
            elif is_candidate_origin:
                paused = None
                disp_row = before_disp.get(op_ref)
                is_paused = disp_row is not None and disp_row.get("execution_disposition") == "paused"
                if origin.source.settings.get("ready_check"):
                    src_batch = origin.source.facts.related("Batches", origin.batches[batch_ref]["batch_id"])
                    ready_day = stored_day(src_batch.get("ready_date"))
                    if ready_day is not None:
                        gates.append((DELAY_GATE_READY, _day_start_us(ready_day)))
                if disp_row is not None:
                    mat_date = disp_row.get("material_ready_date")
                    if mat_date:
                        mat_day = stored_day(mat_date)
                        if mat_day is not None:
                            gates.append((DELAY_GATE_MATERIAL, _day_start_us(mat_day)))
                exec_snap = before_source_exec.get(op_ref)
                if exec_snap is not None and exec_snap.get("open_pause") is not None:
                    release_us = _pause_release_us(exec_snap["open_pause"].get("paused_at"), last_history_end_us)
                    if release_us is not None:
                        gates.append((DELAY_GATE_PAUSE, release_us))
            else:
                paused = None
                is_paused = bool(original.get("source_pause_ref"))
                if is_paused:
                    missing_by_batch[batch_ref] |= DELAY_MISSING_EXECUTION
            role = _trial_role(side.role, is_external=is_external, is_paused=is_paused)
            ext_group = original.get("external_group")
            group_key = (
                f"{ext_group['group_ref']}:{op['piece_id']}"
                if ext_group is not None and ext_group.get("merge_mode") == "merged"
                else None
            )
            work_us: Optional[int] = None
            if role in _PROVEN_WORK_ROLES and not is_external:
                if is_after:
                    prepared = evaluation.prepared_slot_work.prepare(
                        row,
                        execution=live_execution[op_ref],
                        slot_quantity=None if paused is None else paused.slot_quantity,
                    )
                    if (
                        isinstance(prepared, OperationEffort)
                        and type(prepared.required_standard_us) is int
                        and prepared.required_standard_us >= 0
                    ):
                        work_us = prepared.required_standard_us
                    else:
                        missing_by_batch[batch_ref] |= DELAY_MISSING_EFFORT
                else:
                    eff = before_efforts.get(op_ref)
                    if (
                        eff is not None
                        and type(eff.get("required_standard_us")) is int
                        and eff["required_standard_us"] >= 0
                    ):
                        work_us = eff["required_standard_us"]
                    else:
                        missing_by_batch[batch_ref] |= DELAY_MISSING_EFFORT
            if is_after:
                is_actual_node = op_ref in origin.closed_out_refs or side.role == "completed_actual"
                node_report_ref = _exit_report_ref(settled.execution) if is_actual_node else None
            elif is_candidate_origin:
                snap = before_source_exec.get(op_ref)
                node_report_ref = (
                    _exit_report_ref(snap) if snap is not None and is_valid_completed_execution(snap) else None
                )
            else:
                node_report_ref = original.get("source_exit_report_ref") if side.role == "completed_actual" else None
            nodes_by_batch[batch_ref].append(
                DelayNodeSpec(
                    operation_ref=op_ref,
                    label=label,
                    start_us=datetime_to_us(side.span[0]),
                    end_us=datetime_to_us(side.span[1]),
                    machine_key=_live_key("machine", m_ref),
                    operator_key=_live_key("operator", o_ref),
                    role=role,
                    urgent=original["batch"]["priority"] in RUSH_BATCH_PRIORITIES,
                    predecessor_op_refs=tuple(original.get("predecessor_operation_refs") or ()),
                    gates=tuple(gates),
                    group_key=group_key,
                    work_us=work_us,
                    first_start_us=datetime_to_us(side.effective_start)
                    if side.effective_start < side.span[0]
                    else None,
                    segments=tuple(seg_specs),
                    source=op["source"],
                    machine_ref=node_res.machine_ref,
                    machine_label=node_res.machine_label,
                    operator_ref=node_res.operator_ref,
                    operator_label=node_res.operator_label,
                    task_ref=row.get("source_task_ref") if is_official_origin else None,
                    row_ref=row.get("row_ref"),
                    report_ref=node_report_ref,
                )
            )

        if is_after:
            # 复用本次核对已算出的完整 DraftOccupancy（范围外底盘、续占尾段、无行结案实占及其他有效报工）。
            for seg in evaluation.draft_occupancy.segments:
                if seg.operation_ref in covered_ops or seg.end_us <= seg.start_us:
                    continue
                source_members.append(
                    DelaySourceMember(
                        operation_ref=seg.operation_ref,
                        start_us=seg.start_us,
                        end_us=seg.end_us,
                        machine_key=seg.machine_id,
                        operator_key=seg.operator_id,
                        is_actual=seg.role in _ACTUAL_OCC_ROLES,
                        label=op_labels.get(seg.operation_ref, ""),
                    )
                )
        else:
            seen_extra: Set[Tuple[str, int, int, Optional[str], Optional[str]]] = set()
            for entry in before_extra_actuals:
                if entry.operation_ref in covered_ops:
                    continue
                op = entry.operation
                label = _op_label(op["seq"], op.get("op_type_name"), op.get("piece_id"))
                for s_dt, e_dt, m_ref, o_ref in entry.segments:
                    s_us, e_us = datetime_to_us(s_dt), datetime_to_us(e_dt)
                    if e_us <= s_us:
                        continue
                    m_key = _live_key("machine", m_ref)
                    o_key = _live_key("operator", o_ref)
                    sig = (entry.operation_ref, s_us, e_us, m_key, o_key)
                    if sig in seen_extra:
                        continue
                    seen_extra.add(sig)
                    source_members.append(
                        DelaySourceMember(
                            operation_ref=entry.operation_ref,
                            start_us=s_us,
                            end_us=e_us,
                            machine_key=m_key,
                            operator_key=o_key,
                            is_actual=True,
                            label=label,
                        )
                    )

        source_idx = diag_request.add_source(anchor_us, source_members)
        side_deferred = (
            (origin.source_deferred & evaluation.effective_refs) - closed_out_unarranged_refs
            if is_after
            else origin.source_deferred
        )
        side_closed = closed_out_unarranged_refs if is_after else set(origin.source_closed_out_refs)
        side_exec = live_execution if is_after else before_source_exec
        deferred_reason_and_date: Dict[str, Tuple[Optional[str], Optional[str]]] = {}
        if is_after:
            for op_ref in side_deferred:
                mat = unarranged_materials.get(op_ref)
                if mat is not None:
                    deferred_reason_and_date[op_ref] = (mat.reason, mat.ready_date)
        elif is_candidate_origin:
            before_defer_reasons = origin.source.deferred_reasons
            for op_ref in side_deferred:
                disp_row = before_disp[op_ref]
                deferred_reason_and_date[op_ref] = (
                    before_defer_reasons[disp_row["op_id"]],
                    disp_row["material_ready_date"],
                )
        else:
            for op_ref in side_deferred:
                deferred_reason_and_date[op_ref] = (official_deferred_reasons.get(op_ref), None)

        for batch_ref, dlv_idx in indices.items():
            batch_nodes = nodes_by_batch.get(batch_ref, ())
            arranged_ops = {node.operation_ref for node in batch_nodes}
            deferred_ops, unplanned_ops = _trial_missing_ops(
                members[batch_ref],
                op_by_ref,
                arranged_ops,
                deferred_refs=side_deferred,
                closed_out_refs=side_closed,
                deferred_reason_and_date=deferred_reason_and_date,
            )
            batch_id = origin.batches[batch_ref]["batch_id"]
            node_by_op = {node.operation_ref: node for node in batch_nodes}
            actual_candidates: List[Tuple[int, Mapping[str, Any]]] = []
            for dlv_task in side_tasks.get(batch_id, ()):
                t_op_ref = dlv_task.operation_ref
                node = node_by_op.get(t_op_ref)
                if node is not None:
                    meta = _actual_meta(
                        node.operation_ref,
                        node.label,
                        task_ref=node.task_ref,
                        report_ref=node.report_ref,
                    )
                else:
                    op = op_by_ref[t_op_ref]
                    meta = _actual_meta(
                        t_op_ref,
                        _op_label(op["seq"], op.get("op_type_name"), op.get("piece_id")),
                        report_ref=_exit_report_ref(side_exec.get(t_op_ref)),
                    )
                actual_candidates.append((dlv_task.finish_us, meta))
            diag_request.add_target(
                dlv_batch_idx=dlv_idx,
                source_idx=source_idx,
                batch_ref=batch_ref,
                basis=basis,
                nodes=batch_nodes,
                missing=missing_by_batch.get(batch_ref, 0),
                deferred_ops=deferred_ops,
                unplanned_ops=unplanned_ops,
                actual_candidates=actual_candidates,
                unresolved_reason=unresolved_reasons_by_batch.get(batch_ref) if is_after else None,
            )
        return side_needs_downtimes

    before_needs_downtimes = _register_side(rows, before_indices, before_tasks, is_after=False)
    after_needs_downtimes = _register_side(evaluation.active_rows, after_indices, after_tasks, is_after=True)
    encoder = _trial_live_calendar_encoder(
        live,
        needs_downtimes=before_needs_downtimes or after_needs_downtimes,
    )
    return run_delivery_and_diagnosis_frame(delivery_request, diag_request, calendar_encoder=encoder)
