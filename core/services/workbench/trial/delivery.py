"""Each side's delivery of a trial's source batches over all their source members, from the rows' settled facts
(``build_trial_intervals``), both sides in one delivery request (``delivery_sides``)."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import AbstractSet, Any, Dict, FrozenSet, Mapping, Optional, Set, Tuple

from core.services.workbench.facts.delay_diagnosis_sources import attach_trial_delay_diagnosis
from core.services.workbench.facts.delivery_projection import DeliveryBatch, DeliveryRequest, DeliveryTask
from core.services.workbench.facts.plan_closeout import is_valid_completed_execution
from core.services.workbench.facts.trial_source_candidate import CandidateTrialSource
from core.services.workbench.run.schedule_row_constraints import COMPLETED_ACTUAL
from core.shared.local_datetime import datetime_to_us

from .arrangements import TrialLabels
from .occupancy import admission_actuals, closed_out_actuals


@dataclass(frozen=True)
class TrialDelivery:
    """Both sides' delivery rows by batch ref, each current batch's delivery impact against its source side
    (``DeliveryProjection.impact``) and each side's summary."""

    before: Dict[str, Dict[str, Any]]
    after: Dict[str, Dict[str, Any]]
    impacts: Dict[str, Dict[str, Any]]
    before_summary: Dict[str, Any]
    after_summary: Dict[str, Any]


def _candidate_before_tasks(rows, origin, trial_rows):
    """Candidate-source ``before`` side: source-time execution (a row the run closed out is a valid completion there,
    finishing at its confirmed finish) and the closed-out members without a trial row."""
    execution = origin.source_execution
    tasks, actual_refs = defaultdict(list), set()
    for row in rows:
        op_ref = row["operation_ref"]
        snap = execution[op_ref]
        if is_valid_completed_execution(snap):
            actual_refs.add(op_ref)
            finish = datetime.fromisoformat(snap["confirmed_finish"])
        else:
            finish = trial_rows[op_ref].original.span[1]
        tasks[row["original"]["batch"]["batch_id"]].append(DeliveryTask(op_ref, datetime_to_us(finish)))
    for op_ref, member in origin.unarranged.items():
        if op_ref in origin.source_closed_out_refs:
            finish = datetime.fromisoformat(execution[op_ref]["confirmed_finish"])
            tasks[member["batch"]["batch_id"]].append(DeliveryTask(op_ref, datetime_to_us(finish)))
    return tasks, actual_refs


def _official_before_tasks(rows, trial_rows):
    """Official-plan ``before`` side: keep the source version's T0 schedule and the seeds it already froze (an
    original side the version arranged as completed actuals, ``COMPLETED_ACTUAL``, finishes at the end it froze)."""
    tasks, actual_refs = defaultdict(list), set()
    for row in rows:
        original = trial_rows[row["operation_ref"]].original
        if original.role == COMPLETED_ACTUAL:
            actual_refs.add(row["operation_ref"])
        tasks[row["original"]["batch"]["batch_id"]].append(
            DeliveryTask(row["operation_ref"], datetime_to_us(original.span[1]))
        )
    return tasks, actual_refs


def _current_tasks(
    active_rows,
    origin,
    live_execution: Mapping[str, Mapping[str, Any]],
    *,
    trial_rows,
    closed_out_unarranged_refs: AbstractSet[str],
):
    """The current side's (``after``) arranged work at this timepoint: only the rows this check left live
    (``TrialEvaluation.active_rows``; a frozen row that left is a missing member of its batch), each finishing at
    its settled actual finish (``TrialRowFacts.confirmed_finish``) while it stands on a completed anchor or its
    admitted closeout, else at the end of its current arrangement; and the effective closed-out members without a
    trial row (``closed_out_unarranged_refs``) at this timepoint's ``live_execution``."""
    tasks, actual_refs = defaultdict(list), set()
    closed_out_refs = set(closed_out_unarranged_refs)
    for row in active_rows:
        op_ref = row["operation_ref"]
        settled = trial_rows[op_ref]
        is_closed = op_ref in origin.closed_out_refs
        if (is_closed or settled.current.role == COMPLETED_ACTUAL) and settled.confirmed_finish is not None:
            if is_closed:
                closed_out_refs.add(op_ref)
            actual_refs.add(op_ref)
            finish = settled.confirmed_finish
        else:
            finish = settled.current.span[1]
        tasks[row["original"]["batch"]["batch_id"]].append(DeliveryTask(op_ref, datetime_to_us(finish)))
    for op_ref in closed_out_unarranged_refs:
        finish = datetime.fromisoformat(live_execution[op_ref]["confirmed_finish"])
        tasks[origin.unarranged[op_ref]["batch"]["batch_id"]].append(DeliveryTask(op_ref, datetime_to_us(finish)))
    return tasks, actual_refs, closed_out_refs


