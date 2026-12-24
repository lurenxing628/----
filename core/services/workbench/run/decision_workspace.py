"""Read the admission's original official timeline for comparison drill-down."""

from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Tuple

from core.models.enums import DeferredOperationReason
from core.models.workbench_run_candidate import reject
from core.models.workbench_run_effort import public_operation_effort
from core.services.workbench.facts.candidate_delivery import last_operations
from core.services.workbench.facts.candidate_tasks import operation_labels, operation_sequence_order, task_span
from core.services.workbench.facts.decision_delivery import admit_official_delivery
from core.services.workbench.facts.delay_diagnosis import DelayDiagnosisRequest
from core.services.workbench.facts.delay_diagnosis_sources import (
    project_archived_calendar_delivery_and_diagnosis,
    register_run_official_delay,
)
from core.services.workbench.facts.delivery_projection import DeliveryRequest, delivery_summary
from core.services.workbench.facts.gantt_graph import official_gantt_graph

from .candidate_metrics import scoped_rows
from .decision_session import DecisionLoad, decision_source, sealed_load
from .decision_source import AdmittedDecisionQuery
from .workspace_rows import (
    ReferenceTaskRow,
    WorkspaceRowInterner,
    WorkspaceUnplannedRow,
    compact_task_span,
)


@dataclass(frozen=True)
class ReferenceWorkspaceBase:
    """终态运行的受理时正式基准不可变共享底盘（零数据库连接，按 ``(run_version, resource_view)`` 跨 ``batch_ref``/窗口共享）。"""

    resource_view: str
    run: Dict[str, Any]
    baseline: Dict[str, Any]
    input_settings: Dict[str, Any]
    valid_candidate_refs: FrozenSet[str]
    scope_template: Dict[str, Any]
    default_range_start: str
    default_range_end: str
    default_window_bounds: Tuple[datetime, datetime]
    batch_refs: Tuple[str, ...]
    batch_ref_set: FrozenSet[str]
    operation_refs_union: Tuple[str, ...]
    all_tasks: Tuple[ReferenceTaskRow, ...]
    tasks_by_batch: Mapping[str, Tuple[ReferenceTaskRow, ...]]
    all_unplanned: Tuple[WorkspaceUnplannedRow, ...]
    unplanned_by_batch: Mapping[str, Tuple[WorkspaceUnplannedRow, ...]]
    candidate_span: Optional[Dict[str, str]]
    delivery_by_batch_ref: Mapping[str, Dict[str, Any]]
    full_deliveries: Tuple[Dict[str, Any], ...]
    full_delivery_summary: Dict[str, Any]


def load_reference_workspace_base(
    conn,
    run_ref: str,
    *,
    resource_view: str,
    admit_default_scope: Callable[[Dict[str, Any], str, str, Dict[str, Any]], Any],
) -> DecisionLoad:
    """在调用方只读快照内加载受理时正式基准底盘所需归档，密封后由 ``project()`` 构建不可变 ``ReferenceWorkspaceBase``。"""
    admitted_query = AdmittedDecisionQuery(
        comparison_mode="admission_official",
        reference_candidate_ref=None,
        selected_candidate_ref=None,
        window=None,
        resource_view=resource_view,
    )
    source = decision_source(conn, run_ref, admitted_query=admitted_query)
    if source.baseline["state"] != "available":
        reject("entity_not_found", "这次排产时没有正式计划，所选方案仍可查看。", 404)
    state_dict = source.state()
    base_scope = source.scope
    scope_template = {
        key: value
        for key, value in base_scope.items()
        if key not in ("selected_candidate_ref", "range_start", "range_end")
    }
    default_range_start = base_scope["range_start"]
    default_range_end = base_scope["range_end"]
    state_fp = admit_default_scope(scope_template, default_range_start, default_range_end, state_dict)
    full_view = source.resource_view == "full_candidate"
    if not full_view:
        source.preload_official()
    default_window_bounds = source.window_bounds
    valid_candidate_refs = frozenset(row["candidate_ref"] for row in source.rows)
    _ = source.saved_run
    _ = source.external_group_labels
    source.task_intervals("reference")
    saved_deliveries = _saved_deliveries(source, None)
    return sealed_load(
        source,
        state_fp,
        _build_reference_workspace_base,
        valid_candidate_refs,
        scope_template,
        default_range_start,
        default_range_end,
        default_window_bounds,
        saved_deliveries,
    )


