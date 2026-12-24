"""Strict raw-row validation and exact-scope classification for candidate runs."""

from collections import defaultdict
from dataclasses import fields
from typing import AbstractSet, Any, Callable, Dict, List, Mapping, NamedTuple, NoReturn, Optional, Tuple

from core.models.batch import Batch
from core.models.batch_operation import BatchOperation
from core.models.enums import SourceType
from core.models.workbench_preflight import issue
from core.models.workbench_run_compute import CandidateRunInputError, fail
from core.shared.stored_dates import stored_date

from .candidate_projection import AdmittedDispositions, admit_disposition_rows
from .preflight_dependencies import link_chain, link_predecessors

_SCHEDULED = ("eligible", "auto_assign_required")


def batch_ready_date(row) -> Tuple[Optional[str], bool]:
    """解析一次批次齐套日期：返回 ``(存储日期原文, is_invalid)``，区分未填 ``(None, False)`` 与坏值 ``(None, True)``。"""
    raw = row["ready_date"]
    if raw is None:
        return None, False
    day = stored_date(raw)
    return day, day is None


def batch_model(row, *, ready_date_invalid: bool):
    """``row`` is a stored batch: its primary/foreign keys and quantity are held by the Batches table constraints.
    ``ready_date_invalid`` is its ready date's verdict (``batch_ready_date``), judged once by the caller."""
    if row["due_date"] is not None and stored_date(row["due_date"]) is None:
        fail(
            "invalid_batch_date",
            "有批次的交期或齐套日期填得不对，这次排产没有开始。请到批次管理按 2026-09-13 这样改好。",
            batch_id=row["batch_id"],
            field="due_date",
        )
    if ready_date_invalid:
        fail(
            "invalid_batch_date",
            "有批次的交期或齐套日期填得不对，这次排产没有开始。请到批次管理按 2026-09-13 这样改好。",
            batch_id=row["batch_id"],
            field="ready_date",
        )
    return Batch(**{item.name: row[item.name] for item in fields(Batch)})


def operation_model(row):
    """``row`` is a stored operation: its primary/foreign keys, sequence, ``op_type_name``, ``piece_id`` and numeric domains are held by the BatchOperations table constraints."""
    if row["source"] == SourceType.INTERNAL.value:
        for key in ("setup_us", "unit_us"):
            if row[key] is None:
                fail("hours_missing", "工序工时缺失，本次未开始排产。请到工艺资料补填。", op_id=row["id"], field=key)
    return BatchOperation(**{item.name: row[item.name] for item in fields(BatchOperation)})


def is_protected_operation(projection) -> bool:
    """工序已有报工即进入执行保护口径（预检与受理共用）。

    预检与受理只读有效工序，来源受表约束；没有报工的工序台账只会是 incomplete，不会 invalid（超报必先有报工）。"""
    return bool(projection.reports)


def continuation_preserved_issue(eta) -> dict:
    return issue("actuals_preserved", f"已开工，连续占机到预计完工（{eta.isoformat(sep=' ')}）。")


def _has_schedulable_or_active_seed(
    rows,
    *,
    cycles,
    continuation_ids: AbstractSet[int],
    closed_out_op_ids: AbstractSet[int],
    allow_all_seeded: bool,
) -> bool:
    if any(row["status"] in _SCHEDULED for row in rows) or cycles or continuation_ids:
        return True
    return allow_all_seeded and any(
        row["status"] == "protected" and row["op_id"] not in closed_out_op_ids for row in rows
    )


def classify_rows(
    facts,
    settings,
    selection,
    batches,
    operations,
    projections,
    guarded_ids,
    *,
    external_cycles,
    continuation_ids: AbstractSet[int],
    paused_ids: AbstractSet[int],
    execution_facts: Mapping[int, Any],
    closed_out_op_ids: AbstractSet[int],
    allow_all_seeded: bool,
    readiness_end_for: Optional[Callable[[str], str]],
):
    """Classify every selected operation once. A run judges material and batch readiness by its own ``settings``;
    a trial adoption hands over ``readiness_end_for``, the day each operation is judged by
    (``trial.materials.trial_readiness_end``), so its classification reads the days its check read."""
    checks = facts.checks()
    raw_batches = {row["batch_id"]: row for row in selection.raw_batches}
    cycles = external_cycles
    rows = []
    for op, raw in zip(operations, selection.operations):
        batch = raw_batches[op.batch_id]
        ref = facts.operation_refs[raw["id"]]
        projection = projections[ref]
        status, reasons, release = _classification(
            checks,
            batch,
            raw,
            projection,
            settings,
            guarded_ids,
            cycles,
            continuation_ids=continuation_ids,
            paused_ids=paused_ids,
            execution_facts=execution_facts,
            ready_day=batches[op.batch_id].ready_date,
            readiness_end=None if readiness_end_for is None else readiness_end_for(ref),
        )
        row = {
            "operation_ref": ref,
            "op_id": op.id,
            "batch_ref": batch["ref"],
            "batch_id": op.batch_id,
            "piece_id": op.piece_id,
            "sequence": op.seq,
            "status": status,
            "issues": reasons,
            "material_ready_date": release,
            "predecessor_refs": [],
            "execution": projection.to_dict(),
        }
        if op.id in continuation_ids:
            row["execution_disposition"] = "continuation"
        elif op.id in paused_ids:
            row["execution_disposition"] = "paused"
        if op.id in cycles:
            row["external_execution_cycle"] = cycles[op.id]
        rows.append(row)
    _link_dispositions(rows, raw_batches, selection.piece_scope)
    blocked = [row for row in rows if row["status"] == "blocked"]
    if blocked:
        raise CandidateRunInputError(
            "input_blocked", "排产资料还有缺项，不能开始。请先补齐下方列出的项。", issues=blocked
        )
    if not _has_schedulable_or_active_seed(
        rows,
        cycles=cycles,
        continuation_ids=continuation_ids,
        closed_out_op_ids=closed_out_op_ids,
        allow_all_seeded=allow_all_seeded,
    ):
        raise CandidateRunInputError(
            "no_eligible_operations", "选定范围内没有可排的工序。请调整范围后重试。", issues=rows
        )
    return rows, _mutable_scope(operations, rows)


