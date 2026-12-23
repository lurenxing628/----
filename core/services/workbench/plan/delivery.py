"""Planned batch delivery of one published version, admitted from the version's own archive in the caller's read.

A version's delivery reads only its own ``Schedule`` rows, batch heads (``ScheduleVersionBatches``) and deferred
operations (``ScheduleDeferredOperations``): each batch's denominator is the operations the version arranged or
deferred, so deleting, changing or recreating a batch afterwards never changes a published version's delivery.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from typing import (
    AbstractSet,
    Any,
    Callable,
    Collection,
    Dict,
    FrozenSet,
    List,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
)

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
from core.services.workbench.facts.delay_diagnosis_copy import attach_check_targets
from core.services.workbench.facts.delay_diagnosis_sources import build_official_plan_diagnosis_frame
from core.services.workbench.facts.delivery_projection import (
    DeliveryBatch,
    DeliveryProjection,
    DeliveryRequest,
    DeliveryTask,
    delivery_summary,
)
from core.services.workbench.facts.history_documents import FrozenSegment
from core.shared.local_datetime import datetime_to_us
from core.shared.strict_json import canonical_json
from data.repositories.workbench_plan_delivery_repo import WorkbenchPlanDeliveryRepository

from .read_context import PlanReadContext


class OfficialDeliveryCache(Protocol):
    """Version-scoped byte cache hook for ``("official_version_delivery", version)`` without nested read slots."""

    def get_official_delivery(self, version: int) -> Optional[bytes]: ...

    def put_official_delivery(self, version: int, data: bytes) -> None: ...


@dataclass(frozen=True)
class OfficialVersionDelivery:
    """One published version's full-plan delivery rows (with stored ``delay_diagnosis``, no ``check_targets``) and summary."""

    version: int
    plan_ref: str
    items: Tuple[Dict[str, Any], ...]
    summary: Dict[str, Any]


def encode_official_version_delivery(delivery: OfficialVersionDelivery) -> bytes:
    """Encode an immutable published version's delivery rows (stored diagnosis) and summary into canonical UTF-8 JSON bytes."""
    return canonical_json(
        {
            "version": delivery.version,
            "plan_ref": delivery.plan_ref,
            "items": list(delivery.items),
            "summary": delivery.summary,
        }
    ).encode("utf-8")


def decode_official_version_delivery(data: bytes) -> OfficialVersionDelivery:
    """Decode cached canonical UTF-8 JSON bytes into a fresh ``OfficialVersionDelivery``."""
    raw = json.loads(data.decode("utf-8"))
    return OfficialVersionDelivery(
        version=raw["version"],
        plan_ref=raw["plan_ref"],
        items=tuple(raw["items"]),
        summary=raw["summary"],
    )


def materialize_public_delivery(
    stored_delivery: OfficialVersionDelivery,
    *,
    carrier: str = "official_plan",
    batch_ids: Optional[AbstractSet[str]] = None,
) -> PlanDelivery:
    """Project a fresh public ``PlanDelivery`` with dynamic ``check_targets`` for ``carrier`` (and window summary if sliced)."""
    if batch_ids is None:
        selected = stored_delivery.items
        summary = dict(stored_delivery.summary)
    else:
        selected = tuple(item for item in stored_delivery.items if item["batch_id"] in batch_ids)
        summary = delivery_summary(selected)
    plan_ref = stored_delivery.plan_ref
    items: List[Dict[str, Any]] = []
    for raw_item in selected:
        item = dict(raw_item)
        item["delay_diagnosis"] = attach_check_targets(
            raw_item["delay_diagnosis"],
            carrier=carrier,
            nav_context={"plan_ref": plan_ref, "batch_ref": item["batch_ref"]},
        )
        items.append(item)
    return PlanDelivery(items, summary)