def load_reference_workspace(
    conn,
    run_ref,
    *,
    bind_snapshot,
    admitted_query: AdmittedDecisionQuery,
    batch_ref=None,
) -> DecisionLoad:
    source = decision_source(conn, run_ref, admitted_query=admitted_query)
    if source.baseline["state"] != "available":
        reject("entity_not_found", "这次排产时没有正式计划，所选方案仍可查看。", 404)
    full_view = source.resource_view == "full_candidate"
    if batch_ref is not None:
        if batch_ref not in source.batch_refs and (not full_view or batch_ref not in source.facts.baseline_batch_refs):
            reject("entity_not_found", "该批次不在这次排产的归档范围，请重新选择。", 404)
    elif not full_view:
        source.preload_official()
    snapshot = bind_snapshot({"kind": "run-decision-reference", **source.scope, "batch_ref": batch_ref}, source.state())
    # The workspace projects from the saved run and the reference arrangements; saved deliveries are read here.
    _ = source.saved_run
    _ = source.external_group_labels
    source.task_intervals("reference")
    return sealed_load(source, snapshot, _reference_workspace, batch_ref, _saved_deliveries(source, batch_ref))


def _saved_deliveries(source, batch_ref):
    """Read every admitted batch's saved official delivery row inside the read snapshot, keyed by ``batch_ref``.

    Admitted batches always come from ``WorkbenchRunSideBatches`` (or the run's saved reference projection) so
    existing legacy runs keep their saved judgment; only baseline batches outside this run's admission are
    re-projected with ``DelayDiagnosisRequest`` outside the transaction.
    """
    if batch_ref is not None:
        if batch_ref not in source.batch_refs:
            return {}, None
        rows_by_ref = {batch_ref: source.side_deliveries("reference", (batch_ref,))[batch_ref]}
        whole = len(source.batch_refs) == 1
        return rows_by_ref, source.side_delivery_summary("reference") if whole else None
    if source.resource_view == "full_candidate":
        rows_by_ref = source.side_deliveries("reference", source.batch_refs)
        whole = source.facts.baseline_batch_refs <= set(source.batch_refs)
        return rows_by_ref, source.side_delivery_summary("reference") if whole else None
    rows = source.completion.delivery("reference")
    rows_by_ref = {row["batch_ref"]: row for row in rows}
    whole = frozenset(rows_by_ref) == frozenset(source.batch_refs)
    return rows_by_ref, source.side_delivery_summary("reference") if whole else None


#: 原正式版本按版本归档记的延后原因说明它保留的待料工序。
_DEFERRED_MESSAGES = {
    DeferredOperationReason.MATERIAL_NOT_READY.value: "原正式来源因物料未齐套，将这道工序保留为待料暂缓。",
    DeferredOperationReason.MATERIAL_AFTER_WINDOW.value: "原正式来源因物料到齐晚于排产范围，将这道工序保留为待料暂缓。",
}


def _unplanned(labels, status, code, message):
    return {
        **labels,
        "row_ref": None,
        "status": status,
        "reason": {"code": code, "message": message},
        "occupied_machine_refs": [],
        "occupied_operator_refs": [],
        "occupied_segments": [],
    }


def _attach_reference_delivery_fields(rows, all_tasks):
    tasks_by_batch: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for task in all_tasks:
        tasks_by_batch[task["batch_ref"]].append(task)
    enriched = []
    for row in rows:
        item = dict(row)
        item["issues"] = list(item.get("issues") or ())
        item["last_operations"] = last_operations(item, tasks_by_batch.get(item["batch_ref"], ()))
        enriched.append(item)
    return enriched


