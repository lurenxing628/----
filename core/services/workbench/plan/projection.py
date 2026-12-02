"""Allowlisted plan/task DTOs over self-contained ScheduleHistory and Schedule rows."""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Protocol, Set, Tuple

from core.services.workbench.facts.zero_duration import point_event_dto
from core.shared.local_datetime import us_to_iso
from core.shared.strict_parse import wire_int

from .occupancy import ExecutionSeedSegments

ADOPTED_PLAN_LABEL = "正式采用方案"


class TaskSegmentSource(Protocol):
    def task_segments(self, operation_ref: str) -> List[Dict[str, Any]]: ...


def project_official_plan(plan_ref: str, version: int, *, is_current_official: bool) -> Dict[str, Any]:
    return {
        "plan_ref": plan_ref,
        "version": wire_int(version),
        "kind": "official",
        "is_current_official": is_current_official,
        "display_name": ADOPTED_PLAN_LABEL,
    }


def project_plan(entry, plan_ref):
    """``entry.version`` is a ScheduleHistory key: an INTEGER PRIMARY KEY that only ScheduleVersionSeq
    (AUTOINCREMENT) allocates, so it is a positive int."""
    return project_official_plan(
        plan_ref,
        entry.version,
        is_current_official=entry.is_current_official,
    )


def resource_ref(row, kind, identities):
    key = row[kind + "_id"]
    if key is None:
        return None
    return identities[kind][key].ref


def build_plan_provenance(
    history: Dict[str, Any], *, algorithm: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    return {
        "source_kind": history["source_kind"],
        "source_ref": history["source_ref"],
        "source_label": history["source_label"],
        "run_ref": history["run_ref"],
        "accepted_at": history["accepted_at"],
        "finished_at": history["finished_at"],
        "adopted_at": history["adopted_at"],
        "algorithm": algorithm,
        "baseline": {
            "baseline_ref": history["baseline_ref"],
            "version": history["baseline_version"],
            "kind": history["baseline_kind"],
            "captured_at": history["baseline_captured_at"],
            "captured_task_count": history["baseline_captured_task_count"],
        },
    }


def row_resource_entries(rows, resources):
    """Directory entries of current-plan rows: machines and operators under their live names (``NOT NULL``, every
    resource and file input rejecting a blank one), suppliers under the label frozen in the row."""
    entries = []
    for row in rows:
        for kind in ("machine", "operator"):
            key = row[kind + "_id"]
            if key is None:
                continue
            identity = resources[kind][key]
            entries.append(
                {"kind": kind, "ref": identity.ref, "business_code": identity.entity_key, "label": row[kind + "_name"]}
            )
        if row["supplier_ref"] is not None:
            entries.append(
                {
                    "kind": "supplier",
                    "ref": row["supplier_ref"],
                    "business_code": row["supplier_id"],
                    "label": row["supplier_label"],
                }
            )
    return entries


def row_frozen_resource_entries(rows, seen: Set[Tuple[str, str]]):
    """Frozen directory entries of baseline ``rows`` whose ``(kind, ref)`` is not yet in ``seen``;
    mutates ``seen`` in place so each resource key is emitted at most once."""
    entries = []
    for row in rows:
        for kind in ("machine", "operator", "supplier"):
            ref = row[kind + "_ref"]
            if ref is None:
                continue
            key = (kind, ref)
            if key in seen:
                continue
            seen.add(key)
            entries.append(
                {
                    "kind": kind,
                    "ref": ref,
                    "business_code": row[kind + "_id"],
                    "label": row[kind + "_label"],
                }
            )
    return entries


def seed_resource_entries(seed_segments: Optional[ExecutionSeedSegments]):
    """Directory entries of the machines and operators the execution seeds' occupied segments ran on, under their
    live names (``plan.occupancy.ExecutionSeedSegments``); none when the segments could not be read."""
    if seed_segments is None:
        return []
    return [{"kind": kind, "ref": identity.ref, "business_code": key, "label": seed_segments.labels[kind, key]}
            for kind in ("machine", "operator") for key, identity in seed_segments.identities[kind].items()]


def resource_directory(entries):
    """One entry per resource, ordered by kind and ref. The first entry wins, following the workspace's four-tier
    precedence (in-scope current rows, execution-seed segments, out-of-scope current rows, then pre-deduped
    baseline-only frozen entries)."""
    directory = {}
    for entry in entries:
        directory.setdefault((entry["kind"], entry["ref"]), entry)
    return [directory[key] for key in sorted(directory)]


def _occupied_segments(row: Mapping[str, Any], seed_segments: Optional[TaskSegmentSource]) -> List[Dict[str, Any]]:
    """An internal execution seed's occupied segments, the same DTO the candidate side gives
    (``facts.candidate_tasks.occupied_resource_details``); ``[]`` for every other row and when the projection carries
    no segments (``seed_segments`` None: they could not be read, or the rows are planned-basis rows arranged as the
    original plan)."""
    if seed_segments is None or row["source"] != "internal" or row["basis_kind"] != "execution_seed":
        return []
    return seed_segments.task_segments(row["operation_ref"])


def _build_task_dto(
    plan_ref: str,
    row: Mapping[str, Any],
    *,
    machine_ref: Optional[str],
    operator_ref: Optional[str],
    seed_segments: Optional[TaskSegmentSource],
) -> Dict[str, Any]:
    is_point = bool(row["is_point_event"])
    start_iso = us_to_iso(row["start_us"])
    task = {
        "task_ref": row["task_ref"],
        "operation_ref": row["operation_ref"],
        "plan_ref": plan_ref,
        "batch_id": row["batch_id"],
        "sequence": row["seq"],
        "process_label": row["op_type_name"],
        "piece_id": row["piece_id"],
        "quantity": row["quantity"],
        "batch_quantity": row["batch_quantity"],
        "quantity_basis": row["quantity_basis"],
        "quantity_reason": row["quantity_reason"],
        "machine_ref": machine_ref,
        "operator_ref": operator_ref,
        "supplier_ref": row["supplier_ref"],
        "start": start_iso,
        "end": start_iso if is_point else us_to_iso(row["end_us"]),
        "occupied_segments": _occupied_segments(row, seed_segments),
    }
    if is_point:
        task.update(point_event_dto())
    return task


def project_tasks(plan_ref, rows, resources, seed_segments: Optional[TaskSegmentSource]):
    """Current-plan task DTOs; ``seed_segments`` is the read's ``SeedSegmentsRead.segments`` or frozen graph
    segments covering ``rows``, None for planned-basis rows (``_occupied_segments``)."""
    return [
        _build_task_dto(
            plan_ref,
            row,
            machine_ref=resource_ref(row, "machine", resources),
            operator_ref=resource_ref(row, "operator", resources),
            seed_segments=seed_segments,
        )
        for row in rows
    ]


def project_frozen_tasks(plan_ref, rows, seed_segments: Optional[TaskSegmentSource]):
    """A baseline version's task DTOs under the resources and segments it froze."""
    return [
        {
            **_build_task_dto(
                plan_ref,
                row,
                machine_ref=row["machine_ref"],
                operator_ref=row["operator_ref"],
                seed_segments=seed_segments,
            ),
            "machine_label": row["machine_label"],
            "operator_label": row["operator_label"],
            "supplier_label": row["supplier_label"],
        }
        for row in rows
    ]
