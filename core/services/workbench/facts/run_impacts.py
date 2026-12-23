"""A run's plan impact inputs, prepared with its decision read models before the completion transaction.

``RunOperationChanges`` compares the operations of the run's sides (the official plan and every candidate) and
``RunImpactAdmission`` joins their deliveries to the decision round; ``build_published_run_impact_rows`` hands both to
the shared batch-level calculator (``plan_impacts``) for every target and reference pair.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import AbstractSet, Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from core.models.enums import PlanImpactReferenceKind, PlanImpactTargetKind
from core.shared.local_datetime import datetime_to_us

from .decision_delivery import admit_official_delivery
from .decision_read_models import task_bounds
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


def _side_operation(row: Mapping[str, Any]) -> _SideOperation:
    arranged = row["arranged"] == 1
    active = arranged or row["allocation_state"] != "completed"
    return active, tuple(row[name] for name in _COMPARED_FIELDS) if arranged else None


class RunOperationChanges:
    """A run's operation comparisons between its sides (``"official"`` and each candidate ref), from the read model's
    ``operation_catalog`` and ``side_operations`` (every side holds a row for every catalogued operation).

    The write side of the rule the decision drill-down reads with ``workbench_run_repo._OP_CMP_CTE``: an operation is
    compared while both sides hold it active (``_ACTIVE_OP_CMP_SQL``); it changed when exactly one side arranged it or
    both did and a compared value differs; its machine changed only between two arrangements whose machine identities
    differ (``_MACHINE_CHANGED_SQL``). A machine identity is ``resource_identity_token``, the machines the arrangement
    occupies in order, so an operation occupying M1, then M2, then M1 again is one identity and at most one change.
    Every count is symmetric in its two sides, so each unordered side pair is one ordered scan over the catalogued
    operations, kept for this run; what direction the change goes (an addition or a removal, the delivery difference,
    its attribution) is the callers'."""

    def __init__(
        self, operation_catalog: Sequence[Mapping[str, Any]], side_operations: Sequence[Mapping[str, Any]]
    ) -> None:
        self._batch_refs = tuple(row["batch_ref"] for row in operation_catalog)
        by_side: Dict[str, Dict[str, _SideOperation]] = defaultdict(dict)
        for row in side_operations:
            by_side[row["side_key"]][row["operation_ref"]] = _side_operation(row)
        self._sides = {
            side: tuple(operations[row["operation_ref"]] for row in operation_catalog)
            for side, operations in by_side.items()
        }
        self._summaries: Dict[Tuple[str, str], Dict[str, BatchOperationChangeSummary]] = {}

    def batch_summaries(self, ref_side: str, sel_side: str) -> Mapping[str, BatchOperationChangeSummary]:
        """Per-batch ``(op_total, op_changed, machine_change_count)`` between ``ref_side`` and ``sel_side``, shared by
        both orders of the pair; a batch without an operation active on both sides has none. A side against itself
        counts its active operations, none changed."""
        pair = (ref_side, sel_side) if ref_side <= sel_side else (sel_side, ref_side)
        if pair not in self._summaries:
            self._summaries[pair] = self._scan(*pair)
        return self._summaries[pair]

    def _scan(self, ref_side: str, sel_side: str) -> Dict[str, BatchOperationChangeSummary]:
        totals: Dict[str, int] = defaultdict(int)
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


