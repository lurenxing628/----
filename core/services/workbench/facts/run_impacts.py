"""A run's plan impact inputs, prepared with its decision read models before the completion transaction.

``RunOperationChanges`` compares the operations of the run's sides (the official plan and every candidate) and
``RunImpactAdmission`` joins their deliveries to the decision round; ``build_published_run_impact_rows`` hands both to
the shared batch-level calculator (``plan_impacts``) for every target and reference pair.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import AbstractSet, Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from core.models.enums import DueState, PlanImpactReferenceKind, PlanImpactTargetKind

from .delivery_projection import DeliveryProjection, DeliveryRequest
from .plan_impacts import (
    BatchImpactHeader,
    BatchOperationChangeSummary,
    bind_plan_impact_rows,
    classify_plan_impacts,
    impact_attribution,
)

#: One operation on one side: whether it is active (not an unarranged operation of a batch that closed out whole) and,
#: when arranged, its compared values (``_COMPARED_FIELDS`` in order); ``None`` when unarranged.
_SideOperation = Tuple[bool, Optional[Tuple[Any, ...]]]
_COMPARED_FIELDS = ("start_us", "end_us", "machine_identity", "operator_identity", "supplier_identity", "source")
_MACHINE = _COMPARED_FIELDS.index("machine_identity")
#: Sentinel pair index when ``before_idx == after_idx`` (self-comparison or shared canonical arrangement): skips Go
#: pair evaluation and computes the identical zero-change delta deterministically from the target verdict.
_SELF_PAIR = -1


def _side_operation(row: Mapping[str, Any]) -> _SideOperation:
    arranged = row["arranged"] == 1
    active = arranged or row["allocation_state"] != "completed"
    return active, tuple(row[name] for name in _COMPARED_FIELDS) if arranged else None


def _self_delivery_impact(projection: DeliveryProjection, after: int, delivery: Mapping[str, Any]) -> Dict[str, Any]:
    """Deterministic delivery impact for comparing an admitted batch row against itself (matches
    ``solver_go/internal/project/delivery.go:compareDelivery(a, a, av, av)`` identically without a Go pair)."""
    base = projection.impact(after, None)
    whole = delivery["planned_finish"] is not None
    known = base["target_delay_us"] is not None
    change_kinds = ["unknown"] if not whole or delivery["due_state"] == DueState.INVALID.value else ["unchanged"]
    return {
        **base,
        "comparison": (
            True,
            {
                "finish_delta_us": 0 if whole else None,
                "delay_delta_us": 0 if known else None,
                "change_kinds": change_kinds,
            },
        ),
    }


class RunOperationChanges:
    """A run's operation comparisons between its sides (``"official"`` and each candidate ref), from the read model's
    ``operation_catalog`` and ``side_operations`` (every side holds a row for every catalogued operation).

    The write side of the rule the decision drill-down reads with ``workbench_run_repo._OP_CMP_CTE``: an operation is
    compared while both sides hold it active (``_ACTIVE_OP_CMP_SQL``); it changed when exactly one side arranged it or
    both did and a compared value differs; its machine changed only between two arrangements whose machine identities
    differ (``_MACHINE_CHANGED_SQL``). A machine identity is ``resource_identity_token``, the machines the arrangement
    occupies in order, so an operation occupying M1, then M2, then M1 again is one identity and at most one change.
    Every count is symmetric in its two sides, so each unordered canonical side pair is one ordered scan over the
    catalogued operations, kept for this run; what direction the change goes (an addition or a removal, the delivery
    difference, its attribution) is the callers'."""

    def __init__(
        self,
        operation_catalog: Sequence[Mapping[str, Any]],
        side_operations: Sequence[Mapping[str, Any]],
        *,
        canonical_by_side: Optional[Mapping[str, str]] = None,
    ) -> None:
        self._batch_refs = tuple(row["batch_ref"] for row in operation_catalog)
        self._canonical: Dict[str, str] = dict(canonical_by_side) if canonical_by_side else {}
        by_side: Dict[str, Dict[str, _SideOperation]] = defaultdict(dict)
        for row in side_operations:
            side = row["side_key"]
            if side != self._canonical.get(side, side):
                continue
            by_side[side][row["operation_ref"]] = _side_operation(row)
        self._sides = {
            side: tuple(operations[row["operation_ref"]] for row in operation_catalog)
            for side, operations in by_side.items()
        }
        self._summaries: Dict[Tuple[str, str], Dict[str, BatchOperationChangeSummary]] = {}

    def batch_summaries(self, ref_side: str, sel_side: str) -> Mapping[str, BatchOperationChangeSummary]:
        """Per-batch ``(op_total, op_changed, machine_change_count)`` between ``ref_side`` and ``sel_side``, shared by
        both orders of the canonical pair; a batch without an operation active on both sides has none. A side against
        itself (or a candidate sharing the same canonical arrangement) counts its active operations, none changed."""
        c_ref = self._canonical.get(ref_side, ref_side)
        c_sel = self._canonical.get(sel_side, sel_side)
        pair = (c_ref, c_sel) if c_ref <= c_sel else (c_sel, c_ref)
        if pair not in self._summaries:
            self._summaries[pair] = self._scan(*pair)
        return self._summaries[pair]

    def _scan(self, ref_side: str, sel_side: str) -> Dict[str, BatchOperationChangeSummary]:
        totals: Dict[str, int] = defaultdict(int)
        if ref_side == sel_side:
            for batch_ref, (active, _arranged) in zip(self._batch_refs, self._sides[ref_side]):
                if active:
                    totals[batch_ref] += 1
            return {
                batch_ref: BatchOperationChangeSummary(op_total=total, op_changed=0, machine_change_count=0)
                for batch_ref, total in totals.items()
            }
        changed: Dict[str, int] = defaultdict(int)
        machines: Dict[str, int] = defaultdict(int)
        for batch_ref, (ref_active, before), (sel_active, after) in zip(
            self._batch_refs, self._sides[ref_side], self._sides[sel_side]
        ):
            if not (ref_active and sel_active):
                continue
            totals[batch_ref] += 1
            if before is not None and after is not None:
                if before != after:
                    changed[batch_ref] += 1
                    if before[_MACHINE] != after[_MACHINE]:
                        machines[batch_ref] += 1
            elif before is not None or after is not None:
                changed[batch_ref] += 1
        return {
            batch_ref: BatchOperationChangeSummary(
                op_total=total, op_changed=changed[batch_ref], machine_change_count=machines[batch_ref]
            )
            for batch_ref, total in totals.items()
        }


