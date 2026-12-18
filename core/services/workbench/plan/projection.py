"""Allowlisted plan/task DTOs over self-contained ScheduleHistory and Schedule rows."""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from core.models.workbench_run_effort import hours_or_none
from core.services.workbench.facts.zero_duration import point_event_dto
from core.shared.local_datetime import us_to_iso
from core.shared.strict_parse import wire_int

from .occupancy import VersionOccupancy

ADOPTED_PLAN_LABEL = "正式采用方案"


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


def row_resource_entries(rows):
    """Directory entries of plan rows under the permanent refs, business codes and labels frozen in the version."""
    entries = []
    for row in rows:
        for kind in ("machine", "operator", "supplier"):
            ref = row[kind + "_ref"]
            if ref is None:
                continue
            entries.append(
                {
                    "kind": kind,
                    "ref": ref,
                    "business_code": row[kind + "_id"],
                    "label": row[kind + "_label"],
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


def occupancy_resource_entries(occupancy: VersionOccupancy):
    """Directory entries of the machines and operators frozen history segments ran on, under their archived names."""
    return [
        {
            "kind": kind,
            "ref": identity.ref,
            "business_code": identity.entity_key,
            "label": occupancy.labels[kind, key],
        }
        for kind in ("machine", "operator")
        for key, identity in occupancy.identities[kind].items()
    ]


def resource_directory(entries):
    """One entry per resource, ordered by kind and ref. The first entry wins, following the workspace's four-tier
    precedence (in-scope current rows, frozen history segments, out-of-scope current rows, then pre-deduped
    baseline-only frozen entries)."""
    directory = {}
    for entry in entries:
        directory.setdefault((entry["kind"], entry["ref"]), entry)
    return [directory[key] for key in sorted(directory)]


def _occupied_segments(
    row: Mapping[str, Any],
    occupancy: Optional[VersionOccupancy],
) -> List[Dict[str, Any]]:
    if occupancy is None:
        return []
    return occupancy.task_segments(row)


def is_paused_remainder_row(row: Mapping[str, Any], occupancy: Optional[VersionOccupancy]) -> bool:
    """判定该正式计划行是否为暂停余段：非执行种子、非在制续占，且带冻结历史实占段或剩余件数小于目标件数。"""
    if row["basis_kind"] != "planned" or row["retention_reason"] == "wip_continuation":
        return False
    if occupancy is not None and bool(occupancy.actual_segments(row)):
        return True
    remaining = row["remaining_quantity"]
    quantity = row["quantity"]
    return remaining is not None and quantity is not None and remaining < quantity


def _build_task_dto(
    plan_ref: str,
    row: Mapping[str, Any],
    *,
    occupancy: Optional[VersionOccupancy],
    efforts: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    is_point = bool(row["is_point_event"])
    start_iso = us_to_iso(row["start_us"])
    effort = (
        efforts.get(row["operation_ref"])
        if efforts is not None and is_paused_remainder_row(row, occupancy)
        else None
    )
    task = {
        "task_ref": row["task_ref"],
        "operation_ref": row["operation_ref"],
        "plan_ref": plan_ref,
        "batch_id": row["batch_id"],
        "sequence": row["seq"],
        "process_label": row["op_type_name"],
        "source": row["source"],
        "piece_id": row["piece_id"],
        "quantity": row["quantity"],
        "remaining_quantity": row["remaining_quantity"],
        "batch_quantity": row["batch_quantity"],
        "quantity_basis": row["quantity_basis"],
        "quantity_reason": row["quantity_reason"],
        "retention_reason": row["retention_reason"],
        "slot_quantity": None if effort is None else effort.get("slot_quantity"),
        "required_standard_hours": None if effort is None else hours_or_none(effort["required_standard_us"]),
        # 槽位与外协供应商名称取本行冻结的名称（试调采用的保留安排为建稿名、新槽为保存名）；同一资源在别的段上可以另有名称。
        "machine_ref": row["machine_ref"],
        "machine_label": row["machine_label"],
        "operator_ref": row["operator_ref"],
        "operator_label": row["operator_label"],
        "supplier_ref": row["supplier_ref"],
        "supplier_label": row["supplier_label"],
        "start": start_iso,
        "end": start_iso if is_point else us_to_iso(row["end_us"]),
        "occupied_segments": _occupied_segments(row, occupancy),
    }
    if is_point:
        task.update(point_event_dto())
    return task


def project_tasks(
    plan_ref,
    rows,
    occupancy: Optional[VersionOccupancy],
    *,
    efforts: Optional[Mapping[str, Mapping[str, Any]]] = None,
):
    """Plan task DTOs under the version's frozen resources and ``occupancy`` (None for planned-basis or single-item reads)."""
    return [
        _build_task_dto(
            plan_ref,
            row,
            occupancy=occupancy,
            efforts=efforts,
        )
        for row in rows
    ]
