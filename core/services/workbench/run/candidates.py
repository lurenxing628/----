"""Self-contained permanent candidate catalog and full-scope workspace service."""

from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Tuple

from core.models.content import read_stored_json
from core.models.workbench_run_candidate import RunCandidateReadScope, blocked_reasons, reference, reject
from core.models.workbench_run_effort import public_operation_effort
from core.services.workbench.facts.candidate_effort import candidate_operation_effort_projection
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
    sort_scoped_tasks_and_unplanned,
    validate_candidate_tasks,
)
from core.services.workbench.facts.delay_diagnosis_copy import admit_public_delay_diagnosis
from core.services.workbench.facts.delivery_projection import delivery_summary, empty_delivery_summary
from core.services.workbench.facts.preparation_projection import build_external_group_labels
from core.services.workbench.facts.production_capture import official_version
from core.services.workbench.facts.run_history_projection import scope_input_values
from core.shared.pagination import page_dict
from data.repositories.workbench_run_repo import WorkbenchRunRepository

from .decision_source import DecisionSource
from .workspace_rows import (
    CandidateTaskRow,
    WorkspaceRowInterner,
    WorkspaceUnplannedRow,
    compact_task_span,
)


@dataclass(frozen=True)
class CandidateWorkspaceSource:
    """只读快照内读取的候选工作区专用源数据（通用候选源、已保存批次明细与本轮固定外协组图）。"""

    candidate_source: CandidateReadSource
    saved_batch_details: Mapping[str, Dict[str, Any]]
    external_group_labels: Mapping[Tuple[str, str, Optional[str]], str]


