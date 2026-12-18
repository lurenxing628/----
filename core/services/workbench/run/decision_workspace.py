"""Read the admission's original official timeline for comparison drill-down."""

from core.models.enums import DeferredOperationReason
from core.models.workbench_run_candidate import reject
from core.models.workbench_run_effort import public_operation_effort
from core.services.workbench.facts.candidate_tasks import operation_labels, operation_sequence_order, task_span
from core.services.workbench.facts.decision_delivery import admit_official_delivery
from core.services.workbench.facts.delivery_projection import DeliveryRequest, delivery_summary
from core.services.workbench.facts.gantt_graph import official_gantt_graph

from .candidate_metrics import scoped_rows
from .decision_session import DecisionLoad, decision_source, sealed_load
from .decision_source import AdmittedDecisionQuery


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
        reject("entity_not_found", "这次排产受理时没有正式计划，所选候选仍可查看。", 404)
    full_view = source.resource_view == "full_candidate"
    if batch_ref is not None:
        if batch_ref not in source.batch_refs and (not full_view or batch_ref not in source.facts.baseline_batch_refs):
            reject("entity_not_found", "该批次不在这次排产的归档范围，请重新选择。", 404)
    elif not full_view:
        source.preload_official()
    snapshot = bind_snapshot({"kind": "run-decision-reference", **source.scope, "batch_ref": batch_ref}, source.state())
    # The workspace projects from the saved run and the reference arrangements; saved deliveries are read here.
    _ = source.saved_run
    source.task_intervals("reference")
    return sealed_load(source, snapshot, _reference_workspace, batch_ref, _saved_deliveries(source, batch_ref))


def _saved_deliveries(source, batch_ref):
    """The reference deliveries the workspace shows as saved, with their summary: an admitted batch's, or every
    admitted batch's in the selected-batch view, and in the whole-version view while the official version holds no
    batch this run did not admit (read by batch ref, ``side_delivery_rows``, without the official projection); None
    when it projects them from the official version's own archive. Rows of the run's whole admission come with the
    summary archived with them (``side_delivery_summary``); one batch of several with None, the kernel summarizing it
    after the read."""
    if batch_ref is not None:
        if batch_ref not in source.batch_refs:
            return None
        rows = [source.side_deliveries("reference", (batch_ref,))[batch_ref]]
    elif source.resource_view == "full_candidate":
        if not source.facts.baseline_batch_refs <= set(source.batch_refs):
            return None
        rows_by_ref = source.side_delivery_rows("reference", source.batch_refs)
        rows = [rows_by_ref[ref] for ref in source.batch_refs]
    else:
        rows = source.completion.delivery("reference")
    whole = frozenset(row["batch_ref"] for row in rows) == frozenset(source.batch_refs)
    return rows, source.side_delivery_summary("reference") if whole else None


#: 原正式版本按版本归档记的延后原因说明它保留的待料工序。
_DEFERRED_MESSAGES = {
    DeferredOperationReason.MATERIAL_NOT_READY.value: "原正式来源因物料未齐套，将这道工序保留为待料暂缓。",
    DeferredOperationReason.MATERIAL_AFTER_WINDOW.value: "原正式来源因物料到齐晚于排产范围，将这道工序保留为待料暂缓。",
}


def _unplanned(labels, status, code, message):
    return {**labels, "row_ref": None, "status": status, "reason": {"code": code, "message": message},
            "occupied_machine_refs": [], "occupied_operator_refs": [], "occupied_segments": []}


def _delivery_risks(source, batch_ref, batch_refs, all_tasks, saved_deliveries):
    """The workspace's reference deliveries and their summary (``_saved_deliveries``): saved rows with their archived
    summary as they are, other saved rows summarized by the kernel (``delivery_summary``), and otherwise the official
    version's own rows of the viewed batch (or of every batch, the version holding one this run did not admit)
    projected with their summary in one frame."""
    if saved_deliveries is not None:
        rows, summary = saved_deliveries
        return rows, delivery_summary(rows) if summary is None else summary
    request = DeliveryRequest()
    if batch_ref is not None:
        indices = admit_official_delivery(request, source.facts, all_tasks, (batch_ref,), admitted_batch_refs=frozenset(),
                                          intervals=source.task_intervals("reference"))
    else:
        indices = admit_official_delivery(request, source.facts, all_tasks, batch_refs,
                                          admitted_batch_refs=frozenset(source.batch_refs),
                                          intervals=source.task_intervals("reference"))
    group = request.summary(indices)
    projected = request.project()
    return projected.rows(indices), projected.summary(group)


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
            unplanned.append(_unplanned(facts.baseline_operation_labels(row), "skipped", "material_deferred",
                                        _DEFERRED_MESSAGES[row["reason"]]))
        else:
            unplanned.append(_unplanned(operation_labels(facts, ref)[0], "unscheduled", "official_operation_unscheduled",
                                        "受理时的正式安排尚未覆盖这道工序。"))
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
    tasks = [dict(row, operation_effort=public_operation_effort(source.preparation.compact("reference", row["operation_ref"])))
             for row in tasks]
    unplanned = [dict(row, operation_effort=public_operation_effort(source.preparation.compact("reference", row["operation_ref"])))
                 for row in unplanned]
    deliveries, summary = _delivery_risks(source, batch_ref, batch_refs, all_tasks, saved_deliveries)
    graph = official_gantt_graph(all_tasks, source.facts, task_intervals=source.task_intervals("reference"))
    gaps = [gap for row in tasks for gap in row["data_gaps"]]
    candidate = {"candidate_ref": source.selected_ref, "run_ref": source.run["run_ref"], "label": source.baseline["label"],
                 "kind": "admission_official", "status": "completed" if summary["incomplete_batch_count"] == 0 else "partial",
                 "task_count": len(all_tasks), "completeness": "complete" if summary["incomplete_batch_count"] == 0 else "partial",
                 "metrics": {}, "data_gaps": gaps}
    return {"candidate": candidate, "reference": source.baseline, "plan_ref": source.baseline["plan_ref"], "scope": source.scope,
            "workspace_scope": {"resource_view": source.resource_view, "batch_refs": batch_refs,
                                "operation_refs": sorted(arranged | operation_refs)},
            "generation": {"run_ref": source.run["run_ref"], "accepted_at": source.run["accepted_at"], "finished_at": source.run["finished_at"],
                           "input": source.capture["input"].settings, "baseline": source.baseline, "algorithm": None,
                           "metadata_basis": "captured_at_run_admission", "execution_basis": "captured_at_run_admission", "data_gaps": gaps},
            "tasks": tasks, "task_count": len(tasks), "candidate_task_count": len(all_tasks), "tasks_complete": True,
            "task_span": task_span(tasks), "candidate_span": task_span(all_tasks),
            "gantt_graph": graph, "unplanned_operations": unplanned, "unplanned_operation_count": len(unplanned),
            "batch_ref": batch_ref, "time_scope": {"range_start": source.scope["range_start"], "range_end": source.scope["range_end"],
                "interval": "half_open_overlap", "time_basis": "factory_local", "unplanned_policy": "included_without_time_interval"},
            "data_gaps": gaps,
            "delivery_risks": {"items": deliveries, "summary": summary, "state": summary["state"], "batch_count": len(deliveries)}}
