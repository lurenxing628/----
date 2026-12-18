"""Self-contained permanent candidate catalog and full-scope workspace service."""

from core.models.workbench_run_candidate import blocked_reasons, reference, reject
from core.models.workbench_run_effort import public_operation_effort
from core.services.workbench.facts.candidate_delivery import candidate_delivery_risks
from core.services.workbench.facts.candidate_projection import (
    algorithm_facts,
    baseline_capture,
    business_candidate_fields,
    candidate_state_fields,
    scheduled_ids,
)
from core.services.workbench.facts.candidate_read_source import (
    CandidateReadSource,
    candidate_snapshot_identity,
    load_saved_candidate,
    saved_candidate_catalog,
)
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.candidate_tasks import (
    candidate_interval_span,
    scope_export_tasks,
    scope_workspace_tasks,
    task_span,
    validate_candidate_tasks,
)
from core.services.workbench.facts.run_history_projection import scope_input_values
from core.shared.pagination import page_dict

from .decision_source import DecisionSource


def load_scoped_candidate(store, scope, *, bind_snapshot, continuation: bool):
    """候选按范围读一族（工作区、详情、导出、基准对照）的共同读序。续读先按归属标量核票（范围全由请求给定，事实是候选与它的
    运行，受理后不可改），另一读法或另一候选的票不再解码候选工件、回执与运行归档；首读直接读完整候选行，按它记下的运行签票。
    两种读法都经 ``load_saved_candidate`` 准入真实回执。"""
    read_scope, ref = scope.scope(), scope.candidate_ref
    if continuation:
        snapshot = bind_snapshot(read_scope, candidate_snapshot_identity(store.candidate_run(ref), ref))
        saved, candidate = load_saved_candidate(store, ref)
    else:
        saved, candidate = load_saved_candidate(store, ref)
        snapshot = bind_snapshot(read_scope, candidate_snapshot_identity(candidate["run_ref"], ref))
    return saved, candidate, snapshot


class WorkbenchRunCandidateQueryService:
    def __init__(self, conn):
        self.store = CandidateStore(conn)

    def catalog(self, scope, *, bind_snapshot):
        """Return the public DTO and its snapshot; the source identity is independent of page number."""
        with self.store.snapshot():
            run = self.store.run(scope.run_ref)
            snapshot = bind_snapshot(
                scope.scope(),
                {"read_contract_version": 1, "run_ref": run["run_ref"], "run_state": run["state"]},
            )
            source = DecisionSource(self.store, scope.run_ref)
            rows = source.rows
            summaries = [(row["sequence"], source.saved_candidate_catalog(row["candidate_ref"])) for row in rows]
            filtered = [(seq, item) for seq, item in summaries if scope.status in ("all", item["status"])]

            def sort(item):
                seq, dto = item
                value = seq if scope.sort == "sequence" else dto[scope.sort]
                return (value is None, value, seq, dto["candidate_ref"])

            filtered.sort(key=sort, reverse=scope.order == "desc")
            offset = (scope.page - 1) * scope.size
            total = len(filtered)
            data = {"run_ref": run["run_ref"], "run_state": run["state"],
                    "candidates": [item for _, item in filtered[offset:offset + scope.size]],
                    "page": page_dict(scope.page, scope.size, total, has_more=offset + scope.size < total),
                    "candidate_count": len(rows), "catalog_complete": source.finished}
            return data, snapshot

    def identity(self, candidate_ref, *, bind_snapshot, require_scope, continuation: bool):
        """续读先按归属标量核范围，另一读法的票不再校验已保存摘要；首读直接读身份小头。"""
        reference(candidate_ref)
        read_scope = {"kind": "run-candidate-identity", "candidate_ref": candidate_ref}
        with self.store.snapshot():
            if continuation:
                self.store.candidate_run(candidate_ref)
                require_scope(read_scope)
            data = self.store.candidate_identity(candidate_ref)
            return data, bind_snapshot(read_scope, {"read_contract_version": 1, **data})

    def _load_scoped_candidate(self, scope, *, bind_snapshot, continuation: bool):
        saved, candidate, snapshot = load_scoped_candidate(
            self.store, scope, bind_snapshot=bind_snapshot, continuation=continuation
        )
        if scope.batch_ref is not None and scope.batch_ref not in saved.capture["input"].settings["batch_refs"]:
            reject("entity_not_found", "该批次不在候选方案中，请重新选择。", 404)
        return saved, candidate, snapshot

    def workspace(self, scope, *, bind_snapshot, continuation: bool):
        """No UI paging: every persisted task in the exact requested scope is returned. The read snapshot takes out
        everything stored the workspace shows; the projection, the kernel's critical chain included, runs after it
        closes (``_workspace``)."""
        with self.store.snapshot():
            saved, candidate, snapshot = self._load_scoped_candidate(
                scope, bind_snapshot=bind_snapshot, continuation=continuation
            )
            source = CandidateReadSource.of(
                saved, candidate, validate_candidate_tasks(self.store, candidate, saved.facts)
            )
            candidate_dto = saved_candidate_catalog(self.store, candidate)
        return _workspace(source, scope, candidate_dto=candidate_dto), snapshot

    def export_workspace(self, scope, *, bind_snapshot):
        """Lightweight candidate export read: bind snapshot first, push single-batch and/or narrow-window filters to SQLite."""
        with self.store.snapshot():
            saved, candidate, snapshot = self._load_scoped_candidate(
                scope, bind_snapshot=bind_snapshot, continuation=True
            )
            if scope.batch_ref is None and scope.window is None:
                source = CandidateReadSource.of(
                    saved, candidate, validate_candidate_tasks(self.store, candidate, saved.facts)
                )
                tasks, unplanned = scope_workspace_tasks(source, scope)
                disposition = source.disposition
                scheduled_op_ids = source.scheduled_op_ids
                closed_out_ids = source.closed_out_op_ids
            else:
                disposition = saved.disposition
                scheduled_op_ids = scheduled_ids(candidate)
                closed_out_ids = saved.closed_out_op_ids
                tasks, unplanned = scope_export_tasks(
                    self.store,
                    saved,
                    candidate,
                    scope,
                    scheduled_op_ids=scheduled_op_ids,
                    closed_out_ids=closed_out_ids,
                )
            accepted_at = saved.run["accepted_at"]
            data = {
                "candidate": {
                    "candidate_ref": candidate["candidate_ref"],
                    "run_ref": candidate["run_ref"],
                    "label": candidate["artifact"]["label"],
                    **candidate_state_fields(
                        candidate,
                        disposition,
                        scheduled_op_ids=scheduled_op_ids,
                        closed_out_ids=closed_out_ids,
                    ),
                },
                "generation": {"accepted_at": accepted_at},
                "tasks": tasks,
                "task_count": len(tasks),
                "unplanned_operations": unplanned,
                "time_scope": {"range_start": scope.range_start, "range_end": scope.range_end},
            }
            return data, snapshot