def _delivery_risks(source, batch_ref, batch_refs, all_tasks, saved_deliveries):
    """Assemble reference deliveries by ``batch_ref``: admitted batches keep their saved rows, while baseline-only
    batches are projected outside SQLite via ``DeliveryRequest + DelayDiagnosisRequest`` in one archived frame."""
    saved_by_ref, saved_summary = saved_deliveries
    target_refs = [batch_ref] if batch_ref is not None else list(batch_refs)
    extra_refs = [ref for ref in target_refs if ref not in saved_by_ref]
    if not extra_refs:
        rows = [saved_by_ref[ref] for ref in target_refs]
        summary = delivery_summary(rows) if saved_summary is None else saved_summary
        return _attach_reference_delivery_fields(rows, all_tasks), summary

    request = DeliveryRequest()
    diag_request = DelayDiagnosisRequest()
    all_indices: List[int] = []
    for ref in target_refs:
        if ref in saved_by_ref:
            all_indices.append(request.saved(saved_by_ref[ref]))
    extra_tasks = source.official_details["tasks"]
    extra_intervals = source.task_intervals("reference")
    extra_indices = admit_official_delivery(
        request,
        source.facts,
        extra_tasks,
        extra_refs,
        admitted_batch_refs=frozenset(),
        intervals=extra_intervals,
    )
    all_indices.extend(extra_indices)
    extra_index_by_ref = dict(zip(extra_refs, extra_indices))
    register_run_official_delay(
        diag_request,
        facts=source.facts,
        official_details=source.official_details,
        batch_indices=extra_index_by_ref,
    )
    group = request.summary(all_indices)
    projected, diagnosis = project_archived_calendar_delivery_and_diagnosis(
        request,
        diag_request,
        facts=source.facts,
        source_ref=source.run["run_ref"],
    )
    rows = []
    for ref in target_refs:
        if ref in saved_by_ref:
            rows.append(saved_by_ref[ref])
        else:
            idx = extra_index_by_ref[ref]
            row = projected.row(idx)
            row["delay_diagnosis"] = diagnosis.public(
                idx,
                carrier="decision",
                nav_context=source._delivery_nav_context("official", ref),
            )
            rows.append(row)
    return _attach_reference_delivery_fields(rows, all_tasks), projected.summary(group)


def _build_reference_workspace_base(
    source,
    valid_candidate_refs: FrozenSet[str],
    scope_template: Dict[str, Any],
    default_range_start: str,
    default_range_end: str,
    default_window_bounds: Tuple[datetime, datetime],
    saved_deliveries,
) -> Tuple[ReferenceWorkspaceBase, Dict[str, Any]]:
    facts = source.facts
    full_view = source.resource_view == "full_candidate"
    deferred = facts.baseline_archive.deferred
    if full_view:
        all_tasks_raw = source.official_details["tasks"]
        batch_refs = sorted(set(source.batch_refs) | facts.baseline_batch_refs)
        operation_refs = set(source.admitted_operation_refs) | set(deferred)
    else:
        all_tasks_raw = source.before_tasks
        batch_refs = list(source.batch_refs)
        operation_refs = set(source.admitted_operation_refs)
    arranged = {row["operation_ref"] for row in all_tasks_raw}
    unplanned_raw = []
    for ref in operation_refs - arranged - source.closed_out_operation_refs:
        row = deferred.get(ref)
        if row is not None:
            unplanned_raw.append(
                _unplanned(
                    facts.baseline_operation_labels(row),
                    "skipped",
                    "material_deferred",
                    _DEFERRED_MESSAGES[row["reason"]],
                )
            )
        else:
            unplanned_raw.append(
                _unplanned(
                    operation_labels(facts, ref)[0],
                    "unscheduled",
                    "official_operation_unscheduled",
                    "排产时的正式计划未包含这道工序。",
                )
            )

    task_intervals = source.task_intervals("reference")
    interner = WorkspaceRowInterner()
    sorted_raw_tasks = sorted(
        all_tasks_raw, key=lambda row: (task_intervals[row["row_ref"]][0], row["operation_ref"], row["row_ref"])
    )
    all_tasks: Tuple[ReferenceTaskRow, ...] = tuple(
        interner.pack_reference_task(
            row,
            public_operation_effort(source.preparation.compact("reference", row["operation_ref"])),
            interval=task_intervals[row["row_ref"]],
        )
        for row in sorted_raw_tasks
    )
    unplanned_raw.sort(key=operation_sequence_order)
    all_unplanned: Tuple[WorkspaceUnplannedRow, ...] = tuple(
        interner.pack_unplanned(
            row,
            public_operation_effort(source.preparation.compact("reference", row["operation_ref"])),
        )
        for row in unplanned_raw
    )
    tasks_grouped: Dict[str, List[ReferenceTaskRow]] = {}
    for row in all_tasks:
        tasks_grouped.setdefault(row.batch_ref, []).append(row)
    unplanned_grouped: Dict[str, List[WorkspaceUnplannedRow]] = {}
    for row in all_unplanned:
        unplanned_grouped.setdefault(row.batch_ref, []).append(row)

    deliveries, summary = _delivery_risks(source, None, batch_refs, all_tasks_raw, saved_deliveries)
    graph = official_gantt_graph(all_tasks_raw, facts, task_intervals=task_intervals)
    base = ReferenceWorkspaceBase(
        resource_view=source.resource_view,
        run=source.run,
        baseline=source.baseline,
        input_settings=source.capture["input"].settings,
        valid_candidate_refs=valid_candidate_refs,
        scope_template=scope_template,
        default_range_start=default_range_start,
        default_range_end=default_range_end,
        default_window_bounds=default_window_bounds,
        batch_refs=tuple(batch_refs),
        batch_ref_set=frozenset(batch_refs),
        operation_refs_union=tuple(sorted(arranged | operation_refs)),
        all_tasks=all_tasks,
        tasks_by_batch={ref: tuple(items) for ref, items in tasks_grouped.items()},
        all_unplanned=all_unplanned,
        unplanned_by_batch={ref: tuple(items) for ref, items in unplanned_grouped.items()},
        candidate_span=compact_task_span(all_tasks),
        delivery_by_batch_ref={row["batch_ref"]: row for row in deliveries},
        full_deliveries=tuple(deliveries),
        full_delivery_summary=summary,
    )
    return base, graph


