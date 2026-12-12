"""Unique batch-level plan impact calculator shared by run candidates and trial scenarios.

Inputs are both sides' whole-batch delivery rows (from ``delivery_projection``), per-batch
operation change summaries (from ``_op_cmp_cte`` or the trial equivalent), and batch header
facts (pinned status and whether the admitted due date changed relative to the
baseline official version). Batch-level comparability, finish/delay deltas, and base change
kinds all come from ``delivery_projection.delivery_batch_comparison``.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import AbstractSet, Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from core.models.enums import (
    DueState,
    PlanImpactAttributionKind,
    PlanImpactColorTier,
    PlanImpactReasonCode,
    PlanImpactReferenceKind,
    PlanImpactTargetKind,
    RunCandidateStrategyRole,
)
from core.shared.local_datetime import datetime_to_us

from .decision_delivery import project_official_delivery
from .decision_read_models import task_bounds
from .delivery_projection import delivery_batch_comparison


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
    """Per-batch active operation comparison counts (produced by ``_op_cmp_cte`` on the run side)."""

    op_total: int
    op_changed: int
    machine_change_count: int


_ZERO_OP_SUMMARY = BatchOperationChangeSummary(op_total=0, op_changed=0, machine_change_count=0)


def _slack_hours(after: Optional[Mapping[str, Any]]) -> Optional[float]:
    """``deadline_exclusive - new_finish`` in hours; negative when overdue."""
    if (
        after is None
        or not after["schedule_complete"]
        or after["due_state"] != DueState.SPECIFIED.value
        or after["planned_finish"] is None
        or after["delivery_deadline_exclusive"] is None
    ):
        return None
    deadline = datetime.fromisoformat(after["delivery_deadline_exclusive"])
    finish = datetime.fromisoformat(after["planned_finish"])
    return (deadline - finish).total_seconds() / 3600.0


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
    shift_hours: Optional[float],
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
        or shift_hours is None
        or before["due_state"] != DueState.SPECIFIED.value
        or after["due_state"] != DueState.SPECIFIED.value
    ):
        return PlanImpactColorTier.NEUTRAL.value
    old_overdue = bool(before["is_overdue"])
    new_overdue = bool(after["is_overdue"])
    if not old_overdue and new_overdue:
        return PlanImpactColorTier.RED.value
    if old_overdue and new_overdue and shift_hours > 0:
        return PlanImpactColorTier.ORANGE.value
    if shift_hours > 0 or machine_change_count > 0:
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


def _combine_change_kinds(
    before: Optional[Mapping[str, Any]],
    after: Optional[Mapping[str, Any]],
    *,
    reference_available: bool,
    op_changed: int,
) -> tuple:
    if not reference_available or before is None or after is None:
        return False, None, None, ["unknown"]
    comparable, delta = delivery_batch_comparison(before, after)
    base_kinds = delta["change_kinds"]
    if op_changed > 0:
        change_kinds = (
            ["operation_changed"]
            if base_kinds in (["unchanged"], ["unknown"])
            else [*base_kinds, "operation_changed"]
        )
    else:
        change_kinds = base_kinds
    return comparable, delta["finish_delta_hours"], delta["delay_delta_hours"], change_kinds


def classify_plan_impacts(
    *,
    reference_kind: str,
    before_by_ref: Mapping[str, Mapping[str, Any]],
    after_by_ref: Mapping[str, Mapping[str, Any]],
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

    Returns rows in permanent ``batch_ref`` order, carrying ``details`` (dict) for repository encoding; call
    ``bind_plan_impact_rows`` to attach persistence identity before repository insertion.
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
        closed_out_batch = (
            (after is not None and after["delivery_source"] == "closed_out_actual")
            or (before is not None and before["delivery_source"] == "closed_out_actual")
        )
        if not reference_available or membership == "reference_only" or (op_total == 0 and not closed_out_batch):
            op_changes_state = "unavailable"
        else:
            op_changes_state = "complete"

        comparable, shift_hours, delay_delta_hours, change_kinds = _combine_change_kinds(
            before, after, reference_available=reference_available, op_changed=op_changed
        )
        slack_hours = _slack_hours(after)
        color_tier = _classify_color_tier(
            reference_available=reference_available,
            membership_state=membership,
            comparable=comparable,
            before=before,
            after=after,
            shift_hours=shift_hours,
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
            "delay_delta_hours": delay_delta_hours,
            "op_total": op_total,
            "op_changed": op_changed,
            "op_unknown": op_unknown,
            "op_changes_state": op_changes_state,
            "attention_kinds": _attention_kinds(after),
            "target_is_overdue": after["is_overdue"] if after is not None else None,
            "target_delay_hours": after["delay_hours"] if after is not None else None,
            "target_deferred_count": after["deferred_operation_count"] if after is not None else 0,
            "target_unplanned_count": after["ordinary_unscheduled_operation_count"] if after is not None else 0,
            "target_task_bounds_us": list(target_bounds) if target_bounds is not None else None,
            "reference_task_bounds_us": list(ref_bounds) if ref_bounds is not None else None,
        }
        rows.append({
            "batch_ref": batch_ref, "batch_id": head.batch_id, "plan_code": head.plan_code,
            "part_no": head.part_no, "part_name": head.part_name, "due_date": due_date,
            "is_pinned": 1 if head.is_pinned else 0, "color_tier": color_tier,
            "old_finish_at": old_finish_at, "new_finish_at": new_finish_at,
            "shift_hours": shift_hours, "slack_hours": slack_hours,
            "machine_change_count": machine_change_count,
            "attribution_kind": attribution_kind, "reason_code": reason_code,
            "details": details,
        })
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


def build_run_impact_context(
    *,
    facts: Any,
    batch_refs: Sequence[str],
    official_available: bool,
    official_plan_ref: Optional[str],
    official_tasks: Sequence[Mapping[str, Any]],
    official_intervals: Mapping[str, Any],
    side_batches: Sequence[Mapping[str, Any]],
    candidates: Sequence[Mapping[str, Any]],
    original_infeasible_batch_refs: AbstractSet[str],
) -> Dict[str, Any]:
    """Assemble pickleable per-run impact inputs outside the persistence write lock."""
    admitted_set = set(batch_refs)
    baseline_heads = (
        {row["batch_ref"]: row for row in facts.baseline_archive.batches.values()}
        if official_available
        else {}
    )
    baseline_batch_refs = sorted(baseline_heads) if official_available else []
    extra_baseline_refs = [ref for ref in baseline_batch_refs if ref not in admitted_set]

    headers: Dict[str, Dict[str, Any]] = {}
    for ref in batch_refs:
        batch = facts.related("Batches", facts.batch_id(ref))
        version_head = baseline_heads.get(ref)
        headers[ref] = {
            "batch_id": batch["batch_id"], "plan_code": batch["plan_code"],
            "part_no": batch["part_no"], "part_name": batch["part_name"],
            "is_pinned": bool(batch["pinned"]),
            "due_date_changed": version_head is not None and batch["due_date"] != version_head["due_date"],
        }
    live_batch_ids = facts.batch_ids_by_ref
    for ref in extra_baseline_refs:
        head = baseline_heads[ref]
        live_batch_id = live_batch_ids.get(ref)
        is_pinned = bool(facts.related("Batches", live_batch_id)["pinned"]) if live_batch_id is not None else False
        headers[ref] = {
            "batch_id": head["batch_id"], "plan_code": head["plan_code"],
            "part_no": head["part_no"], "part_name": head["part_name"],
            "is_pinned": is_pinned, "due_date_changed": False,
        }

    deliveries_by_side: Dict[str, Dict[str, Mapping[str, Any]]] = defaultdict(dict)
    bounds_by_side: Dict[str, Dict[str, Optional[Sequence[int]]]] = defaultdict(dict)
    for row in side_batches:
        detail = row["detail"]
        deliveries_by_side[row["side_key"]][row["batch_ref"]] = detail["delivery"]
        bounds_by_side[row["side_key"]][row["batch_ref"]] = detail["task_bounds_us"]
    if official_available and extra_baseline_refs:
        for item in project_official_delivery(
            facts, official_tasks, extra_baseline_refs, admitted_batch_refs=frozenset(), intervals=official_intervals
        ):
            deliveries_by_side["official"][item["batch_ref"]] = item
        extra_set = set(extra_baseline_refs)
        extra_tasks_by_batch: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
        for task in official_tasks:
            if task["batch_ref"] in extra_set:
                extra_tasks_by_batch[task["batch_ref"]].append(task)
        for ref in extra_baseline_refs:
            batch_tasks = extra_tasks_by_batch[ref]
            if batch_tasks:
                low, high = task_bounds(batch_tasks, official_intervals)
                bounds_by_side["official"][ref] = [datetime_to_us(low), datetime_to_us(high)]
            else:
                bounds_by_side["official"][ref] = None

    return {
        "admitted_batch_refs": list(batch_refs),
        "baseline_batch_refs": baseline_batch_refs,
        "official_available": official_available,
        "official_plan_ref": official_plan_ref,
        "headers": headers,
        "deliveries_by_side": dict(deliveries_by_side),
        "bounds_by_side": dict(bounds_by_side),
        "candidates": [{"candidate_ref": row["candidate_ref"], "strategy_role": row["strategy_role"]} for row in candidates],
        "original_infeasible_batch_refs": sorted(original_infeasible_batch_refs),
    }


def build_published_run_impact_rows(
    impact_context: Mapping[str, Any],
    *,
    pair_op_summaries: Callable[[str, str], Mapping[str, BatchOperationChangeSummary]],
    active_op_counts: Callable[[str], Mapping[str, int]],
) -> List[Dict[str, Any]]:
    """Build all ``WorkbenchPlanImpacts`` rows for a published run inside its persistence transaction."""
    admitted_refs = frozenset(impact_context["admitted_batch_refs"])
    baseline_refs = frozenset(impact_context["baseline_batch_refs"])
    official_available: bool = impact_context["official_available"]
    official_plan_ref: Optional[str] = impact_context["official_plan_ref"]
    headers_by_ref = {ref: BatchImpactHeader(**raw) for ref, raw in impact_context["headers"].items()}
    deliveries_by_side = impact_context["deliveries_by_side"]
    bounds_by_side = impact_context["bounds_by_side"]
    candidates = impact_context["candidates"]
    infeasible_refs = frozenset(impact_context["original_infeasible_batch_refs"])
    if not candidates:
        return []

    active_counts = active_op_counts(candidates[0]["candidate_ref"])
    zero_change_summaries = {
        ref: BatchOperationChangeSummary(op_total=count, op_changed=0, machine_change_count=0)
        for ref, count in active_counts.items()
    }
    cand_pair_cache: Dict[Tuple[str, str], Mapping[str, BatchOperationChangeSummary]] = {}
    for idx, left in enumerate(candidates):
        left_ref = left["candidate_ref"]
        for right in candidates[idx + 1 :]:
            right_ref = right["candidate_ref"]
            pair_key = (left_ref, right_ref) if left_ref < right_ref else (right_ref, left_ref)
            cand_pair_cache[pair_key] = pair_op_summaries(left_ref, right_ref)

    all_rows: List[Dict[str, Any]] = []
    official_deliveries = deliveries_by_side["official"]
    official_bounds = bounds_by_side["official"]

    for target in candidates:
        target_ref = target["candidate_ref"]
        strategy_role = target["strategy_role"]
        target_deliveries = deliveries_by_side[target_ref]
        target_bounds = bounds_by_side[target_ref]

        pairs: List[Tuple[str, str, Any, Mapping[str, BatchOperationChangeSummary], AbstractSet[str], Any]]
        if official_available:
            assert official_plan_ref is not None
            pairs = [(
                PlanImpactReferenceKind.OFFICIAL_PLAN.value, official_plan_ref,
                official_deliveries, pair_op_summaries("official", target_ref),
                baseline_refs, official_bounds,
            )]
        else:
            pairs = [(
                PlanImpactReferenceKind.NONE.value, "",
                official_deliveries, zero_change_summaries,
                frozenset(), official_bounds,
            )]
        for reference in candidates:
            other_ref = reference["candidate_ref"]
            op_summaries = (
                zero_change_summaries
                if other_ref == target_ref
                else cand_pair_cache[(target_ref, other_ref) if target_ref < other_ref else (other_ref, target_ref)]
            )
            pairs.append((
                PlanImpactReferenceKind.RUN_CANDIDATE.value, other_ref,
                deliveries_by_side[other_ref], op_summaries,
                admitted_refs, bounds_by_side[other_ref],
            ))
        for ref_kind, ref_ref, before_by_ref, op_summaries, ref_members, ref_bounds in pairs:
            all_rows.extend(bind_plan_impact_rows(
                classify_plan_impacts(
                    reference_kind=ref_kind,
                    before_by_ref=before_by_ref, after_by_ref=target_deliveries,
                    headers_by_ref=headers_by_ref, op_summaries_by_ref=op_summaries,
                    reference_member_refs=ref_members, target_member_refs=admitted_refs,
                    target_bounds_by_ref=target_bounds, reference_bounds_by_ref=ref_bounds,
                    attribution_kind=impact_attribution(
                        strategy_role=strategy_role, target_ref=target_ref,
                        reference_kind=ref_kind, reference_ref=ref_ref,
                    ),
                    original_infeasible_batch_refs=infeasible_refs,
                ),
                target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value, target_ref=target_ref,
                reference_kind=ref_kind, reference_ref=ref_ref,
            ))
    return all_rows