def preflight_classification(
    operations,
    projections,
    guarded_ids,
    preflight_rows,
    *,
    external_cycles,
    continuation_ids: AbstractSet[int],
    paused_ids: AbstractSet[int],
    execution_facts: Mapping[int, Any],
    closed_out_op_ids: AbstractSet[int],
    allow_all_seeded: bool,
):
    by_id = {row["op_id"]: row for row in preflight_rows}
    cycles = external_cycles
    rows = []
    for op in operations:
        source = by_id[op.id]
        ref = source["operation_ref"]
        if op.id in guarded_ids:
            status = "protected"
            reasons = (
                [continuation_preserved_issue(execution_facts[op.id].continuation_eta)]
                if op.id in continuation_ids
                else [issue("actuals_preserved", "已开工工序保留原安排。")]
            )
            release = None
        elif source["status"] == "protected" and op.id not in cycles:
            status = "blocked"
            reasons = [
                issue(
                    "execution_protection_unresolved",
                    "这道工序已经有报工记录，这次排产保不住它的原安排，排产没有开始。请把它移出排产范围。",
                )
            ]
            release = None
        else:
            status = source["status"]
            reasons = source["issues"]
            release = None if status in ("blocked", "protected") else source["material_ready_date"]
        row = {
            "operation_ref": ref,
            "op_id": op.id,
            "batch_ref": source["batch_ref"],
            "batch_id": op.batch_id,
            "piece_id": op.piece_id,
            "sequence": op.seq,
            "status": status,
            "issues": reasons,
            "material_ready_date": release,
            "predecessor_refs": source["predecessor_refs"],
            "execution": projections[ref].to_dict(),
        }
        if op.id in continuation_ids:
            row["execution_disposition"] = "continuation"
        elif op.id in paused_ids:
            row["execution_disposition"] = "paused"
        if op.id in cycles:
            row["external_execution_cycle"] = cycles[op.id]
        rows.append(row)
    blocked = [row for row in rows if row["status"] == "blocked"]
    if blocked:
        raise CandidateRunInputError(
            "input_blocked", "排产资料还有缺项，不能开始。请先补齐下方列出的项。", issues=blocked
        )
    if not _has_schedulable_or_active_seed(
        rows,
        cycles=cycles,
        continuation_ids=continuation_ids,
        closed_out_op_ids=closed_out_op_ids,
        allow_all_seeded=allow_all_seeded,
    ):
        raise CandidateRunInputError(
            "no_eligible_operations", "选定范围内没有可排的工序。请调整范围后重试。", issues=rows
        )
    return rows, _mutable_scope(operations, rows)


def _disposition_mismatch() -> NoReturn:
    fail(
        "admission_disposition_mismatch",
        "排产时保存的工序处置和这次排产读到的工序对不上，这次排产没有计算。请重新做排产检查。",
    )


def admit_run_dispositions(raw) -> AdmittedDispositions:
    """Admit and index a run's saved disposition rows once for both solver classification and decision read models."""
    return admit_disposition_rows(raw, on_invalid=_disposition_mismatch)


def admitted_classification(operations, admitted: AdmittedDispositions, protected_ids):
    """The admission's archived classification is the run's only disposition source.

    Disposition and computation read the same admitted run archive, so the worker
    never reclassifies: date-dependent material readiness cannot drift overnight. The admission's unique ``op_id``
    index covers exactly ``operations``, one row each.
    """
    rows = admitted.rows
    if admitted.by_id.keys() != {op.id for op in operations} or {
        row["op_id"] for row in rows if row["status"] == "protected"
    } != set(protected_ids):
        _disposition_mismatch()
    return rows, _mutable_scope(operations, rows)


class SchedulingPreset(NamedTuple):
    """一道参排工序这次排产保留的预设设备/人员：自动分配按资源缺口清掉的一侧为 None（``assignable_resource_ids``）。"""

    kept_machine_id: Optional[str]
    kept_operator_id: Optional[str]