@dataclass(frozen=True)
class OfficialPlanDelayEvidence:
    """Version-owned archive evidence materialized inside the read snapshot for official-plan delay diagnosis."""

    plan_ref: str
    anchor_us: int
    batch_heads_by_ref: Mapping[str, Mapping[str, Any]]
    version_rows: Tuple[Mapping[str, Any], ...]
    deferred_rows: Tuple[Mapping[str, Any], ...]
    relations: Mapping[str, Sequence[str]]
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
    cached_version_bytes: Optional[bytes] = None
    cached_batch_ids: Optional[FrozenSet[str]] = None
    store_version: Optional[Tuple[int, str, Callable[[int, bytes], None]]] = None

    def request(self) -> PlanDeliveryRequest:
        """Every selected batch admitted into one delivery request, with their summary."""
        request = DeliveryRequest()
        indices = [request.batch(item, deferred_operation_refs=self.deferred_operation_refs) for item in self.batches]
        return PlanDeliveryRequest(request, indices, request.summary(indices))

    def store_projected_no_diagnosis(self, delivery: PlanDelivery) -> None:
        """Backfill the version-level byte cache after an all-on-time full-version projection completes outside SQLite."""
        if self.store_version is None:
            return
        version, plan_ref, put_fn = self.store_version
        put_fn(
            version,
            encode_official_version_delivery(
                OfficialVersionDelivery(
                    version=version,
                    plan_ref=plan_ref,
                    items=tuple(delivery.items),
                    summary=delivery.summary,
                )
            ),
        )

    def project(self, *, carrier: str = "official_plan") -> PlanDelivery:
        """Every selected batch's delivery, diagnosis and summary in a historical frame of its own outside SQLite."""
        if self.cached_version_bytes is not None:
            return materialize_public_delivery(
                decode_official_version_delivery(self.cached_version_bytes),
                carrier=carrier,
                batch_ids=self.cached_batch_ids,
            )
        planned = self.request()
        evidence = self.diagnosis_evidence
        if evidence is None:
            delivery = planned.delivery(planned.request.project())
            for item in delivery.items:
                item["delay_diagnosis"] = None
            self.store_projected_no_diagnosis(delivery)
            return delivery
        batch_indices = {batch.batch_ref: idx for batch, idx in zip(self.batches, planned.indices)}
        dlv_proj, diag_proj = build_official_plan_diagnosis_frame(
            planned.request,
            anchor_us=evidence.anchor_us,
            batch_indices=batch_indices,
            batch_heads_by_ref=evidence.batch_heads_by_ref,
            version_rows=evidence.version_rows,
            deferred_rows=evidence.deferred_rows,
            relations=evidence.relations,
            parsed_frozen_segments=evidence.parsed_frozen_segments,
            operation_effort=evidence.operation_effort,
            base_missing=evidence.base_missing,
        )
        summary = dlv_proj.summary(planned.group)
        if self.store_version is not None:
            version, plan_ref, put_fn = self.store_version
            stored_items: List[Dict[str, Any]] = []
            public_items: List[Dict[str, Any]] = []
            for idx in planned.indices:
                row = dlv_proj.row(idx)
                stored_diag = diag_proj.stored(idx)
                stored_items.append({**row, "delay_diagnosis": stored_diag})
                row["delay_diagnosis"] = attach_check_targets(
                    stored_diag,
                    carrier=carrier,
                    nav_context={"plan_ref": evidence.plan_ref, "batch_ref": row["batch_ref"]},
                )
                public_items.append(row)
            put_fn(
                version,
                encode_official_version_delivery(
                    OfficialVersionDelivery(
                        version=version,
                        plan_ref=plan_ref,
                        items=tuple(stored_items),
                        summary=summary,
                    )
                ),
            )
            return PlanDelivery(public_items, summary)
        items: List[Dict[str, Any]] = []
        for idx in planned.indices:
            item = dlv_proj.row(idx)
            item["delay_diagnosis"] = diag_proj.public(
                idx,
                carrier=carrier,
                nav_context={"plan_ref": evidence.plan_ref, "batch_ref": item["batch_ref"]},
            )
            items.append(item)
        return PlanDelivery(items, summary)