def _delivery_side(
    request: DeliveryRequest,
    origin,
    tasks,
    actual_refs: AbstractSet[str],
    deferred_refs: AbstractSet[str],
    blocked_batches=(),
    *,
    batch_refs: AbstractSet[str],
    members: Mapping[str, FrozenSet[str]],
    closed_out_refs: AbstractSet[str],
):
    """One side's selected source batches (``batch_refs``) admitted into ``request``, their row indices by batch ref,
    each counted over its source members by permanent ref (``members``, by batch ref: the whole batch is the
    denominator) against the head the batch shows (``TrialOrigin.delivery_batches``) and its due parsed once
    (``TrialOrigin.delivery_dues``), the same head on both sides; ``tasks`` are that side's arranged work by batch id and
    ``actual_refs`` the ones finishing at actuals."""
    result = {}
    for ref, batch in origin.batches.items():
        if ref not in batch_refs:
            continue
        key = batch["batch_id"]
        op_refs = members[ref]
        side_closed = op_refs & closed_out_refs
        blocked = ("trial_constraints_blocked",) if None in blocked_batches or key in blocked_batches else ()
        item = DeliveryBatch(
            origin.delivery_batches[ref],
            origin.delivery_dues[ref],
            ref,
            op_refs,
            tuple(tasks[key]),
            False,
            blocked,
            closed_out_operation_refs=side_closed,
            actual_operation_refs=side_closed | (op_refs & actual_refs),
        )
        result[ref] = request.batch(item, deferred_operation_refs=deferred_refs)
    return result


def _stops_delivery(item) -> bool:
    """Whether a validation issue stops its batches' delivery."""
    # 原批次交期无效不算阻断交付的约束问题；可开工日期无效照常阻断所在批次（问题恒带 field）。
    return item["severity"] == "blocker" and not (
        item["code"] == "trial_base_date_invalid" and item["field"] == "due_date"
    )


def _blocked_delivery_batches(checked, rows, whole_actual) -> Tuple[Set[Optional[str]], Set[Optional[str]]]:
    """The batches the blockers stop delivering (``None`` for every batch) and the subset stopped by
    ``precedence_violation``; rows are indexed only when one names a task.

    A batch the current side delivers wholly by completed actuals that still stand at their admitted finish
    (``whole_actual``, ``CurrentDelivery.whole_actual_batch_ids``) keeps that finish when a row's completed anchor no
    longer matches its reports (``scenario_execution_anchor_outdated``: the same finish on other resources or split
    otherwise): its delivery is history, not the anchored arrangement. Every other blocker still stops it."""
    if checked["constraints_status"] != "blocked":
        return set(), set()
    blockers = [item for item in checked["issues"] if _stops_delivery(item)]
    keys = ("task_ref", "related_task_ref")
    batch_of = (
        {row["task_ref"]: row["original"]["batch"]["batch_id"] for row in rows}
        if any(key in item for item in blockers for key in keys)
        else {}
    )
    blocked: Set[Optional[str]] = set()
    precedence_blocked: Set[Optional[str]] = set()
    for item in blockers:
        named = [batch_of[item[key]] for key in keys if item.get(key) in batch_of] or [item.get("batch_id")]
        if item["code"] == "scenario_execution_anchor_outdated":
            named = [batch_id for batch_id in named if batch_id not in whole_actual]
        blocked.update(named)
        if item["code"] == "precedence_violation":
            precedence_blocked.update(named)
    return blocked, precedence_blocked