@dataclass(frozen=True)
class CandidateWorkspaceBase:
    """终态候选方案的不可变共享事实底盘（零数据库连接，跨 batch_ref/range/sort/order 共享）。"""

    run_ref: str
    candidate_ref: str
    candidate_dto: Dict[str, Any]
    generation: Dict[str, Any]
    candidate_task_count: int
    candidate_span: Optional[Dict[str, str]]
    admitted_batch_refs: FrozenSet[str]
    all_tasks: Tuple[CandidateTaskRow, ...]
    tasks_by_batch: Mapping[str, Tuple[CandidateTaskRow, ...]]
    all_unplanned: Tuple[WorkspaceUnplannedRow, ...]
    unplanned_by_batch: Mapping[str, Tuple[WorkspaceUnplannedRow, ...]]
    delivery_items_by_batch_ref: Mapping[str, Dict[str, Any]]
    delivery_batch_order: Tuple[str, ...]
    full_delivery_summary: Dict[str, Any]
    resource_business_codes: Mapping[str, str]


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
            data = {
                "run_ref": run["run_ref"],
                "run_state": run["state"],
                "candidates": [item for _, item in filtered[offset : offset + scope.size]],
                "page": page_dict(scope.page, scope.size, total, has_more=offset + scope.size < total),
                "candidate_count": len(rows),
                "catalog_complete": source.finished,
            }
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

    def load_workspace_source(self, candidate_ref: str) -> Tuple[CandidateWorkspaceSource, Dict[str, Any]]:
        """在调用方已持有的只读快照内读取单个候选的完整工作区源数据（不含投影与内核调用）。"""
        saved, candidate = load_saved_candidate(self.store, candidate_ref)
        run_ref = candidate["run_ref"]
        saved_batch_details = {
            batch_ref: read_stored_json(raw, dict)
            for batch_ref, raw in self.store.run_repo.side_batch_details(run_ref, candidate_ref)
        }
        external_group_labels = build_external_group_labels(
            self.store.run_repo.external_group_entries(run_ref, baseline_version=official_version(saved.facts))
        )
        candidate_source = CandidateReadSource.of(
            saved,
            candidate,
            validate_candidate_tasks(self.store, candidate, saved.facts),
        )
        source = CandidateWorkspaceSource(
            candidate_source=candidate_source,
            saved_batch_details=saved_batch_details,
            external_group_labels=external_group_labels,
        )
        candidate_dto = saved_candidate_catalog(self.store, candidate)
        return source, candidate_dto

    def export_workspace(self, scope, *, bind_snapshot):
        """Lightweight candidate export read: bind snapshot first, push single-batch and/or narrow-window filters to SQLite."""
        saved_by_ref: Dict[str, Dict[str, Any]] = {}
        with self.store.snapshot():
            saved, candidate, snapshot = load_scoped_candidate(
                self.store, scope, bind_snapshot=bind_snapshot, continuation=True
            )
            admitted_refs_all = list(saved.capture["input"].settings["batch_refs"])
            admitted_set = frozenset(admitted_refs_all)
            if scope.batch_ref is not None and scope.batch_ref not in admitted_set:
                reject("entity_not_found", "该批次不在候选方案中，请重新选择。", 404)
            if scope.batch_ref is None and scope.window is None:
                loaded_full = CandidateReadSource.of(
                    saved, candidate, validate_candidate_tasks(self.store, candidate, saved.facts)
                )
                tasks, unplanned = sort_scoped_tasks_and_unplanned(loaded_full.tasks, loaded_full.unplanned, scope)
                disposition = loaded_full.disposition
                scheduled_op_ids = loaded_full.scheduled_op_ids
                closed_out_ids = loaded_full.closed_out_op_ids
                raw_batch_refs = (
                    admitted_refs_all + [row["batch_ref"] for row in tasks] + [row["batch_ref"] for row in unplanned]
                )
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
                raw_batch_refs = (
                    ([scope.batch_ref] if scope.batch_ref is not None else [])
                    + [row["batch_ref"] for row in tasks]
                    + [row["batch_ref"] for row in unplanned]
                )
            batch_refs = sorted(set(raw_batch_refs), key=saved.facts.batch_id)
            run_ref = candidate["run_ref"]
            cand_ref = candidate["candidate_ref"]
            if batch_refs:
                raw_map = WorkbenchRunRepository(self.store.conn).side_batch_deliveries_for_refs(
                    run_ref, cand_ref, batch_refs
                )
                for ref, raw in raw_map.items():
                    row = read_stored_json(raw, dict)
                    row["delay_diagnosis"] = admit_public_delay_diagnosis(
                        row,
                        basis="run_admission",
                        carrier="candidate",
                        nav_context={"run_ref": run_ref, "candidate_ref": cand_ref, "batch_ref": ref},
                    )
                    saved_by_ref[ref] = row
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
                "delivery_risks": {"items": [saved_by_ref[ref] for ref in batch_refs]},
                "resource_business_codes": saved.facts.resource_business_codes,
            }
        return data, snapshot


def _delivery_actual_basis(summary: Mapping[str, Any]) -> str:
    has_closed_out = summary["closed_out_batch_count"] > 0
    has_completed_actual = summary["completed_actual_batch_count"] > 0
    if has_closed_out and has_completed_actual:
        return "closed_out_and_completed_batches"
    if has_closed_out:
        return "closed_out_batches"
    if has_completed_actual:
        return "completed_actual_batches"
    return "not_evaluated"


