"""Planned batch delivery of one published version, admitted from the version's own archive in the caller's read.

A version's delivery reads only its own ``Schedule`` rows, batch heads (``ScheduleVersionBatches``) and deferred
operations (``ScheduleDeferredOperations``): each batch's denominator is the operations the version arranged or
deferred, so deleting, changing or recreating a batch afterwards never changes a published version's delivery.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Collection, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from core.infrastructure.wire_codec import (
    DELAY_MISSING_CALENDAR,
    DELAY_MISSING_CAPACITY,
    DELAY_MISSING_DOWNTIME,
    DELAY_MISSING_RELEASE,
)
from core.models.batch import parse_stored_due_date
from core.models.enums import DueState
from core.models.workbench_plan_scope import PlanReadScope
from core.models.workbench_preflight import admit_run_window
from core.services.workbench.facts.delay_diagnosis_sources import build_official_plan_diagnosis_frame
from core.services.workbench.facts.delivery_projection import (
    DeliveryBatch,
    DeliveryProjection,
    DeliveryRequest,
    DeliveryTask,
)
from core.services.workbench.facts.history_documents import FrozenSegment
from core.shared.local_datetime import datetime_to_us
from data.repositories.workbench_plan_delivery_repo import WorkbenchPlanDeliveryRepository

from .read_context import PlanReadContext


@dataclass(frozen=True)
class OfficialPlanDelayEvidence:
    """Version-owned archive evidence materialized inside the read snapshot for official-plan delay diagnosis."""

    plan_ref: str
    anchor_us: int
    batch_heads_by_ref: Mapping[str, Mapping[str, Any]]
    version_rows: Tuple[Mapping[str, Any], ...]
    deferred_rows: Tuple[Mapping[str, Any], ...]
    gantt_graph: Mapping[str, Any]
    parsed_frozen_segments: Mapping[str, Tuple[FrozenSegment, ...]]
    operation_effort: Optional[Mapping[str, Mapping[str, Any]]]
    base_missing: int


@dataclass(frozen=True)
class PlanDelivery:
    """One version's projected delivery: each selected batch's row in batch order and their summary."""

    items: List[Dict[str, Any]]
    summary: Dict[str, Any]


@dataclass(frozen=True)
class PlanDeliveryRequest:
    """An admission's selected batches in one delivery request (``request``), at ``indices`` in batch order, and their
    summary ``group``; its frame owner contributes the request and turns the frame's projection into the delivery."""

    request: DeliveryRequest
    indices: List[int]
    group: int

    def delivery(self, projection: DeliveryProjection) -> PlanDelivery:
        return PlanDelivery(projection.rows(self.indices), projection.summary(self.group))


@dataclass(frozen=True)
class PlanDeliveryAdmission:
    """The selected batches of one published version, in batch order, and their deferred operations.

    ``rows`` are the version's full plan rows of these batches (completion always counts the full plan, not the
    selected range), ordered by ``(start_us, id)``.
    """

    batches: Tuple[DeliveryBatch, ...]
    deferred_operation_refs: FrozenSet[str]
    rows: Sequence[Mapping[str, Any]]
    diagnosis_evidence: Optional[OfficialPlanDelayEvidence] = None

    def request(self) -> PlanDeliveryRequest:
        """Every selected batch admitted into one delivery request, with their summary."""
        request = DeliveryRequest()
        indices = [request.batch(item, deferred_operation_refs=self.deferred_operation_refs) for item in self.batches]
        return PlanDeliveryRequest(request, indices, request.summary(indices))

    def project(self, *, carrier: str = "official_plan") -> PlanDelivery:
        """Every selected batch's delivery, diagnosis and summary in a historical frame of its own outside SQLite."""
        planned = self.request()
        evidence = self.diagnosis_evidence
        if evidence is None:
            delivery = planned.delivery(planned.request.project())
            for item in delivery.items:
                item["delay_diagnosis"] = None
            return delivery
        batch_indices = {batch.batch_ref: idx for batch, idx in zip(self.batches, planned.indices)}
        dlv_proj, diag_proj = build_official_plan_diagnosis_frame(
            planned.request,
            anchor_us=evidence.anchor_us,
            batch_indices=batch_indices,
            batch_heads_by_ref=evidence.batch_heads_by_ref,
            version_rows=evidence.version_rows,
            deferred_rows=evidence.deferred_rows,
            gantt_graph=evidence.gantt_graph,
            parsed_frozen_segments=evidence.parsed_frozen_segments,
            operation_effort=evidence.operation_effort,
            base_missing=evidence.base_missing,
        )
        items: List[Dict[str, Any]] = []
        for idx in planned.indices:
            item = dlv_proj.row(idx)
            item["delay_diagnosis"] = diag_proj.public(
                idx,
                carrier=carrier,
                nav_context={"plan_ref": evidence.plan_ref, "batch_ref": item["batch_ref"]},
            )
            items.append(item)
        return PlanDelivery(items, dlv_proj.summary(planned.group))