def _workspace(source, scope, *, candidate_dto):
    """The candidate workspace projected from a source read in a closed snapshot, with no store at hand."""
    tasks, unplanned = scope_workspace_tasks(source, scope)
    if tasks or unplanned:
        effort = source.operation_effort_projection
        tasks = [dict(row, operation_effort=public_operation_effort(effort[row["operation_ref"]])) for row in tasks]
        unplanned = [dict(row, operation_effort=public_operation_effort(effort[row["operation_ref"]])) for row in unplanned]
    delivery = candidate_delivery_risks(source.candidate, source.facts, source.tasks, scope,
                                        source.capture["input"].settings, tasks, unplanned,
                                        intervals=source.task_intervals,
                                        closed_out_ids=source.closed_out_op_ids,
                                        deferred_reasons=source.material_deferred_reasons)
    business_fields = business_candidate_fields(source.candidate["artifact"])
    return {"candidate": candidate_dto,
            "generation": _generation(source, business_fields=business_fields),
            "tasks": tasks, "task_count": len(tasks),
            "gantt_graph": source.gantt_graph,
            "tasks_complete": True, "candidate_task_count": source.candidate["task_count"],
            "candidate_span": candidate_interval_span(source.raw_tasks, source.task_intervals, source.facts),
            "task_span": task_span(tasks),
            "unplanned_operations": unplanned,
            "unplanned_operation_count": len(unplanned),
            "time_scope": {"range_start": scope.range_start, "range_end": scope.range_end,
                           "interval": "half_open_overlap", "time_basis": "factory_local",
                           "unplanned_policy": "included_without_time_interval"},
            "batch_ref": scope.batch_ref,
            "blocked_reasons": blocked_reasons(), "delivery_risks": delivery}


def _generation(source, *, business_fields):
    run, settings = source.run, source.capture["input"].settings
    values = {**scope_input_values(settings), "search_depth_tier": settings["search_depth_tier"]}
    return {"run_ref": run["run_ref"], "accepted_at": run["accepted_at"], "finished_at": run["finished_at"],
            "metadata_basis": "captured_at_run_admission", "execution_basis": "captured_at_run_admission",
            "input": values, "algorithm": algorithm_facts(source.candidate["artifact"], business_fields=business_fields),
            "baseline": baseline_capture(source.facts.baseline, run["accepted_at"])}
