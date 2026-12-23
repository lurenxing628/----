"""Trial batch-level plan impacts backed by the shared Batch 5 impact calculator and repository."""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, AbstractSet, Any, Dict, Iterable, List, Mapping, Sequence, Tuple

from core.models.enums import (
    PlanImpactAttributionKind,
    PlanImpactColorTier,
    PlanImpactReferenceKind,
    PlanImpactTargetKind,
)
from core.services.workbench.facts.delay_diagnosis_copy import admit_public_delay_diagnosis
from core.services.workbench.facts.plan_impacts import (
    BatchImpactHeader,
    BatchOperationChangeSummary,
    bind_plan_impact_rows,
    classify_plan_impacts,
    projected_machine_change_count,
)
from core.services.workbench.facts.trial_policy import root_base
from core.services.workbench.run.decision_impact import impact_public_hours
from core.services.workbench.run.schedule_row_constraints import TrialRowFacts
from data.repositories.workbench_plan_impacts_repo import (
    EncodedImpactRow,
    WorkbenchPlanImpactsRepository,
    encode_impact_rows,
)

from .arrangements import TrialOperationChange, trial_row_change

if TYPE_CHECKING:
    from .delivery import TrialDelivery


def trial_impact_reference(admission: Mapping[str, Any]) -> Tuple[str, str]:
    """The ``(reference_kind, reference_ref)`` pair for a trial draft or scenario against its root base."""
    base = root_base(admission)
    if "candidate_ref" in base:
        return PlanImpactReferenceKind.RUN_CANDIDATE.value, base["candidate_ref"]
    return PlanImpactReferenceKind.OFFICIAL_PLAN.value, base["plan_ref"]


def trial_baseline_label(admission: Mapping[str, Any]) -> str:
    """The history ``comparison_baseline`` token for a trial scenario against its root base."""
    base = root_base(admission)
    if "candidate_ref" in base:
        return "candidate:" + base["candidate_ref"]
    return "plan:" + base["plan_ref"]


def impact_color_summary(rows: Iterable[Mapping[str, Any]]) -> Dict[str, int]:
    """Count impact rows per ``PlanImpactColorTier`` (all five tiers always present)."""
    counts = {tier.value: 0 for tier in PlanImpactColorTier}
    for row in rows:
        counts[row["color_tier"]] += 1
    return counts


def _collect_operation_changes(
    rows: Sequence[Mapping[str, Any]],
    *,
    participating_refs: AbstractSet[str],
    contexts: Mapping[str, Mapping[str, Any]],
    effective_refs: AbstractSet[str],
    closed_out_unarranged_refs: AbstractSet[str],
    trial_rows: Mapping[str, TrialRowFacts],
    origin: Any,
    include_rows: bool,
) -> Tuple[Dict[str, BatchOperationChangeSummary], Dict[str, TrialOperationChange]]:
    participating = participating_refs & effective_refs
    row_changes: Dict[str, TrialOperationChange] = {}
    changed: Dict[str, int] = defaultdict(int)
    moved: Dict[str, int] = defaultdict(int)
    for row in rows:
        change = trial_row_change(row, trial_rows[row["operation_ref"]], participating, origin=origin)
        if include_rows:
            row_changes[row["row_ref"]] = change
        if change.changed:
            batch_ref = row["original"]["batch_ref"]
            changed[batch_ref] += 1
            # 只计已证实的换设备；报工未记设备、无法证明的（machine_change_pending）不计。
            if change.machine_changed:
                moved[batch_ref] += 1
    totals: Dict[str, int] = defaultdict(int)
    for ref in effective_refs:
        if ref in closed_out_unarranged_refs:
            continue
        totals[contexts[ref]["batch_ref"]] += 1
    summaries = {
        batch_ref: BatchOperationChangeSummary(
            op_total=total,
            op_changed=changed[batch_ref],
            machine_change_count=moved[batch_ref],
        )
        for batch_ref, total in totals.items()
    }
    return summaries, row_changes