def _needs_diagnosis_evidence(batches: Sequence[DeliveryBatch]) -> bool:
    """Fast superset check inside the read snapshot so all-on-time versions skip historical archive reads."""
    for item in batches:
        _raw_due, deadline, due_state, _issue = item.due
        if due_state == DueState.INVALID.value or item.incomplete or item.batch_issues:
            return True
        if len(item.tasks) < len(item.operation_refs) or not item.tasks:
            return True
        if deadline is not None and max(task.finish_us for task in item.tasks) >= datetime_to_us(deadline):
            return True
    return False


def _load_official_delay_evidence(
    context: PlanReadContext,
    version: int,
    batches: Sequence[DeliveryBatch],
) -> Optional[OfficialPlanDelayEvidence]:
    if not _needs_diagnosis_evidence(batches):
        return None
    history = context.history(version)
    if history is None:
        return None
    docs = context.materialize_history_documents(
        version, ("material_policy_json", "gantt_graph_json", "operation_effort_json")
    )
    dates, _hold = admit_run_window(docs.material_policy)
    anchor_us = datetime_to_us(dates.start)

    delivery_repo = WorkbenchPlanDeliveryRepository(context.conn, logger=context.logger)
    if context.has_cached_schedule_rows(version):
        version_rows = tuple(context.schedule_rows(version))
    else:
        version_rows = tuple(delivery_repo.list_version_diagnosis_rows(version))
    deferred_rows = tuple(delivery_repo.list_version_deferred_rows(version))
    base_missing = DELAY_MISSING_CALENDAR | DELAY_MISSING_DOWNTIME | DELAY_MISSING_CAPACITY | DELAY_MISSING_RELEASE

    return OfficialPlanDelayEvidence(
        plan_ref=history["plan_ref"],
        anchor_us=anchor_us,
        batch_heads_by_ref={item.batch_ref: item.batch for item in batches},
        version_rows=version_rows,
        deferred_rows=deferred_rows,
        gantt_graph=docs.gantt_graph,
        parsed_frozen_segments=docs.parsed_frozen_segments,
        operation_effort=docs.operation_effort,
        base_missing=base_missing,
    )