def project_reference_workspace_from_base(
    base: ReferenceWorkspaceBase,
    *,
    scope: Dict[str, Any],
    window_bounds: Tuple[datetime, datetime],
    selected_ref: str,
    batch_ref: Optional[str],
) -> Dict[str, Any]:
    """按本次请求 ``(selected_ref, window_bounds, batch_ref)`` 从紧凑底盘拼装正式参考工作区（不含 ``gantt_graph``）。"""
    if batch_ref is not None:
        candidate_tasks = base.tasks_by_batch.get(batch_ref, ())
        unplanned_rows = base.unplanned_by_batch.get(batch_ref, ())
        deliveries = [deepcopy(base.delivery_by_batch_ref[batch_ref])]
        summary = dict(base.full_delivery_summary) if len(base.batch_refs) == 1 else delivery_summary(deliveries)
    else:
        candidate_tasks = base.all_tasks
        unplanned_rows = base.all_unplanned
        deliveries = [deepcopy(row) for row in base.full_deliveries]
        summary = dict(base.full_delivery_summary)

    low, high = window_bounds
    tasks = [row for row in candidate_tasks if row.overlaps_window(low, high)]
    gaps = [gap.to_dict() for row in tasks for gap in row.data_gaps]
    candidate = {
        "candidate_ref": selected_ref,
        "run_ref": base.run["run_ref"],
        "label": base.baseline["label"],
        "kind": "admission_official",
        "status": "completed" if summary["incomplete_batch_count"] == 0 else "partial",
        "task_count": len(base.all_tasks),
        "completeness": "complete" if summary["incomplete_batch_count"] == 0 else "partial",
        "metrics": {},
        "data_gaps": gaps,
    }
    return {
        "candidate": candidate,
        "reference": deepcopy(base.baseline),
        "plan_ref": base.baseline["plan_ref"],
        "scope": scope,
        "workspace_scope": {
            "resource_view": base.resource_view,
            "batch_refs": list(base.batch_refs),
            "operation_refs": list(base.operation_refs_union),
        },
        "generation": {
            "run_ref": base.run["run_ref"],
            "accepted_at": base.run["accepted_at"],
            "finished_at": base.run["finished_at"],
            "input": deepcopy(base.input_settings),
            "baseline": deepcopy(base.baseline),
            "algorithm": None,
            "metadata_basis": "captured_at_run_admission",
            "execution_basis": "captured_at_run_admission",
            "data_gaps": gaps,
        },
        "tasks": [row.to_dict() for row in tasks],
        "task_count": len(tasks),
        "candidate_task_count": len(base.all_tasks),
        "tasks_complete": True,
        "task_span": compact_task_span(tasks),
        "candidate_span": None if base.candidate_span is None else dict(base.candidate_span),
        "unplanned_operations": [row.to_dict() for row in unplanned_rows],
        "unplanned_operation_count": len(unplanned_rows),
        "batch_ref": batch_ref,
        "time_scope": {
            "range_start": scope["range_start"],
            "range_end": scope["range_end"],
            "interval": "half_open_overlap",
            "time_basis": "factory_local",
            "unplanned_policy": "included_without_time_interval",
        },
        "data_gaps": gaps,
        "delivery_risks": {
            "items": deliveries,
            "summary": summary,
            "state": summary["state"],
            "batch_count": len(deliveries),
            "issues": [],
        },
    }