def trial_batch_summaries(
    rows: Sequence[Mapping[str, Any]],
    *,
    participating_refs: AbstractSet[str],
    contexts: Mapping[str, Mapping[str, Any]],
    effective_refs: AbstractSet[str],
    closed_out_unarranged_refs: AbstractSet[str],
    trial_rows: Mapping[str, TrialRowFacts],
    origin: Any,
) -> Dict[str, BatchOperationChangeSummary]:
    """Compute per-batch effective operation totals and change counts (``trial_row_change`` over each row's settled
    facts, ``trial_rows``) without keeping per-row changes."""
    summaries, _ = _collect_operation_changes(
        rows,
        participating_refs=participating_refs,
        contexts=contexts,
        effective_refs=effective_refs,
        closed_out_unarranged_refs=closed_out_unarranged_refs,
        trial_rows=trial_rows,
        origin=origin,
        include_rows=False,
    )
    return summaries


def trial_operation_summaries(
    rows: Sequence[Mapping[str, Any]],
    *,
    participating_refs: AbstractSet[str],
    contexts: Mapping[str, Mapping[str, Any]],
    effective_refs: AbstractSet[str],
    closed_out_unarranged_refs: AbstractSet[str],
    trial_rows: Mapping[str, TrialRowFacts],
    origin: Any,
) -> Tuple[Dict[str, BatchOperationChangeSummary], Dict[str, TrialOperationChange]]:
    """Compute effective operation totals (matching ``workbench_run_repo``'s active denominator) and each row's change
    (``TrialOperationChange`` by row ref), the one judgment its task shows."""
    return _collect_operation_changes(
        rows,
        participating_refs=participating_refs,
        contexts=contexts,
        effective_refs=effective_refs,
        closed_out_unarranged_refs=closed_out_unarranged_refs,
        trial_rows=trial_rows,
        origin=origin,
        include_rows=True,
    )


def _headers_from_origin(origin: Any, reference_kind: str) -> Dict[str, BatchImpactHeader]:
    source_heads = (
        origin.source.document["batch_heads"] if reference_kind == PlanImpactReferenceKind.OFFICIAL_PLAN.value else None
    )
    participating = origin.participating_batch_refs
    headers: Dict[str, BatchImpactHeader] = {}
    for batch_ref, batch in origin.delivery_batches.items():
        in_trial = batch_ref in participating
        due_changed = bool(
            source_heads is not None and in_trial and batch["due_date"] != source_heads[batch_ref]["due_date"]
        )
        headers[batch_ref] = BatchImpactHeader(
            batch_id=batch["batch_id"],
            plan_code=batch["plan_code"],
            part_no=batch["part_no"],
            part_name=batch["part_name"],
            is_pinned=origin.is_pinned(batch_ref),
            due_date_changed=due_changed,
        )
    return headers


def build_trial_impacts(
    op_summaries_by_ref: Mapping[str, BatchOperationChangeSummary],
    delivery: TrialDelivery,
    origin: Any,
) -> List[Dict[str, Any]]:
    """Compute classified trial batch impact rows with both sides' delivery rows (``delivery_sides``) attached inside
    ``details``."""
    reference_kind, _reference_ref = trial_impact_reference(origin.admission)
    headers_by_ref = _headers_from_origin(origin, reference_kind)
    reference_member_refs = frozenset(origin.batches)
    before, after = delivery.before, delivery.after
    target_member_refs = frozenset(after)
    classified = classify_plan_impacts(
        reference_kind=reference_kind,
        before_by_ref=before,
        after_by_ref=after,
        delivery_impacts_by_ref=delivery.impacts,
        headers_by_ref=headers_by_ref,
        op_summaries_by_ref=op_summaries_by_ref,
        reference_member_refs=reference_member_refs,
        target_member_refs=target_member_refs,
        target_bounds_by_ref={},
        reference_bounds_by_ref={},
        attribution_kind=PlanImpactAttributionKind.PLAN_DIFFERENCE.value,
        original_infeasible_batch_refs=frozenset(),
    )
    # 每行的 details 是 classify_plan_impacts 刚为它新建的，直接补上两侧交付。
    for row in classified:
        batch_ref = row["batch_ref"]
        row["details"].update(before=before[batch_ref], after=after.get(batch_ref))
    return classified