def _admit(
    context: PlanReadContext,
    version: int,
    heads: Collection[Mapping[str, Any]],
    rows: Sequence[Mapping[str, Any]],
    *,
    include_diagnosis: bool = True,
) -> PlanDeliveryAdmission:
    """``heads`` are batch heads of ``version`` in batch order, ``rows`` the version's full plan rows of these batches
    in ``(start_us, id)`` order; their deferred operation refs are read by the version's ``(version, batch_ref)``
    index. Each batch's operations are the ones the version arranged or deferred, its tasks the version's rows of it,
    its actual operations its execution-seed rows."""
    deferred = context.archive.batch_deferred_refs(version, [head["batch_ref"] for head in heads])
    rows_by_batch: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        rows_by_batch[row["batch_id"]].append(row)
    batches = []
    for head in heads:
        batch_rows = rows_by_batch[head["batch_id"]]
        batches.append(DeliveryBatch(
            head,
            parse_stored_due_date(head["due_date"]),
            head["batch_ref"],
            frozenset(row["operation_ref"] for row in batch_rows) | deferred[head["batch_ref"]],
            tuple(DeliveryTask(row["operation_ref"], row["end_us"]) for row in batch_rows),
            False,
            (),
            actual_operation_refs=frozenset(
                row["operation_ref"] for row in batch_rows if row["basis_kind"] == "execution_seed"
            ),
        ))
    batch_tuple = tuple(batches)
    evidence = _load_official_delay_evidence(context, version, batch_tuple) if include_diagnosis else None
    return PlanDeliveryAdmission(batch_tuple, frozenset().union(*deferred.values()), rows, evidence)


def _admit_batches(
    context: PlanReadContext,
    version: int,
    heads: Sequence[Mapping[str, Any]],
    *,
    include_diagnosis: bool = True,
) -> PlanDeliveryAdmission:
    """``heads`` are some batch heads of ``version`` in batch order, admitted over the version's full plan rows of them
    by its ``(version, batch_id)`` index, nothing else of the version."""
    rows = WorkbenchPlanDeliveryRepository(context.conn, logger=context.logger).list_batch_rows(
        version, [head["batch_id"] for head in heads]
    )
    return _admit(context, version, heads, rows, include_diagnosis=include_diagnosis)


def admit_plan_delivery(
    context: PlanReadContext,
    entry,
    scope: PlanReadScope,
    *,
    scoped_rows: Sequence[Mapping[str, Any]],
) -> PlanDeliveryAdmission:
    """The batches ``scope`` selects in ``entry``'s version. A whole-plan scope takes every batch of the version, its
    ``scoped_rows`` already being the version's whole plan; a time range takes the batches with a task in
    ``scoped_rows`` (the range's rows), each counted over the version's full plan of it; a range without a task takes
    no batch and reads nothing more."""
    version = entry.version
    if scope.window is not None:
        if not scoped_rows:
            return PlanDeliveryAdmission((), frozenset(), ())
        batch_ids = {row["batch_id"] for row in scoped_rows}
        return _admit_batches(context, version, context.archive.list_batches_by_id(version, batch_ids))
    return _admit(context, version, context.version_batches(version).values(), scoped_rows)


def admit_plan_delivery_batch(
    context: PlanReadContext,
    version: int,
    batch_ref: str,
    *,
    include_diagnosis: bool = True,
) -> Optional[PlanDeliveryAdmission]:
    """One batch of ``version`` by its permanent ref, or None when the version neither arranges nor defers it: its head
    by primary key, then the same per-batch reads as a time range."""
    head = context.archive.get_batch(version, batch_ref)
    if head is None:
        return None
    return _admit_batches(context, version, [head], include_diagnosis=include_diagnosis)


def plan_delivery_view(scope: PlanReadScope, delivery: PlanDelivery) -> Dict[str, Any]:
    items, summary = delivery.items, delivery.summary
    actual_basis = (
        "completed_actual_batches"
        if summary["completed_actual_batch_count"] > 0
        else "not_evaluated"
    )
    return {
        "state": "loaded",
        "plan_ref": scope.plan_ref,
        "scope": scope.scope(),
        "items": items,
        "batch_count": len(items),
        "items_complete": True,
        "completeness": _completeness(items),
        "summary": summary,
        "basis": {
            "kind": "planned_delivery",
            "time_basis": "factory_local",
            "completion_scope": "full_selected_plan",
            "operation_scope": "published_version_operations",
            "due_boundary": "next_day_exclusive",
            "actual_completion": actual_basis,
            "actual_delivery": actual_basis,
        },
    }


def _completeness(items):
    states = {row["completeness"] for row in items}
    if "incomplete" in states:
        return "incomplete"
    return "unknown" if not items or "unknown" in states else "complete"