def build_candidate_workspace_base(
    source: CandidateWorkspaceSource,
    *,
    candidate_dto: Dict[str, Any],
) -> Tuple[CandidateWorkspaceBase, Dict[str, Any]]:
    """从关闭的读快照产物构建候选紧凑共享底盘与待编码原始甘特图（含全量甘特关键链与逐批交期）。"""
    cand_source = source.candidate_source
    all_tasks_raw = cand_source.tasks
    all_unplanned_raw = cand_source.unplanned
    facts = cand_source.facts
    intervals = cand_source.task_intervals
    interner = WorkspaceRowInterner()
    if all_tasks_raw or all_unplanned_raw:
        effort = candidate_operation_effort_projection(cand_source, external_group_labels=source.external_group_labels)
        all_tasks: Tuple[CandidateTaskRow, ...] = tuple(
            interner.pack_candidate_task(
                row,
                public_operation_effort(effort[row["operation_ref"]]),
                interval=intervals[row["row_ref"]],
                history_bounds=(
                    tuple((seg.start, seg.end) for seg in facts.execution_history_segments(row["operation_ref"]))
                    if row["source"] == "internal"
                    else ()
                ),
            )
            for row in all_tasks_raw
        )
        all_unplanned: Tuple[WorkspaceUnplannedRow, ...] = tuple(
            interner.pack_unplanned(row, public_operation_effort(effort[row["operation_ref"]]))
            for row in all_unplanned_raw
        )
    else:
        all_tasks = ()
        all_unplanned = ()

    tasks_grouped: Dict[str, List[CandidateTaskRow]] = defaultdict(list)
    for row in all_tasks:
        tasks_grouped[row.batch_ref].append(row)
    tasks_by_batch = {ref: tuple(items) for ref, items in tasks_grouped.items()}

    unplanned_grouped: Dict[str, List[WorkspaceUnplannedRow]] = defaultdict(list)
    for row in all_unplanned:
        unplanned_grouped[row.batch_ref].append(row)
    unplanned_by_batch = {ref: tuple(items) for ref, items in unplanned_grouped.items()}

    candidate_ref = cand_source.candidate["candidate_ref"]
    run_ref = cand_source.run["run_ref"]
    settings = cand_source.capture["input"].settings
    saved_details = source.saved_batch_details
    all_batch_keys = sorted(
        {facts.operation(task["operation_ref"])["batch_id"] for task in all_tasks_raw}
        | {facts.batch_id(ref) for ref in settings["batch_refs"]}
    )
    all_batch_refs = [facts.entity_ref("batch", key) for key in all_batch_keys]
    delivery_items: List[Dict[str, Any]] = []
    for ref in all_batch_refs:
        detail = saved_details[ref]
        item = dict(detail["delivery"])
        item["last_operations"] = list(detail["last_operations"])
        item["delay_diagnosis"] = admit_public_delay_diagnosis(
            item,
            basis="run_admission",
            carrier="candidate",
            nav_context={"run_ref": run_ref, "candidate_ref": candidate_ref, "batch_ref": ref},
        )
        delivery_items.append(item)
    full_delivery_summary = delivery_summary(delivery_items) if delivery_items else empty_delivery_summary()
    delivery_items_by_batch_ref = {item["batch_ref"]: item for item in delivery_items}
    delivery_batch_order = tuple(item["batch_ref"] for item in delivery_items)
    business_fields = business_candidate_fields(cand_source.candidate["artifact"])
    base = CandidateWorkspaceBase(
        run_ref=run_ref,
        candidate_ref=candidate_ref,
        candidate_dto=candidate_dto,
        generation=_generation(cand_source, business_fields=business_fields),
        candidate_task_count=cand_source.candidate["task_count"],
        candidate_span=candidate_interval_span(cand_source.raw_tasks, intervals, facts),
        admitted_batch_refs=frozenset(cand_source.capture["input"].settings["batch_refs"]),
        all_tasks=all_tasks,
        tasks_by_batch=tasks_by_batch,
        all_unplanned=all_unplanned,
        unplanned_by_batch=unplanned_by_batch,
        delivery_items_by_batch_ref=delivery_items_by_batch_ref,
        delivery_batch_order=delivery_batch_order,
        full_delivery_summary=full_delivery_summary,
        resource_business_codes=MappingProxyType(facts.resource_business_codes),
    )
    return base, cand_source.gantt_graph