@dataclass(frozen=True)
class RunImpactContext:
    """A run's plan impact inputs (``RunImpactAdmission.context``): every side's delivery rows and task bounds by batch
    ref, the side being ``official`` or a candidate ref, and ``delivery_impacts[target][reference side][batch_ref]``,
    the target batch's ``DeliveryProjection.impact``."""

    admitted_batch_refs: FrozenSet[str]
    baseline_batch_refs: FrozenSet[str]
    official_available: bool
    official_plan_ref: Optional[str]
    headers: Mapping[str, BatchImpactHeader]
    deliveries_by_side: Mapping[str, Mapping[str, Mapping[str, Any]]]
    bounds_by_side: Mapping[str, Mapping[str, Optional[Sequence[int]]]]
    delivery_impacts: Mapping[str, Mapping[str, Mapping[str, Mapping[str, Any]]]]
    candidates: Sequence[Mapping[str, Any]]
    original_infeasible_batch_refs: AbstractSet[str]
    canonical_by_side: Mapping[str, str] = field(default_factory=dict)


class RunImpactAdmission:
    """A run's plan impact inputs over the admitted batches. Its deliveries join the decision round's one
    ``DeliveryRequest``: the official side's admitted rows as saved (``DeliveryRequest.saved``) and every candidate's
    rows (``candidate_indices``, each in ``batch_refs`` order), each distinct canonical target/reference batch pair
    registered once (self-comparisons and shared-canonical pairs skip Go pair evaluation). Candidate impacts never
    emit ``reference_only`` rows for batches outside the admitted set."""

    def __init__(
        self,
        request: DeliveryRequest,
        facts: Any,
        *,
        batch_refs: Sequence[str],
        official_available: bool,
        official_rows: Sequence[Mapping[str, Any]],
        candidate_indices: Mapping[str, Sequence[int]],
        canonical_by_side: Optional[Mapping[str, str]] = None,
    ) -> None:
        admitted_set = frozenset(batch_refs)
        baseline_heads = (
            {row["batch_ref"]: row for row in facts.baseline_archive.batches.values()} if official_available else {}
        )
        self._batch_refs = admitted_set
        self._official_available = official_available
        self._baseline_batch_refs = frozenset(baseline_heads) & admitted_set
        self._canonical: Dict[str, str] = dict(canonical_by_side) if canonical_by_side else {}

        headers: Dict[str, BatchImpactHeader] = {}
        for ref in batch_refs:
            batch = facts.related("Batches", facts.batch_id(ref))
            version_head = baseline_heads.get(ref)
            headers[ref] = BatchImpactHeader(
                batch_id=batch["batch_id"],
                plan_code=batch["plan_code"],
                part_no=batch["part_no"],
                part_name=batch["part_name"],
                is_pinned=bool(batch["pinned"]),
                due_date_changed=version_head is not None and batch["due_date"] != version_head["due_date"],
            )
        self._headers = headers

        # 没有正式参照时目标只跟自己的候选参照配对，正式侧不进对比；自比与共享 canonical 的两侧跳过 Go pair，
        # 不同候选复用同一 (before_idx, after_idx) 也只向内核登记一次。
        official = {row["batch_ref"]: request.saved(row) for row in official_rows} if official_available else {}
        canonical_sides: Dict[str, Dict[str, int]] = {"official": official}
        for cand_ref, indices in candidate_indices.items():
            c_ref = self._canonical.get(cand_ref, cand_ref)
            if c_ref not in canonical_sides:
                canonical_sides[c_ref] = dict(zip(batch_refs, indices))
        pair_cache: Dict[Tuple[int, int], int] = {}
        canonical_pairs: Dict[str, Dict[str, Dict[str, Tuple[int, Optional[int]]]]] = {}
        canonical_targets = [c_ref for c_ref in canonical_sides if c_ref != "official"]
        for c_target in canonical_targets:
            by_reference: Dict[str, Dict[str, Tuple[int, Optional[int]]]] = {}
            for c_reference, before in canonical_sides.items():
                by_ref: Dict[str, Tuple[int, Optional[int]]] = {}
                for ref, after in canonical_sides[c_target].items():
                    if ref not in before:
                        pair_id: Optional[int] = None
                    elif before[ref] == after:
                        pair_id = _SELF_PAIR
                    else:
                        key = (before[ref], after)
                        pair_id = pair_cache.get(key)
                        if pair_id is None:
                            pair_id = pair_cache[key] = request.pair(before[ref], after)
                    by_ref[ref] = (after, pair_id)
                by_reference[c_reference] = by_ref
            canonical_pairs[c_target] = by_reference
        self._candidate_refs = tuple(candidate_indices)
        self._canonical_pairs = canonical_pairs

    def context(
        self,
        projection: DeliveryProjection,
        *,
        official_plan_ref: Optional[str],
        side_batches: Sequence[Mapping[str, Any]],
        candidates: Sequence[Mapping[str, Any]],
        original_infeasible_batch_refs: AbstractSet[str],
    ) -> RunImpactContext:
        """The run's impact inputs read back from the projected delivery round."""
        deliveries_by_side: Dict[str, Dict[str, Mapping[str, Any]]] = defaultdict(dict)
        bounds_by_side: Dict[str, Dict[str, Optional[Sequence[int]]]] = defaultdict(dict)
        for row in side_batches:
            detail = row["detail"]
            deliveries_by_side[row["side_key"]][row["batch_ref"]] = detail["delivery"]
            bounds_by_side[row["side_key"]][row["batch_ref"]] = detail["task_bounds_us"]
        canonical_impacts: Dict[str, Dict[str, Dict[str, Dict[str, Any]]]] = {
            c_target: {
                c_reference: {
                    ref: (
                        _self_delivery_impact(projection, after, deliveries_by_side[c_target][ref])
                        if pair == _SELF_PAIR
                        else projection.impact(after, pair)
                    )
                    for ref, (after, pair) in by_ref.items()
                }
                for c_reference, by_ref in references.items()
            }
            for c_target, references in self._canonical_pairs.items()
        }
        delivery_impacts: Dict[str, Dict[str, Mapping[str, Mapping[str, Any]]]] = {}
        for target in self._candidate_refs:
            c_target = self._canonical.get(target, target)
            target_map = canonical_impacts[c_target]
            delivery_impacts[target] = {
                "official": target_map["official"],
                **{other: target_map[self._canonical.get(other, other)] for other in self._candidate_refs},
            }
        return RunImpactContext(
            admitted_batch_refs=self._batch_refs,
            baseline_batch_refs=self._baseline_batch_refs,
            official_available=self._official_available,
            official_plan_ref=official_plan_ref,
            headers=self._headers,
            deliveries_by_side=dict(deliveries_by_side),
            bounds_by_side=dict(bounds_by_side),
            delivery_impacts=delivery_impacts,
            candidates=candidates,
            original_infeasible_batch_refs=original_infeasible_batch_refs,
            canonical_by_side=dict(self._canonical),
        )