def project_trial_impact_row(
    row: Mapping[str, Any],
    *,
    nav_context: Mapping[str, Any],
    basis: str,
) -> Dict[str, Any]:
    """Project one classified or persisted trial impact row to its public DTO shape."""
    details = row["details"]
    batch_ref = row["batch_ref"]
    row_nav = {**nav_context, "batch_ref": batch_ref}
    raw_before = details["before"]
    raw_after = details["after"]
    before = {
        **raw_before,
        "delay_diagnosis": admit_public_delay_diagnosis(
            raw_before,
            basis=basis,
            carrier="trial",
            nav_context=row_nav,
        ),
    }
    after = (
        None
        if raw_after is None
        else {
            **raw_after,
            "delay_diagnosis": admit_public_delay_diagnosis(
                raw_after,
                basis=basis,
                carrier="trial",
                nav_context=row_nav,
            ),
        }
    )
    meta_side = before if after is None else after
    return {
        "batch_ref": row["batch_ref"],
        "batch_id": row["batch_id"],
        "plan_code": row["plan_code"],
        "part_no": row["part_no"],
        "part_name": row["part_name"],
        "part_label": meta_side["part_label"],
        "quantity": meta_side["quantity"],
        "priority": meta_side["priority"],
        "due_date": row["due_date"],
        "due_state": meta_side["due_state"],
        "due_issue": meta_side["due_issue"],
        "is_pinned": bool(row["is_pinned"]),
        "color_tier": row["color_tier"],
        "old_finish_at": row["old_finish_at"],
        "new_finish_at": row["new_finish_at"],
        **impact_public_hours(row),
        "machine_change_count": projected_machine_change_count(row),
        "op_total": details["op_total"],
        "op_changed": details["op_changed"],
        "op_changes_state": details["op_changes_state"],
        "change_kinds": details["change_kinds"],
        "attention_kinds": details["attention_kinds"],
        "comparable": details["comparable"],
        "still_overdue": details["still_overdue"],
        "due_date_changed": details["due_date_changed"],
        "attribution_kind": row["attribution_kind"],
        "reason_code": row["reason_code"],
        "membership_state": details["membership_state"],
        "before": before,
        "after": after,
    }


def encode_trial_impacts(
    admission: Mapping[str, Any],
    *,
    scenario_ref: str,
    classified_rows: Sequence[Mapping[str, Any]],
) -> Tuple[EncodedImpactRow, ...]:
    """A trial scenario's batch impacts bound to it against its root base and encoded once, materialized before the
    write lock; its save writes them as they are (``WorkbenchPlanImpactsRepository.insert_encoded``)."""
    reference_kind, reference_ref = trial_impact_reference(admission)
    return tuple(
        encode_impact_rows(
            bind_plan_impact_rows(
                classified_rows,
                target_kind=PlanImpactTargetKind.TRIAL_SCENARIO.value,
                target_ref=scenario_ref,
                reference_kind=reference_kind,
                reference_ref=reference_ref,
            )
        )
    )


def load_trial_impacts(
    conn: Any,
    admission: Mapping[str, Any],
    *,
    scenario_ref: str,
) -> List[Dict[str, Any]]:
    """Read a saved trial scenario's full batch impacts against its root base."""
    reference_kind, reference_ref = trial_impact_reference(admission)
    return WorkbenchPlanImpactsRepository(conn).list_impacts(
        target_kind=PlanImpactTargetKind.TRIAL_SCENARIO.value,
        target_ref=scenario_ref,
        reference_kind=reference_kind,
        reference_ref=reference_ref,
    )


def load_trial_impact_summary(
    conn: Any,
    admission: Mapping[str, Any],
    *,
    scenario_ref: str,
) -> Dict[str, int]:
    """Read a saved trial scenario's five-tier color counts without decoding per-batch details."""
    reference_kind, reference_ref = trial_impact_reference(admission)
    return WorkbenchPlanImpactsRepository(conn).color_tier_summary(
        target_kind=PlanImpactTargetKind.TRIAL_SCENARIO.value,
        target_ref=scenario_ref,
        reference_kind=reference_kind,
        reference_ref=reference_ref,
    )