def _mutable_scope(
    operations,
    rows,
) -> Tuple[List[BatchOperation], Dict[int, SchedulingPreset], Dict[int, Tuple[str, ...]]]:
    """参排工序（原始工序模型）、它们这次保留的预设资源，以及自制参排工序缺的资源名（只记有缺的）。"""
    scheduled = {row["op_id"]: row for row in rows if row["status"] in _SCHEDULED}
    mutable = [op for op in operations if op.id in scheduled]
    presets: Dict[int, SchedulingPreset] = {}
    missing_internal_resources: Dict[int, Tuple[str, ...]] = {}
    for op in mutable:
        preset = SchedulingPreset(
            *assignable_resource_ids(op.machine_id, op.operator_id, {row["code"] for row in scheduled[op.id]["issues"]})
        )
        presets[op.id] = preset
        if op.source == SourceType.INTERNAL.value:
            missing = tuple(
                label
                for value, label in ((preset.kept_machine_id, "设备"), (preset.kept_operator_id, "人员"))
                if value is None
            )
            if missing:
                missing_internal_resources[op.id] = missing
    return mutable, presets, missing_internal_resources


def _link_dispositions(rows, batches, piece_scope):
    by_batch = defaultdict(list)
    for row in rows:
        by_batch[row["batch_id"]].append(row)
    if piece_scope is None:
        for chain in by_batch.values():
            link_chain(chain)
    else:
        link_predecessors(rows, piece_scope)
    for batch_id, batch in batches.items():
        if batch_id not in by_batch:
            fail(
                "route_missing",
                "选中的批次还没有工序，这次排产没有开始。请先到批次管理给它生成工艺。",
                batch_ref=batch["ref"],
            )


def _classification(
    checks,
    batch,
    op,
    projection,
    settings,
    guarded_ids,
    cycles,
    *,
    continuation_ids,
    paused_ids,
    execution_facts,
    ready_day: Optional[str],
    readiness_end: Optional[str],
):
    if op["id"] in guarded_ids:
        if op["id"] in continuation_ids:
            return "protected", [continuation_preserved_issue(execution_facts[op["id"]].continuation_eta)], None
        return "protected", [issue("actuals_preserved", "已开工工序保留原安排。")], None
    if is_protected_operation(projection) and op["id"] not in paused_ids:
        return (
            "blocked",
            [
                issue(
                    "execution_protection_unresolved",
                    "这道工序已经有报工记录，这次排产保不住它的原安排，排产没有开始。请把它移出排产范围。",
                )
            ],
            None,
        )
    gaps = checks.protected_resources(op) if op["id"] in cycles else checks.fields(batch, op)
    if gaps:
        return "blocked", gaps, None
    if op["id"] in cycles:
        return (
            "protected",
            [issue("external_group_actuals_preserved", "合并外协组已有实际记录，整组保留同一固定周期。")],
            None,
        )
    if readiness_end is not None:
        # 待料与齐套按这道工序自己的判定日看；资源分配仍读这次输入自己的设置。
        settings = {**settings, "end_date": readiness_end}
    ready, release = checks.operation_readiness(batch, op, settings)
    release_day = release if release != "1900-01-01" else None
    status, reasons = mutable_classification(checks, op, settings, ready, ready_day=ready_day)
    return status, reasons, release_day


def mutable_classification(checks, op, settings, ready_reasons, *, ready_day: Optional[str]):
    """One scheduling disposition for unreported, structurally valid raw work.

    晚齐套/晚到料跳过仍完整保留预设资源缺口，避免掩盖静态设备/人员缺口；分阶段待料采用语义由
    ``material_deferred_reasons`` 按资源策略隔离，不被预设自动派工缺口误污染。"""
    reasons = list(ready_reasons)
    if not reasons and settings["ready_check"] and ready_day is not None and ready_day > settings["end_date"]:
        reasons.append(
            issue(
                "ready_after_window",
                f"这个批次 {ready_day} 齐套，晚于本序最晚排到的日期 {settings['end_date']}，本次不排这道工序。",
            )
        )
    resources = checks.resources(op)
    if reasons:
        if resources:
            reasons.extend(resources)
        return "skipped", reasons
    if resources:
        return (
            "auto_assign_required" if settings["missing_resource_policy"] == "auto_assign" else "skipped"
        ), resources
    return "eligible", []


_OPERATOR_GAP_CODES = frozenset(
    {
        "operator_missing",
        "operator_skill_missing",
        "machine_authorization_missing",
    }
)


def assignable_resource_ids(machine_id, operator_id, gap_codes):
    """按资源缺口码（``PreflightChecks.resources``）归约自动分配时保留的固定设备/人员：设备缺口清设备，人员缺口、
    资格缺口或人机授权缺口清人员。授权缺口只在预设设备有效、预设人员在岗时才报，清人员后保留有效预设设备进入
    单侧自动配对；预设设备无效而人员合格在岗时，只清设备、保留人员。
    """
    eff_machine = None if "machine_missing" in gap_codes else machine_id
    eff_operator = None if gap_codes.intersection(_OPERATOR_GAP_CODES) else operator_id
    return eff_machine, eff_operator