def build_published_run_impact_rows(
    context: RunImpactContext,
    *,
    changes: RunOperationChanges,
) -> List[Dict[str, Any]]:
    """Build all ``WorkbenchPlanImpacts`` rows for a published run from its read models, before its persistence
    transaction: every delivery impact was projected with the read models (``RunImpactAdmission.context``) and every
    operation comparison is one of the run's ``changes``. Each target pairs with the official plan (none when it is
    unavailable: only the target's own active operations count, its comparison with itself) and with every candidate,
    itself included. Identical canonical pairs reuse classified rows with target-specific ``attribution_kind``."""
    admitted_refs = context.admitted_batch_refs
    deliveries_by_side = context.deliveries_by_side
    bounds_by_side = context.bounds_by_side
    candidates = context.candidates
    canonical = context.canonical_by_side or {}

    all_rows: List[Dict[str, Any]] = []
    official_deliveries = deliveries_by_side["official"]
    official_bounds = bounds_by_side["official"]
    classified_cache: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}

    for target in candidates:
        target_ref: str = target["candidate_ref"]
        c_target: str = canonical.get(target_ref, target_ref)
        strategy_role = target["strategy_role"]
        target_deliveries = deliveries_by_side[target_ref]
        target_bounds = bounds_by_side[target_ref]
        target_impacts = context.delivery_impacts[target_ref]

        pairs: List[Tuple[str, str, str, Any, Any, Mapping[str, BatchOperationChangeSummary], AbstractSet[str], Any]]
        if context.official_available:
            assert context.official_plan_ref is not None
            pairs = [
                (
                    PlanImpactReferenceKind.OFFICIAL_PLAN.value,
                    context.official_plan_ref,
                    "official",
                    official_deliveries,
                    target_impacts["official"],
                    changes.batch_summaries("official", target_ref),
                    context.baseline_batch_refs,
                    official_bounds,
                )
            ]
        else:
            pairs = [
                (
                    PlanImpactReferenceKind.NONE.value,
                    "",
                    "none",
                    official_deliveries,
                    target_impacts["official"],
                    changes.batch_summaries(target_ref, target_ref),
                    frozenset(),
                    official_bounds,
                )
            ]
        for reference in candidates:
            other_ref: str = reference["candidate_ref"]
            c_other: str = canonical.get(other_ref, other_ref)
            pairs.append(
                (
                    PlanImpactReferenceKind.RUN_CANDIDATE.value,
                    other_ref,
                    c_other,
                    deliveries_by_side[other_ref],
                    target_impacts[other_ref],
                    changes.batch_summaries(other_ref, target_ref),
                    admitted_refs,
                    bounds_by_side[other_ref],
                )
            )
        for ref_kind, ref_ref, c_ref, before_by_ref, impacts_by_ref, op_summaries, ref_members, ref_bounds in pairs:
            attribution = impact_attribution(
                strategy_role=strategy_role,
                target_ref=target_ref,
                reference_kind=ref_kind,
                reference_ref=ref_ref,
            )
            cache_key = (ref_kind, c_ref, c_target)
            base_rows = classified_cache.get(cache_key)
            if base_rows is None:
                base_rows = classify_plan_impacts(
                    reference_kind=ref_kind,
                    before_by_ref=before_by_ref,
                    after_by_ref=target_deliveries,
                    delivery_impacts_by_ref=impacts_by_ref,
                    headers_by_ref=context.headers,
                    op_summaries_by_ref=op_summaries,
                    reference_member_refs=ref_members,
                    target_member_refs=admitted_refs,
                    target_bounds_by_ref=target_bounds,
                    reference_bounds_by_ref=ref_bounds,
                    attribution_kind=attribution,
                    original_infeasible_batch_refs=context.original_infeasible_batch_refs,
                )
                classified_cache[cache_key] = base_rows
                classified_rows = base_rows
            else:
                classified_rows = [{**row, "attribution_kind": attribution} for row in base_rows]
            all_rows.extend(
                bind_plan_impact_rows(
                    classified_rows,
                    target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
                    target_ref=target_ref,
                    reference_kind=ref_kind,
                    reference_ref=ref_ref,
                )
            )
    return all_rows