def _reference_workspace(source, batch_ref, saved_deliveries):
    """The admission official plan as its version published it. ``full_candidate`` shows that version whole: every
    batch head, arranged task and deferred operation of it, plus the admitted operations it did not cover;
    ``selected_batches`` only this run's admitted batches and operations. A deferred operation reads the version's own
    archive (labels, reason and work standard), an operation the version did not cover this run's admission."""
    facts = source.facts
    full_view = source.resource_view == "full_candidate"
    deferred = facts.baseline_archive.deferred
    if full_view:
        all_tasks = source.official_details["tasks"]
        batch_refs = sorted(set(source.batch_refs) | facts.baseline_batch_refs)
        operation_refs = set(source.admitted_operation_refs) | set(deferred)
    else:
        all_tasks = source.before_tasks
        batch_refs = source.batch_refs
        operation_refs = set(source.admitted_operation_refs)
    arranged = {row["operation_ref"] for row in all_tasks}
    unplanned = []
    for ref in operation_refs - arranged - source.closed_out_operation_refs:
        row = deferred.get(ref)
        if row is not None:
            unplanned.append(
                _unplanned(
                    facts.baseline_operation_labels(row),
                    "skipped",
                    "material_deferred",
                    _DEFERRED_MESSAGES[row["reason"]],
                )
            )
        else:
            unplanned.append(
                _unplanned(
                    operation_labels(facts, ref)[0],
                    "unscheduled",
                    "official_operation_unscheduled",
                    "排产时的正式计划未包含这道工序。",
                )
            )
    batches = {batch_ref} if batch_ref is not None else set(batch_refs)
    tasks = scoped_rows(
        all_tasks,
        batches,
        *source.window_bounds,
        task_intervals=source.task_intervals("reference"),
    )
    tasks.sort(key=lambda row: (row["start"], row["operation_ref"], row["row_ref"]))
    unplanned = [row for row in unplanned if row["batch_ref"] in batches]
    unplanned.sort(key=operation_sequence_order)
    tasks = [
        dict(
            row, operation_effort=public_operation_effort(source.preparation.compact("reference", row["operation_ref"]))
        )
        for row in tasks
    ]
    unplanned = [
        dict(
            row, operation_effort=public_operation_effort(source.preparation.compact("reference", row["operation_ref"]))
        )
        for row in unplanned
    ]
    deliveries, summary = _delivery_risks(source, batch_ref, batch_refs, all_tasks, saved_deliveries)
    graph = official_gantt_graph(all_tasks, source.facts, task_intervals=source.task_intervals("reference"))
    gaps = [gap for row in tasks for gap in row["data_gaps"]]
    candidate = {
        "candidate_ref": source.selected_ref,
        "run_ref": source.run["run_ref"],
        "label": source.baseline["label"],
        "kind": "admission_official",
        "status": "completed" if summary["incomplete_batch_count"] == 0 else "partial",
        "task_count": len(all_tasks),
        "completeness": "complete" if summary["incomplete_batch_count"] == 0 else "partial",
        "metrics": {},
        "data_gaps": gaps,
    }
    return {
        "candidate": candidate,
        "reference": source.baseline,
        "plan_ref": source.baseline["plan_ref"],
        "scope": source.scope,
        "workspace_scope": {
            "resource_view": source.resource_view,
            "batch_refs": batch_refs,
            "operation_refs": sorted(arranged | operation_refs),
        },
        "generation": {
            "run_ref": source.run["run_ref"],
            "accepted_at": source.run["accepted_at"],
            "finished_at": source.run["finished_at"],
            "input": source.capture["input"].settings,
            "baseline": source.baseline,
            "algorithm": None,
            "metadata_basis": "captured_at_run_admission",
            "execution_basis": "captured_at_run_admission",
            "data_gaps": gaps,
        },
        "tasks": tasks,
        "task_count": len(tasks),
        "candidate_task_count": len(all_tasks),
        "tasks_complete": True,
        "task_span": task_span(tasks),
        "candidate_span": task_span(all_tasks),
        "gantt_graph": graph,
        "unplanned_operations": unplanned,
        "unplanned_operation_count": len(unplanned),
        "batch_ref": batch_ref,
        "time_scope": {
            "range_start": source.scope["range_start"],
            "range_end": source.scope["range_end"],
            "interval": "half_open_overlap",
            "time_basis": "factory_local",
            "unplanned_policy": "included_without_time_interval",
        },
        "data_gaps": gaps,
        "delivery_risks": {
            "items": deliveries,
            "summary": summary,
            "state": summary["state"],
            "batch_count": len(deliveries),
            "issues": [],
        },
    }
