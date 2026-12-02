"""Read the admission's original official timeline for comparison drill-down."""

from core.models.workbench_run_candidate import reject
from core.services.workbench.facts.candidate_tasks import operation_labels, operation_sequence_order, task_span
from core.services.workbench.facts.decision_delivery import project_decision_delivery
from core.services.workbench.facts.delivery_projection import delivery_summary
from core.services.workbench.facts.gantt_graph import candidate_gantt_graph

from .candidate_metrics import scoped_rows
from .decision_session import decision_read
from .decision_source import AdmittedDecisionQuery


def read_reference_workspace(
    conn,
    run_ref,
    *,
    bind_snapshot,
    admitted_query: AdmittedDecisionQuery,
    batch_ref=None,
):
    with decision_read(conn, run_ref, admitted_query=admitted_query) as source:
        if source.baseline["state"] != "available":
            reject("entity_not_found", "这次排产受理时没有正式计划，所选候选仍可查看。", 404)
        snapshot = bind_snapshot({"kind": "run-decision-reference", **source.scope, "batch_ref": batch_ref}, source.state())
        return _reference_workspace(source, batch_ref), snapshot


def _reference_workspace(source, batch_ref):
    full_view = source.resource_view == "full_candidate"
    all_tasks = source.official_details["tasks"] if full_view else source.before_tasks
    batch_refs = sorted(set(source.batch_refs) | {row["batch_ref"] for row in all_tasks}) if full_view else source.batch_refs
    if batch_ref is not None and batch_ref not in batch_refs:
        reject("entity_not_found", "该批次不在这次排产的归档范围，请重新选择。", 404)
    arranged = {row["operation_ref"] for row in all_tasks}
    closed_out = source.closed_out_operation_refs
    unplanned = []
    for ref in source.admitted_operation_refs:
        if ref in arranged or ref in closed_out:
            continue
        labels, _ = operation_labels(source.facts, ref)
        deferred = source.facts.operations[ref] in source.reference_deferred_ids
        unplanned.append(
            {
                **labels,
                "row_ref": None,
                "status": "skipped" if deferred else "unscheduled",
                "reason": {
                    "code": "material_deferred" if deferred else "official_operation_unscheduled",
                    "message": "原正式来源将这道工序保留为待料暂缓。" if deferred else "受理时的正式安排尚未覆盖这道工序。",
                },
                "occupied_machine_refs": [],
                "occupied_operator_refs": [],
                "occupied_segments": [],
            }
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
    tasks = [dict(row, operation_effort=source.preparation.compact("reference", row["operation_ref"])) for row in tasks]
    unplanned = [dict(row, operation_effort=source.preparation.compact("reference", row["operation_ref"])) for row in unplanned]
    if full_view:
        actual_ids = {
            source.facts.operations[t["operation_ref"]]
            for t in all_tasks
            if t["basis_kind"] == "execution_seed"
        }
        deliveries = project_decision_delivery(
            source.facts,
            all_tasks,
            batch_refs,
            deferred_ids=source.reference_deferred_ids,
            intervals=source.task_intervals("reference"),
            actual_ids=actual_ids,
        )
    else:
        deliveries = source.completion.delivery("reference")
    deliveries = [row for row in deliveries if batch_ref is None or row["batch_ref"] == batch_ref]
    summary = delivery_summary(deliveries)
    resource_keys = {
        row["row_ref"]: (
            None if row["machine"] is None else row["machine"]["ref"],
            None if row["operator"] is None else row["operator"]["ref"],
        )
        for row in all_tasks
    }
    graph = candidate_gantt_graph(
        all_tasks,
        source.facts,
        resource_keys,
        scope="admission_official",
        unavailable_reason="正式归档未保存完整的工艺前后关系，暂时无法显示关联线和关键链。",
        task_intervals=source.task_intervals("reference"),
    )
    gaps = [gap for row in tasks for gap in row["data_gaps"]]
    candidate = {"candidate_ref": source.selected_ref, "run_ref": source.run["run_ref"], "label": source.baseline["label"],
                 "kind": "admission_official", "status": "completed" if summary["incomplete_batch_count"] == 0 else "partial",
                 "task_count": len(all_tasks), "completeness": "complete" if summary["incomplete_batch_count"] == 0 else "partial",
                 "metrics": {}, "data_gaps": gaps}
    return {"candidate": candidate, "reference": source.baseline, "plan_ref": source.baseline["plan_ref"], "scope": source.scope,
            "workspace_scope": {"resource_view": source.resource_view, "batch_refs": batch_refs,
                                "operation_refs": sorted({row["operation_ref"] for row in all_tasks} | set(source.admitted_operation_refs))},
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
