"""Strict raw-row validation and exact-scope classification for candidate runs."""

from collections import defaultdict
from dataclasses import fields, replace
from typing import Callable, NoReturn, Optional, Tuple

from core.algorithm_contracts.value_domains import INTERNAL
from core.models.batch import Batch
from core.models.batch_operation import BatchOperation
from core.models.workbench_preflight import issue
from core.models.workbench_run_compute import CandidateRunInputError
from core.shared.stored_dates import stored_date

from .candidate_projection import AdmittedDispositions, admit_disposition_rows
from .preflight_dependencies import link_chain, link_predecessors

_SCHEDULED = ("eligible", "auto_assign_required")


def fail(reason, message, **context) -> NoReturn:
    raise CandidateRunInputError(reason, message, issues=[issue(reason, message, **context)])


def batch_ready_date(row) -> Tuple[Optional[str], bool]:
    """解析一次批次齐套日期：返回 ``(normalized_day, is_invalid)``，区分未填 ``(None, False)`` 与坏值 ``(None, True)``。"""
    raw = row["ready_date"]
    if raw is None:
        return None, False
    day = stored_date(raw)
    return day, day is None


def batch_model(row, *, parsed_ready_date: Tuple[Optional[str], bool]):
    """``row`` is a stored batch: its primary/foreign keys and quantity are held by the Batches table constraints."""
    if row["due_date"] is not None and stored_date(row["due_date"]) is None:
        fail("invalid_batch_date", "有批次的交期或齐套日期填得不对，这次排产没有开始。请到批次管理按 2026-09-13 这样改好。", batch_id=row["batch_id"], field="due_date")
    ready_day, ready_invalid = parsed_ready_date
    if ready_invalid:
        fail("invalid_batch_date", "有批次的交期或齐套日期填得不对，这次排产没有开始。请到批次管理按 2026-09-13 这样改好。", batch_id=row["batch_id"], field="ready_date")
    values = {item.name: row[item.name] for item in fields(Batch)}
    values["ready_date"] = ready_day
    return Batch(**values)


def operation_model(row):
    """``row`` is a stored operation: its primary/foreign keys, sequence, ``op_type_name``, ``piece_id`` and numeric domains are held by the BatchOperations table constraints."""
    if row["source"] == INTERNAL:
        for key in ("setup_hours", "unit_hours"):
            if row[key] is None:
                fail("hours_missing", "工序工时缺失，本次未开始排产。请到工艺资料补填。", op_id=row["id"], field=key)
    return BatchOperation(**{item.name: row[item.name] for item in fields(BatchOperation)})


def is_protected_operation(projection) -> bool:
    """工序已有报工即进入执行保护口径（预检与受理共用）。

    预检与受理只读有效工序，来源受表约束；没有报工的工序台账只会是 incomplete，不会 invalid（超报必先有报工）。"""
    return bool(projection.reports)


def classify_rows(
    facts, settings, selection, batches, operations, projections, guarded_ids, *, external_cycles,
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
            checks, batch, raw, projection, settings, guarded_ids, cycles, ready_day=batches[op.batch_id].ready_date,
            readiness_end=None if readiness_end_for is None else readiness_end_for(ref),
        )
        rows.append({"operation_ref": ref, "op_id": op.id, "batch_ref": batch["ref"], "batch_id": op.batch_id,
                     "piece_id": op.piece_id, "sequence": op.seq, "status": status, "issues": reasons,
                     "material_ready_date": release, "predecessor_refs": [], "execution": projection.to_dict()})
        if op.id in cycles:
            rows[-1]["external_execution_cycle"] = cycles[op.id]
    _link_dispositions(rows, raw_batches, selection.piece_scope)
    blocked = [row for row in rows if row["status"] == "blocked"]
    if blocked:
        raise CandidateRunInputError("input_blocked", "排产资料还有缺项，不能开始。请先补齐下方列出的项。", issues=blocked)
    if not any(row["status"] in _SCHEDULED for row in rows) and not cycles:
        raise CandidateRunInputError("no_eligible_operations", "选定范围内没有可排的工序。请调整范围后重试。", issues=rows)
    mutable, releases = _mutable_scope(operations, rows)
    return rows, mutable, releases


def preflight_classification(operations, projections, guarded_ids, preflight_rows, *, external_cycles):
    by_id = {row["op_id"]: row for row in preflight_rows}
    cycles = external_cycles
    rows = []
    for op in operations:
        source = by_id[op.id]
        ref = source["operation_ref"]
        if op.id in guarded_ids:
            status = "protected"
            reasons = [issue("actuals_preserved", "已开工工序保留原安排。")]
            release = None
        elif source["status"] == "protected" and (
            op.id not in cycles or any(item["code"] == "actuals_preserved" for item in source["issues"])
        ):
            status = "blocked"
            reasons = [issue("execution_protection_unresolved", "这道工序已经有报工记录，这次排产保不住它的原安排，排产没有开始。请把它移出排产范围。")]
            release = None
        else:
            status = source["status"]
            reasons = source["issues"]
            release = (
                None
                if status in ("blocked", "protected")
                or any(item["code"] == "material_after_window" for item in reasons)
                else source["material_ready_date"]
            )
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
        if op.id in cycles:
            row["external_execution_cycle"] = cycles[op.id]
        rows.append(row)
    blocked = [row for row in rows if row["status"] == "blocked"]
    if blocked:
        raise CandidateRunInputError("input_blocked", "排产资料还有缺项，不能开始。请先补齐下方列出的项。", issues=blocked)
    if not any(row["status"] in _SCHEDULED for row in rows) and not cycles:
        raise CandidateRunInputError("no_eligible_operations", "选定范围内没有可排的工序。请调整范围后重试。", issues=rows)
    mutable, releases = _mutable_scope(operations, rows)
    return rows, mutable, releases