def project_candidate_workspace_from_base(
    base: CandidateWorkspaceBase,
    scope: RunCandidateReadScope,
) -> Dict[str, Any]:
    """按本次请求 ``(batch_ref, window, sort, order)`` 从紧凑底盘拼装候选工作区（不含 ``gantt_graph``，由出口字节拼入）。"""
    if scope.batch_ref is not None and scope.batch_ref not in base.admitted_batch_refs:
        reject("entity_not_found", "该批次不在候选方案中，请重新选择。", 404)
    tasks = list(base.all_tasks if scope.batch_ref is None else base.tasks_by_batch.get(scope.batch_ref, ()))
    if scope.window is not None:
        start, end = scope.window.start, scope.window.end
        tasks = [row for row in tasks if row.overlaps_window(start, end)]
    unplanned = list(
        base.all_unplanned if scope.batch_ref is None else base.unplanned_by_batch.get(scope.batch_ref, ())
    )

    reverse = scope.order == "desc"
    sort_field = scope.sort
    tasks.sort(key=lambda row: row.sort_key(sort_field), reverse=reverse)
    unplanned.sort(key=WorkspaceUnplannedRow.sequence_order, reverse=reverse)

    if scope.batch_ref is None and scope.range_start is None:
        delivery_items = [deepcopy(base.delivery_items_by_batch_ref[ref]) for ref in base.delivery_batch_order]
        summary = dict(base.full_delivery_summary)
    elif scope.batch_ref is not None:
        delivery_items = [deepcopy(base.delivery_items_by_batch_ref[scope.batch_ref])]
        summary = (
            dict(base.full_delivery_summary)
            if len(base.delivery_batch_order) == 1
            else delivery_summary(delivery_items)
        )
    else:
        selected_refs = {row.batch_ref for row in tasks} | {row.batch_ref for row in unplanned}
        delivery_items = [
            deepcopy(base.delivery_items_by_batch_ref[ref]) for ref in base.delivery_batch_order if ref in selected_refs
        ]
        if not delivery_items:
            summary = empty_delivery_summary()
        elif len(delivery_items) == len(base.delivery_batch_order):
            summary = dict(base.full_delivery_summary)
        else:
            summary = delivery_summary(delivery_items)

    actual_basis = _delivery_actual_basis(summary)
    delivery = {
        "candidate_ref": base.candidate_ref,
        "scope": scope.scope(),
        "state": "available",
        "items": delivery_items,
        "items_complete": True,
        "batch_count": len(delivery_items),
        "issues": [],
        "summary": summary,
        "basis": {
            "kind": "planned_delivery",
            "metadata_basis": "captured_at_run_admission",
            "operation_scope": "captured_batch_operations",
            "completion_scope": "full_candidate",
            "time_basis": "factory_local",
            "due_boundary": "next_day_exclusive",
            "actual_completion": actual_basis,
            "actual_delivery": actual_basis,
            "root_causes": "not_evaluated",
        },
    }
    return {
        "candidate": deepcopy(base.candidate_dto),
        "generation": deepcopy(base.generation),
        "tasks": [row.to_dict() for row in tasks],
        "task_count": len(tasks),
        "tasks_complete": True,
        "candidate_task_count": base.candidate_task_count,
        "candidate_span": None if base.candidate_span is None else dict(base.candidate_span),
        "task_span": compact_task_span(tasks),
        "unplanned_operations": [row.to_dict() for row in unplanned],
        "unplanned_operation_count": len(unplanned),
        "time_scope": {
            "range_start": scope.range_start,
            "range_end": scope.range_end,
            "interval": "half_open_overlap",
            "time_basis": "factory_local",
            "unplanned_policy": "included_without_time_interval",
        },
        "batch_ref": scope.batch_ref,
        "blocked_reasons": blocked_reasons(),
        "delivery_risks": delivery,
        "resource_business_codes": dict(base.resource_business_codes),
    }


def _generation(source, *, business_fields):
    run, settings = source.run, source.capture["input"].settings
    values = {**scope_input_values(settings), "search_depth_tier": settings["search_depth_tier"]}
    return {
        "run_ref": run["run_ref"],
        "accepted_at": run["accepted_at"],
        "finished_at": run["finished_at"],
        "metadata_basis": "captured_at_run_admission",
        "execution_basis": "captured_at_run_admission",
        "input": values,
        "algorithm": algorithm_facts(source.candidate["artifact"], business_fields=business_fields),
        "baseline": baseline_capture(source.facts.baseline, run["accepted_at"]),
    }