def delivery_sides(
    rows,
    origin,
    *,
    evaluation,
    live: Mapping[str, Any],
    labels: TrialLabels,
    closed_out_unarranged_refs: AbstractSet[str],
    basis: str = "trial_live",
) -> TrialDelivery:
    """Both sides' delivery by batch ref (``_delivery_side``) in one delivery request, each batch over all its source
    members, every current batch paired with its source side and each side summarized:
    ``before`` covers every source batch as the source delivers ``rows``; ``after`` only the batches with a member
    still effective at this check (``TrialEvaluation.effective_refs``; a batch that left whole has no current
    delivery), arranging only the rows that check left live (``_current_tasks``), so a frozen row that left counts as
    an ordinary unscheduled member, and waiting for material only on an effective source-deferred member not closed
    out since; unknown for every batch blockers stop or whose delivery live work no longer vouches for
    (``TrialLiveWork.current_delivery``). ``rows`` locate the tasks blockers name."""
    live_execution = live["execution"]
    trial_rows = evaluation.trial_intervals.rows
    if isinstance(origin.source, CandidateTrialSource):
        before_tasks, before_actual = _candidate_before_tasks(rows, origin, trial_rows)
    else:
        before_tasks, before_actual = _official_before_tasks(rows, trial_rows)
    # 每批的来源成员两侧共用：按永久编号建一次，整批为分母。
    members = {
        ref: frozenset(origin.refs_by_op_id[op["id"]] for op in origin.operations[batch["batch_id"]])
        for ref, batch in origin.batches.items()
    }
    request = DeliveryRequest()
    before = _delivery_side(
        request,
        origin,
        before_tasks,
        before_actual,
        origin.source_deferred,
        batch_refs=origin.batches.keys(),
        members=members,
        closed_out_refs=origin.source_closed_out_refs,
    )
    after_tasks, after_actual, after_closed_out_refs = _current_tasks(
        evaluation.active_rows,
        origin,
        live_execution,
        trial_rows=trial_rows,
        closed_out_unarranged_refs=closed_out_unarranged_refs,
    )
    effective = evaluation.effective_refs
    verdict = evaluation.live_work.current_delivery
    constraint_blocked, precedence_blocked = _blocked_delivery_batches(
        evaluation.validation, rows, verdict.whole_actual_batch_ids
    )
    blocked = constraint_blocked | verdict.stale_batch_ids
    after_batch_refs = {ref for ref, refs in members.items() if refs & effective}
    after = _delivery_side(
        request,
        origin,
        after_tasks,
        after_actual,
        (origin.source_deferred & effective) - closed_out_unarranged_refs,
        blocked,
        batch_refs=after_batch_refs,
        members=members,
        closed_out_refs=after_closed_out_refs,
    )
    unresolved_reasons_by_batch: Dict[str, str] = {}
    for ref in after_batch_refs:
        batch_id = origin.batches[ref]["batch_id"]
        if None in precedence_blocked or batch_id in precedence_blocked:
            unresolved_reasons_by_batch[ref] = "precedence_violation"
        elif batch_id in verdict.stale_batch_ids:
            unresolved_reasons_by_batch[ref] = "stale_batch"
        elif None in constraint_blocked or batch_id in constraint_blocked:
            unresolved_reasons_by_batch[ref] = "constraints_blocked"
    pairs = {ref: request.pair(before[ref], index) for ref, index in after.items()}
    before_group, after_group = request.summary(before.values()), request.summary(after.values())
    before_extra_actuals = (
        *closed_out_actuals(origin),
        *admission_actuals(origin, {row["operation_ref"] for row in rows}),
    )
    projected, diagnosis = attach_trial_delay_diagnosis(
        delivery_request=request,
        before_indices=before,
        after_indices=after,
        before_tasks=before_tasks,
        after_tasks=after_tasks,
        members=members,
        rows=rows,
        evaluation=evaluation,
        origin=origin,
        live=live,
        labels=labels,
        before_extra_actuals=before_extra_actuals,
        closed_out_unarranged_refs=set(closed_out_unarranged_refs),
        unresolved_reasons_by_batch=unresolved_reasons_by_batch,
        basis=basis,
    )
    before_rows = {}
    for ref, index in before.items():
        row = projected.row(index)
        row["delay_diagnosis"] = diagnosis.stored(index)
        before_rows[ref] = row
    after_rows = {}
    for ref, index in after.items():
        row = projected.row(index)
        row["delay_diagnosis"] = diagnosis.stored(index)
        after_rows[ref] = row
    return TrialDelivery(
        before=before_rows,
        after=after_rows,
        impacts={ref: projected.impact(index, pairs[ref]) for ref, index in after.items()},
        before_summary=projected.summary(before_group),
        after_summary=projected.summary(after_group),
    )


def current_delivery(summary: Mapping[str, Any]) -> Dict[str, Any]:
    """The comparison's current delivery totals from the current side's summary over its effective batches."""
    return {
        "late_count": summary["overdue_count"],
        "total_delay_hours": summary["total_tardiness_hours"],
        "delivery_summary": summary,
    }