def _disposition_mismatch() -> NoReturn:
    fail("admission_disposition_mismatch", "受理时保存的工序处置和这次排产读到的工序对不上，这次排产没有计算。请重新做排产检查。")


def admit_run_dispositions(raw) -> AdmittedDispositions:
    """Admit and index a run's saved disposition rows once for both solver classification and decision read models."""
    indexed = admit_disposition_rows(raw, on_invalid=_disposition_mismatch)
    return AdmittedDispositions(rows=raw, by_ref=indexed)


def admitted_classification(operations, admitted: AdmittedDispositions, protected_ids):
    """The admission's archived classification is the run's only disposition source.

    Facts are unchanged since admission (the worker checks this), so the worker
    never reclassifies: date-dependent material readiness cannot drift overnight.
    """
    rows = admitted.rows
    if (sorted(row["op_id"] for row in rows) != sorted(op.id for op in operations)
            or {row["op_id"] for row in rows if row["status"] == "protected"} != set(protected_ids)):
        _disposition_mismatch()
    mutable, releases = _mutable_scope(operations, rows)
    return rows, mutable, releases


def _mutable_scope(operations, rows):
    scheduled = {row["op_id"]: row for row in rows if row["status"] in _SCHEDULED}
    mutable = [_assignable_operation(op, scheduled[op.id]["issues"]) for op in operations if op.id in scheduled]
    return mutable, {op_id: row["material_ready_date"] for op_id, row in scheduled.items()}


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
            fail("route_missing", "选中的批次还没有工序，这次排产没有开始。请先到批次管理给它生成工艺。", batch_ref=batch["ref"])


def _classification(
    checks, batch, op, projection, settings, guarded_ids, cycles, *, ready_day: Optional[str],
    readiness_end: Optional[str],
):
    if op["id"] in guarded_ids:
        return "protected", [issue("actuals_preserved", "已开工工序保留原安排。")], None
    if is_protected_operation(projection):
        return "blocked", [issue("execution_protection_unresolved", "这道工序已经有报工记录，这次排产保不住它的原安排，排产没有开始。请把它移出排产范围。")], None
    gaps = checks.protected_resources(op) if op["id"] in cycles else checks.fields(batch, op)
    if gaps:
        return "blocked", gaps, None
    if op["id"] in cycles:
        return "protected", [issue("external_group_actuals_preserved", "合并外协组已有实际记录，整组保留同一固定周期。")], None
    if readiness_end is not None:
        # 待料与齐套按这道工序自己的判定日看；资源分配仍读这次输入自己的设置。
        settings = {**settings, "end_date": readiness_end}
    ready, release = checks.operation_readiness(batch, op, settings)
    release_day = release if not ready and release != "1900-01-01" else None
    status, reasons = mutable_classification(checks, op, settings, ready, ready_day=ready_day)
    return status, reasons, release_day


def mutable_classification(checks, op, settings, ready_reasons, *, ready_day: Optional[str]):
    """One scheduling disposition for unreported, structurally valid raw work."""
    if ready_reasons:
        return "skipped", list(ready_reasons)
    if settings["ready_check"] and ready_day is not None and ready_day > settings["end_date"]:
        return "skipped", [issue(
            "ready_after_window",
            f"这个批次 {ready_day} 齐套，晚于本序最晚排到的日期 {settings['end_date']}，本次不排这道工序。",
        )]
    resources = checks.resources(op)
    if resources:
        return ("auto_assign_required" if settings["missing_resource_policy"] == "auto_assign" else "skipped"), resources
    return "eligible", []


_CLEAR_OPERATOR_CODES = frozenset({
    "operator_missing",
    "operator_skill_missing",
    "machine_authorization_missing",
})


def assignable_resource_ids(machine_id, operator_id, gap_codes):
    """按资源缺口码归约自动分配时保留的固定设备/人员，失效预设统一清空为 None。"""
    if not gap_codes:
        return machine_id, operator_id
    return (
        None if "machine_missing" in gap_codes else machine_id,
        None if gap_codes.intersection(_CLEAR_OPERATOR_CODES) else operator_id,
    )


def _assignable_operation(op, gaps):
    if not gaps:
        return op
    machine_id, operator_id = assignable_resource_ids(
        op.machine_id, op.operator_id, {row["code"] for row in gaps}
    )
    return replace(op, machine_id=machine_id, operator_id=operator_id)