class RunImpactAdmission:
    """A run's plan impact inputs. Its deliveries join the decision round's one ``DeliveryRequest``: the official side's
    admitted rows as saved (``DeliveryRequest.saved``), the batches only the baseline version held under the official
    plan (``admit_official_delivery`` over their own tasks, picked out of ``official_tasks`` in the one scan that bounds
    them) and every candidate's rows (``candidate_indices``, each in ``batch_refs`` order), each target candidate's
    batch paired with every reference side holding it. ``context`` reads them back once the request is projected,
    outside the persistence write lock."""

    def __init__(
        self,
        request: DeliveryRequest,
        facts: Any,
        *,
        batch_refs: Sequence[str],
        official_available: bool,
        official_rows: Sequence[Mapping[str, Any]],
        official_tasks: Sequence[Mapping[str, Any]],
        official_intervals: Mapping[str, Any],
        candidate_indices: Mapping[str, Sequence[int]],
    ) -> None:
        admitted_set = frozenset(batch_refs)
        baseline_heads = (
            {row["batch_ref"]: row for row in facts.baseline_archive.batches.values()} if official_available else {}
        )
        self._batch_refs = admitted_set
        self._official_available = official_available
        self._baseline_batch_refs = frozenset(baseline_heads)
        extra_baseline_refs = [ref for ref in sorted(baseline_heads) if ref not in admitted_set]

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
        live_batch_ids = facts.batch_ids_by_ref
        for ref in extra_baseline_refs:
            head = baseline_heads[ref]
            live_batch_id = live_batch_ids.get(ref)
            is_pinned = bool(facts.related("Batches", live_batch_id)["pinned"]) if live_batch_id is not None else False
            headers[ref] = BatchImpactHeader(
                batch_id=head["batch_id"],
                plan_code=head["plan_code"],
                part_no=head["part_no"],
                part_name=head["part_name"],
                is_pinned=is_pinned,
                due_date_changed=False,
            )
        self._headers = headers

        self._extra_bounds: Dict[str, Optional[List[int]]] = {}
        self._extra_rows: Dict[str, int] = {}
        if extra_baseline_refs:
            extra_tasks_by_batch: Dict[str, List[Mapping[str, Any]]] = {ref: [] for ref in extra_baseline_refs}
            for task in official_tasks:
                if task["batch_ref"] in extra_tasks_by_batch:
                    extra_tasks_by_batch[task["batch_ref"]].append(task)
            for ref, batch_tasks in extra_tasks_by_batch.items():
                if batch_tasks:
                    low, high = task_bounds(batch_tasks, official_intervals)
                    self._extra_bounds[ref] = [datetime_to_us(low), datetime_to_us(high)]
                else:
                    self._extra_bounds[ref] = None
            self._extra_rows = dict(
                zip(
                    extra_baseline_refs,
                    admit_official_delivery(
                        request,
                        facts,
                        [task for batch_tasks in extra_tasks_by_batch.values() for task in batch_tasks],
                        extra_baseline_refs,
                        admitted_batch_refs=frozenset(),
                        intervals=official_intervals,
                    ),
                )
            )
        # 没有正式参照时目标只跟自己的候选参照配对，正式侧不进对比。配对只按目标的受理批次查参照侧，只在基线版本里的
        # 批次不进配对，只随 ``context`` 进正式侧交付。
        official = {row["batch_ref"]: request.saved(row) for row in official_rows} if official_available else {}
        sides = {
            "official": official,
            **{ref: dict(zip(batch_refs, indices)) for ref, indices in candidate_indices.items()},
        }
        self._pairs = {
            target: {
                reference: {
                    ref: (after, request.pair(before[ref], after) if ref in before else None)
                    for ref, after in sides[target].items()
                }
                for reference, before in sides.items()
            }
            for target in candidate_indices
        }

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
        for ref, index in self._extra_rows.items():
            deliveries_by_side["official"][ref] = projection.row(index)
        bounds_by_side["official"].update(self._extra_bounds)
        return RunImpactContext(
            admitted_batch_refs=self._batch_refs,
            baseline_batch_refs=self._baseline_batch_refs,
            official_available=self._official_available,
            official_plan_ref=official_plan_ref,
            headers=self._headers,
            deliveries_by_side=dict(deliveries_by_side),
            bounds_by_side=dict(bounds_by_side),
            delivery_impacts={
                target: {
                    reference: {ref: projection.impact(after, pair) for ref, (after, pair) in by_ref.items()}
                    for reference, by_ref in references.items()
                }
                for target, references in self._pairs.items()
            },
            candidates=candidates,
            original_infeasible_batch_refs=original_infeasible_batch_refs,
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
    itself included."""
    admitted_refs = context.admitted_batch_refs
    deliveries_by_side = context.deliveries_by_side
    bounds_by_side = context.bounds_by_side
    candidates = context.candidates

    all_rows: List[Dict[str, Any]] = []
    official_deliveries = deliveries_by_side["official"]
    official_bounds = bounds_by_side["official"]

    for target in candidates:
        target_ref = target["candidate_ref"]
        strategy_role = target["strategy_role"]
        target_deliveries = deliveries_by_side[target_ref]
        target_bounds = bounds_by_side[target_ref]
        target_impacts = context.delivery_impacts[target_ref]

        pairs: List[Tuple[str, str, Any, Any, Mapping[str, BatchOperationChangeSummary], AbstractSet[str], Any]]
        if context.official_available:
            assert context.official_plan_ref is not None
            pairs = [
                (
                    PlanImpactReferenceKind.OFFICIAL_PLAN.value,
                    context.official_plan_ref,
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
                    official_deliveries,
                    target_impacts["official"],
                    changes.batch_summaries(target_ref, target_ref),
                    frozenset(),
                    official_bounds,
                )
            ]
        for reference in candidates:
            other_ref = reference["candidate_ref"]
            pairs.append(
                (
                    PlanImpactReferenceKind.RUN_CANDIDATE.value,
                    other_ref,
                    deliveries_by_side[other_ref],
                    target_impacts[other_ref],
                    changes.batch_summaries(other_ref, target_ref),
                    admitted_refs,
                    bounds_by_side[other_ref],
                )
            )
        for ref_kind, ref_ref, before_by_ref, impacts_by_ref, op_summaries, ref_members, ref_bounds in pairs:
            all_rows.extend(
                bind_plan_impact_rows(
                    classify_plan_impacts(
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
                        attribution_kind=impact_attribution(
                            strategy_role=strategy_role,
                            target_ref=target_ref,
                            reference_kind=ref_kind,
                            reference_ref=ref_ref,
                        ),
                        original_infeasible_batch_refs=context.original_infeasible_batch_refs,
                    ),
                    target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
                    target_ref=target_ref,
                    reference_kind=ref_kind,
                    reference_ref=ref_ref,
                )
            )
    return all_rows