def _needs_diagnosis_evidence(batches: Sequence[DeliveryBatch]) -> bool:
    """Fast superset check inside the read snapshot so all-on-time versions skip historical archive reads."""
    for item in batches:
        _raw_due, deadline, due_state, _issue = item.due
        if due_state == DueState.INVALID.value:
            return True
        if len(item.tasks) < len(item.operation_refs):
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
    assert history is not None
    docs = context.materialize_history_documents(version, ("material_policy_json", "operation_effort_json"))
    dates, _hold = admit_run_window(docs.material_policy)
    anchor_us = datetime_to_us(dates.start)

    delivery_repo = WorkbenchPlanDeliveryRepository(context.conn, logger=context.logger)
    cached_rows = context.cached_schedule_rows(version)
    if cached_rows is not None:
        version_rows = tuple(cached_rows)
    else:
        version_rows = tuple(delivery_repo.list_version_diagnosis_rows(version))
    deferred_rows = tuple(delivery_repo.list_version_deferred_rows(version))
    relations = context.version_relations(version)
    parsed_frozen_segments = context.version_frozen_segments(version)
    base_missing = DELAY_MISSING_CALENDAR | DELAY_MISSING_DOWNTIME | DELAY_MISSING_CAPACITY | DELAY_MISSING_RELEASE

    return OfficialPlanDelayEvidence(
        plan_ref=history["plan_ref"],
        anchor_us=anchor_us,
        batch_heads_by_ref={item.batch_ref: item.batch for item in batches},
        version_rows=version_rows,
        deferred_rows=deferred_rows,
        relations=relations,
        parsed_frozen_segments=parsed_frozen_segments,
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
    store_version: Optional[Tuple[int, str, Callable[[int, bytes], None]]] = None,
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
        batches.append(
            DeliveryBatch(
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
            )
        )
    batch_tuple = tuple(batches)
    evidence = _load_official_delay_evidence(context, version, batch_tuple) if include_diagnosis else None
    return PlanDeliveryAdmission(
        batch_tuple,
        frozenset().union(*deferred.values()),
        rows,
        evidence,
        store_version=store_version,
    )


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
    scoped_rows: Optional[Sequence[Mapping[str, Any]]],
    delivery_cache: Optional[OfficialDeliveryCache] = None,
) -> PlanDeliveryAdmission:
    """The batches ``scope`` selects in ``entry``'s version. A whole-plan scope takes every batch of the version, its
    ``scoped_rows`` already being the version's whole plan (or lazily loaded on cache miss); a time range takes the
    batches with a task in ``scoped_rows`` (the range's rows), each counted over the version's full plan of it; a range
    without a task takes no batch and reads nothing more."""
    version = entry.version
    if scope.window is not None:
        assert scoped_rows is not None
        if not scoped_rows:
            return PlanDeliveryAdmission((), frozenset(), ())
        batch_ids = frozenset(row["batch_id"] for row in scoped_rows)
        cached = None if delivery_cache is None else delivery_cache.get_official_delivery(version)
        if cached is not None:
            return PlanDeliveryAdmission(
                (),
                frozenset(),
                (),
                cached_version_bytes=cached,
                cached_batch_ids=batch_ids,
            )
        return _admit_batches(context, version, context.archive.list_batches_by_id(version, batch_ids))
    cached = None if delivery_cache is None else delivery_cache.get_official_delivery(version)
    if cached is not None:
        return PlanDeliveryAdmission((), frozenset(), (), cached_version_bytes=cached)
    rows = context.schedule_rows(version) if scoped_rows is None else scoped_rows
    store_version = (
        (version, scope.plan_ref, delivery_cache.put_official_delivery) if delivery_cache is not None else None
    )
    return _admit(
        context,
        version,
        context.version_batches(version).values(),
        rows,
        store_version=store_version,
    )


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
    actual_basis = "completed_actual_batches" if summary["completed_actual_batch_count"] > 0 else "not_evaluated"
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
