"""Unique batch-level plan impact calculator shared by run candidates and trial scenarios.

Inputs are both sides' whole-batch delivery rows and each target batch's delivery impact (``DeliveryProjection.
impact``: comparability, finish/delay deltas and base change kinds of the pair, the target's delay and slack), per-batch
operation change summaries (a run's ``run_impacts.RunOperationChanges`` or the trial equivalent), and batch header
facts (pinned status and whether the admitted due date changed relative to the baseline official version). Everything
is computed in memory before any persistence transaction; classifying it reads nothing more.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Sequence, Tuple

from core.models.enums import (
    DueState,
    PlanImpactAttributionKind,
    PlanImpactColorTier,
    PlanImpactReasonCode,
    PlanImpactReferenceKind,
    RunCandidateStrategyRole,
)


@dataclass(frozen=True)
class BatchImpactHeader:
    """Admitted (or baseline-only) batch header facts consumed by the impact calculator."""

    batch_id: str
    plan_code: Optional[str]
    part_no: str
    part_name: Optional[str]
    is_pinned: bool
    due_date_changed: bool


@dataclass(frozen=True)
class BatchOperationChangeSummary:
    """Per-batch active operation comparison counts (``run_impacts.RunOperationChanges`` on the run side)."""

    op_total: int
    op_changed: int
    machine_change_count: int


_ZERO_OP_SUMMARY = BatchOperationChangeSummary(op_total=0, op_changed=0, machine_change_count=0)
# 目标侧没有这个批次（只在参照侧）时没有交付影响。
_NO_DELIVERY_IMPACT: Mapping[str, Any] = {"comparison": None, "target_delay_us": None, "slack_us": None}


def _attention_kinds(after: Optional[Mapping[str, Any]]) -> List[str]:
    if after is None:
        return []
    kinds: List[str] = []
    if after["is_overdue"] is True:
        kinds.append("overdue")
    if after["deferred_operation_count"] > 0:
        kinds.append("deferred")
    if after["ordinary_unscheduled_operation_count"] > 0:
        kinds.append("unplanned")
    return kinds


def _classify_color_tier(
    *,
    reference_available: bool,
    membership_state: str,
    comparable: bool,
    before: Optional[Mapping[str, Any]],
    after: Optional[Mapping[str, Any]],
    shift_us: Optional[int],
    machine_change_count: int,
) -> str:
    """Five-tier color ladder: red -> orange -> yellow -> green -> neutral."""
    if (
        not reference_available
        or membership_state != "both"
        or not comparable
        or before is None
        or after is None
        or not before["schedule_complete"]
        or not after["schedule_complete"]
        or shift_us is None
        or before["due_state"] != DueState.SPECIFIED.value
        or after["due_state"] != DueState.SPECIFIED.value
    ):
        return PlanImpactColorTier.NEUTRAL.value
    old_overdue = bool(before["is_overdue"])
    new_overdue = bool(after["is_overdue"])
    if not old_overdue and new_overdue:
        return PlanImpactColorTier.RED.value
    if old_overdue and new_overdue and shift_us > 0:
        return PlanImpactColorTier.ORANGE.value
    if shift_us > 0 or machine_change_count > 0:
        return PlanImpactColorTier.YELLOW.value
    return PlanImpactColorTier.GREEN.value


def _membership_state(
    batch_ref: str,
    *,
    reference_available: bool,
    target_member_refs: AbstractSet[str],
    reference_member_refs: AbstractSet[str],
) -> str:
    in_target = batch_ref in target_member_refs
    in_reference = reference_available and batch_ref in reference_member_refs
    if in_target and in_reference:
        return "both"
    if in_target:
        return "target_only"
    return "reference_only"


def _combine_change_kinds(comparison: Optional[Tuple[bool, Mapping[str, Any]]], *, op_changed: int) -> tuple:
    """The batch's comparability, finish and delay changes and change kinds from its delivery ``comparison``
    (``DeliveryProjection.impact``; None without both sides to compare), with its operation changes added."""
    if comparison is None:
        return False, None, None, ["unknown"]
    comparable, delta = comparison
    base_kinds = delta["change_kinds"]
    if op_changed > 0:
        change_kinds = (
            ["operation_changed"] if base_kinds in (["unchanged"], ["unknown"]) else [*base_kinds, "operation_changed"]
        )
    else:
        change_kinds = base_kinds
    return comparable, delta["finish_delta_us"], delta["delay_delta_us"], change_kinds


def classify_plan_impacts(
    *,
    reference_kind: str,
    before_by_ref: Mapping[str, Mapping[str, Any]],
    after_by_ref: Mapping[str, Mapping[str, Any]],
    delivery_impacts_by_ref: Mapping[str, Mapping[str, Any]],
    headers_by_ref: Mapping[str, BatchImpactHeader],
    op_summaries_by_ref: Mapping[str, BatchOperationChangeSummary],
    reference_member_refs: AbstractSet[str],
    target_member_refs: AbstractSet[str],
    target_bounds_by_ref: Mapping[str, Optional[Sequence[int]]],
    reference_bounds_by_ref: Mapping[str, Optional[Sequence[int]]],
    attribution_kind: Optional[str],
    original_infeasible_batch_refs: AbstractSet[str],
) -> List[Dict[str, Any]]:
    """Classify one batch-level impact record per batch in ``target ∪ reference`` without target/reference identity.

    ``delivery_impacts_by_ref`` holds every target batch's delivery impact, paired with its reference row only while
    the reference is available and holds the batch. Returns rows in permanent ``batch_ref`` order, carrying
    ``details`` (dict) for repository encoding; call ``bind_plan_impact_rows`` to attach persistence identity before
    repository insertion.
    """
    reference_available = reference_kind != PlanImpactReferenceKind.NONE.value
    all_batch_refs = sorted(set(target_member_refs) | (set(reference_member_refs) if reference_available else set()))
    rows: List[Dict[str, Any]] = []
    for batch_ref in all_batch_refs:
        head = headers_by_ref[batch_ref]
        before = before_by_ref.get(batch_ref)
        after = after_by_ref.get(batch_ref)
        membership = _membership_state(
            batch_ref,
            reference_available=reference_available,
            target_member_refs=target_member_refs,
            reference_member_refs=reference_member_refs,
        )
        op_summary = op_summaries_by_ref.get(batch_ref, _ZERO_OP_SUMMARY)
        op_total = op_summary.op_total if membership != "reference_only" else 0
        op_changed = op_summary.op_changed if (reference_available and membership != "reference_only") else 0
        machine_change_count = (
            op_summary.machine_change_count if (reference_available and membership != "reference_only") else 0
        )
        op_unknown = 0 if (reference_available or membership == "reference_only") else op_total
        closed_out_batch = (after is not None and after["delivery_source"] == "closed_out_actual") or (
            before is not None and before["delivery_source"] == "closed_out_actual"
        )
        if not reference_available or membership == "reference_only" or (op_total == 0 and not closed_out_batch):
            op_changes_state = "unavailable"
        else:
            op_changes_state = "complete"

        delivery = delivery_impacts_by_ref[batch_ref] if after is not None else _NO_DELIVERY_IMPACT
        comparable, shift_us, delay_delta_us, change_kinds = _combine_change_kinds(
            delivery["comparison"], op_changed=op_changed
        )
        color_tier = _classify_color_tier(
            reference_available=reference_available,
            membership_state=membership,
            comparable=comparable,
            before=before,
            after=after,
            shift_us=shift_us,
            machine_change_count=machine_change_count,
        )
        still_overdue = bool(
            reference_available
            and membership == "both"
            and comparable
            and before is not None
            and after is not None
            and before["is_overdue"] is True
            and after["is_overdue"] is True
        )
        due_date_changed = (
            head.due_date_changed
            if reference_kind == PlanImpactReferenceKind.OFFICIAL_PLAN.value and membership == "both"
            else False
        )
        due_date = after["due_date"] if after is not None else (before["due_date"] if before is not None else None)
        old_finish_at = before["planned_finish"] if (reference_available and before is not None) else None
        new_finish_at = after["planned_finish"] if after is not None else None
        reason_code = (
            PlanImpactReasonCode.ORIGINAL_INFEASIBLE.value if batch_ref in original_infeasible_batch_refs else None
        )
        target_bounds = target_bounds_by_ref.get(batch_ref)
        ref_bounds = reference_bounds_by_ref.get(batch_ref) if reference_available else None
        details: Dict[str, Any] = {
            "comparable": comparable,
            "membership_state": membership,
            "due_date_changed": due_date_changed,
            "still_overdue": still_overdue,
            "change_kinds": change_kinds,
            "delay_delta_us": delay_delta_us,
            "op_total": op_total,
            "op_changed": op_changed,
            "op_unknown": op_unknown,
            "op_changes_state": op_changes_state,
            "attention_kinds": _attention_kinds(after),
            "target_is_overdue": after["is_overdue"] if after is not None else None,
            "target_delay_us": delivery["target_delay_us"],
            "target_deferred_count": after["deferred_operation_count"] if after is not None else 0,
            "target_unplanned_count": after["ordinary_unscheduled_operation_count"] if after is not None else 0,
            "target_task_bounds_us": list(target_bounds) if target_bounds is not None else None,
            "reference_task_bounds_us": list(ref_bounds) if ref_bounds is not None else None,
        }
        rows.append(
            {
                "batch_ref": batch_ref,
                "batch_id": head.batch_id,
                "plan_code": head.plan_code,
                "part_no": head.part_no,
                "part_name": head.part_name,
                "due_date": due_date,
                "is_pinned": 1 if head.is_pinned else 0,
                "color_tier": color_tier,
                "old_finish_at": old_finish_at,
                "new_finish_at": new_finish_at,
                "shift_us": shift_us,
                "slack_us": delivery["slack_us"],
                "machine_change_count": machine_change_count,
                "attribution_kind": attribution_kind,
                "reason_code": reason_code,
                "details": details,
            }
        )
    return rows


def bind_plan_impact_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    target_kind: str,
    target_ref: str,
    reference_kind: str,
    reference_ref: str,
) -> List[Dict[str, Any]]:
    """Attach ``(target, reference)`` persistence identity to classified impact rows."""
    return [
        {
            "target_kind": target_kind,
            "target_ref": target_ref,
            "reference_kind": reference_kind,
            "reference_ref": reference_ref,
            **row,
        }
        for row in rows
    ]


def projected_machine_change_count(impact: Mapping[str, Any]) -> Optional[int]:
    """公开 DTO 的批次换设备数：工序对比完整时返回真实非负整数（独立于交期可比性），否则返回 ``None``。"""
    return impact["machine_change_count"] if impact["details"]["op_changes_state"] == "complete" else None


def impact_attribution(
    *,
    strategy_role: Optional[str],
    target_ref: Optional[str],
    reference_kind: str,
    reference_ref: str,
) -> Optional[str]:
    """Single attribution rule shared by persisted plan impacts and comparison reference selectors."""
    if (
        target_ref is None
        or reference_kind == PlanImpactReferenceKind.NONE.value
        or (reference_kind == PlanImpactReferenceKind.RUN_CANDIDATE.value and reference_ref == target_ref)
    ):
        return None
    if (
        reference_kind == PlanImpactReferenceKind.OFFICIAL_PLAN.value
        and strategy_role == RunCandidateStrategyRole.INSERT_ONLY.value
    ):
        return PlanImpactAttributionKind.SITE_DEVIATION.value
    return PlanImpactAttributionKind.PLAN_DIFFERENCE.value
