"""Copy the explicit complete base."""

from collections import defaultdict
from functools import partial
from typing import Dict

from core.algorithm_contracts.operation_effort import RUNTIME_REQUIREMENT_BASIS
from core.models.target_quantity import target_quantity
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_WINDOW_OPERATIONS
from core.models.workbench_piece_adoption import PieceAdoptionBlocked
from core.models.workbench_plan_reference import WorkbenchPlanReferenceError
from core.models.workbench_run_adoption import CandidateAdoptionBlocked
from core.models.workbench_trial import issue, reject
from core.services.scheduler.run.schedule_input_seed_metadata import MERGED_EXECUTION_GROUP_SOURCE
from core.services.workbench.facts.candidate_archive import require_candidate_scope
from core.services.workbench.facts.candidate_facts import admit_generation_facts, entity_ref_rows
from core.services.workbench.facts.candidate_projection import candidate_completeness
from core.services.workbench.facts.candidate_read_source import read_candidate_source
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.production_capture import official_baseline, resolve_active_scope, scope_at_version
from core.services.workbench.facts.trial_origin import (
    CandidateTrialSource,
    OfficialTrialSource,
    TrialOrigin,
    TrialSource,
    invalid_trial_snapshot,
    load_admission_operation_refs,
)
from core.services.workbench.facts.trial_policy import load_draft_admission
from core.services.workbench.plan.projection import project_plan
from core.services.workbench.plan.read_context import PlanReadContext
from core.shared.local_datetime import row_interval
from core.shared.refs import new_ref
from core.shared.stored_dates import stored_day
from data.repositories.workbench_preflight_facts_repo import WorkbenchActiveScopeRepository
from data.repositories.workbench_trial_repo import WorkbenchTrialRepository

from .effort import slot_operation_types
from .execution_anchors import attach_execution_anchors, resolve_execution_anchors
from .facts import LiveTables, ProductionFactsCapture, live_context, trial_source_state
from .materials import parse_trial_batch_ready_dates
from .piece_scope import trial_piece_scope


def _arrangement(arrangement, refs, interval):
    start_dt, end_dt = interval
    start = start_dt.isoformat()
    result = {
        "start": start,
        "end": start if start_dt == end_dt else end_dt.isoformat(),
    }
    for kind in ("machine", "operator"):
        key = arrangement[kind + "_id"]
        result[kind + "_id"] = key
        result[kind + "_ref"] = refs.get((kind, key)) if key is not None else None
        if key is not None and result[kind + "_ref"] is None:
            reject("identity_missing", "原安排的设备或人员编号缺失。")
    return result


def _row(arrangement, op, batch, refs, *, source_task_ref, source_row_ref, operation_ref, interval):
    current = _arrangement(arrangement, refs, interval)
    return {
        "row_ref": new_ref(),
        "task_ref": new_ref(),
        "operation_ref": operation_ref,
        "source_task_ref": source_task_ref,
        "source_row_ref": source_row_ref,
        "current": current,
        "original": {
            "arrangement": current,
            "operation": op,
            "batch": batch,
            "batch_ref": refs[("batch", op["batch_id"])],
            "predecessor_operation_refs": [],
        },
    }


def _plan(conn, ref, capture):
    try:
        return _plan_capture(conn, ref, capture)
    except WorkbenchPlanReferenceError as exc:
        missing = exc.code == "reference_not_found"
        raise WorkbenchCommandRejected(
            "entity_not_found" if missing else exc.code,
            "所选计划已不存在，请刷新列表后重新选择。" if missing else "计划或安排编号已失效，请刷新列表后重新选择。",
            404 if missing else 409,
        ) from exc


def _official_point_work(raw_row):
    """The point work of an official plan row the plan stored as a point event (``Schedule.is_point_event``)."""
    target_basis, _ = target_quantity(raw_row["piece_id"], raw_row["batch_quantity"])
    return {
        "operation": {
            "id": raw_row["op_id"],
            "piece_id": raw_row["piece_id"],
            "source": raw_row["source"],
            "setup_hours": raw_row["setup_hours"],
            "unit_hours": raw_row["unit_hours"],
        },
        "batch": {"quantity": raw_row["batch_quantity"]},
        "execution": {"target_quantity": raw_row["quantity"], "target_basis": target_basis},
    }


def _candidate_point_work(op, batch, execution):
    """The point work of a zero-length candidate task: the run proved it a point event when it published the
    candidate (``schedule_payload_contract``), so its operation, batch quantity and execution target are taken as
    the run archived them."""
    return {
        "operation": {key: op[key] for key in ("id", "piece_id", "source", "setup_hours", "unit_hours")},
        "batch": {"quantity": batch["quantity"]},
        "execution": {key: execution[key] for key in ("target_quantity", "target_basis")},
    }


def _formal_effort_source(efforts, schedule_rows):
    """The official version's admitted requirement ledger, kept in the trial source as it was saved."""
    types = {
        row["operation_ref"]: {"ref": row["op_type_ref"], "label": row["op_type_label"]}
        for row in schedule_rows
    }
    return {
        "operation_effort": (
            None if efforts is None else {"effort_basis": RUNTIME_REQUIREMENT_BASIS, "items": list(efforts.values())}
        ),
        "operation_types": types,
    }


def _deferred_entry(batch_ref, batch, members):
    return {
        "batch_ref": batch_ref,
        "batch": batch,
        "operations": [{"operation": op, "operation_ref": op_ref} for op, op_ref in members],
    }


def _run_deferred_batches(conn, run_ref, deferred_ids):
    """The deferred operations' batches as the adopted candidate's run archived them."""
    facts = admit_generation_facts(CandidateStore(conn).capture(run_ref))
    batch_ids = {facts.related("BatchOperations", op_id)["batch_id"] for op_id in deferred_ids}
    return {
        batch_id: _deferred_entry(
            facts.entity_ref("batch", batch_id),
            facts.related("Batches", batch_id),
            [
                (facts.tables["BatchOperations"][op_id], facts.operation_refs[op_id])
                for op_id in sorted(facts.operation_ids_by_batch[batch_id])
            ],
        )
        for batch_id in batch_ids
    }


def _draft_deferred_batches(conn, draft_ref, deferred_ids):
    """The deferred operations' batches as the adopted scenario's draft holds its source members."""
    head, rows, source = load_draft_admission(WorkbenchTrialRepository(conn), draft_ref)
    origin = TrialOrigin.saved(head["admission"], rows, source)
    result = {}
    for batch_ref, batch in origin.batches.items():
        operations = origin.operations[batch["batch_id"]]
        if any(op["id"] in deferred_ids for op in operations):
            result[batch["batch_id"]] = _deferred_entry(
                batch_ref, batch, [(op, origin.refs_by_op_id[op["id"]]) for op in operations]
            )
    found = {item["operation"]["id"] for entry in result.values() for item in entry["operations"]}
    if not deferred_ids <= found:
        invalid_trial_snapshot()
    return result


def _whole_deferred_batches(conn, history, deferred_ids):
    """Every batch this version deferred whole, by batch id, as the version's source archive held it: the adopted
    candidate's run, or the adopted scenario's draft. Both archives are kept for good, so a deferred member replaced
    or deleted since keeps its operation and permanent ref.

    A deferred operation of a batch the version arranged is not read from the archive: a batch with rows in any
    version is never deleted or re-synced, and the admission closure reads it. Without a whole-deferred batch no
    archive is read."""
    if not deferred_ids:
        return {}
    whole_ids = deferred_ids - WorkbenchActiveScopeRepository(conn).arranged_batch_operation_ids(
        history["version"], deferred_ids
    )
    if not whole_ids:
        return {}
    if history["source_kind"] == "candidate_adoption":
        return _run_deferred_batches(conn, history["run_ref"], whole_ids)
    return _draft_deferred_batches(conn, history["draft_ref"], whole_ids)


def _plan_capture(conn, ref, capture):
    context = PlanReadContext(conn)
    with context.read_scope():
        entry, _ = context.selected(ref)
        version = entry.version
        documents = context.history_documents(version)
        deferred_batches = _whole_deferred_batches(
            conn, context.history(version), documents.deferred_operation_ids
        )
        # 只读这一版与当前正式版本的活跃闭包；整批待料的批次在这一版里没有排程行，按批次号补进。
        capture.bind_scope(scope_at_version(
            conn, context.repo.latest_version(), extra_versions=(version,), extra_batch_ids=deferred_batches.keys()
        ))
        tables = {
            "BatchOperations": capture.index("BatchOperations", "id"),
            "Batches": capture.index("Batches", "batch_id"),
        }
        refs = entity_ref_rows(capture.table("WorkbenchEntityRefs"))
        schedule_rows = sorted(
            (row for row in capture.table("Schedule") if row["version"] == version),
            key=lambda row: (row["start_us"], row["id"]),
        )
        result = []
        parts = capture.index("Parts", "part_no")
        for raw_row in schedule_rows:
            op = tables["BatchOperations"][raw_row["op_id"]]
            batch = tables["Batches"][raw_row["batch_id"]]
            task_ref = raw_row["task_ref"]
            op_ref = raw_row["operation_ref"]
            interval = row_interval(raw_row)
            result.append(
                _row(
                    raw_row,
                    op,
                    batch,
                    refs,
                    source_task_ref=task_ref,
                    source_row_ref=task_ref,
                    operation_ref=op_ref,
                    interval=interval,
                )
            )
            result[-1]["original"]["part"] = parts[batch["part_no"]]
            result[-1]["original"]["source_basis_kind"] = raw_row["basis_kind"]
            if raw_row["is_point_event"] == 1:
                result[-1]["original"]["point_work"] = _official_point_work(raw_row)
        issues = []
        runtime = _formal_effort_source(documents.operation_effort, schedule_rows)
        slot_types = slot_operation_types(result, refs, capture.index("OpTypes", "op_type_id"))
        suppliers = {
            raw_row["operation_ref"]: {
                "supplier_id": raw_row["supplier_id"],
                "ref": raw_row["supplier_ref"],
                "label": raw_row["supplier_label"],
            }
            for raw_row in schedule_rows
        }
        return (
            result,
            OfficialTrialSource.of({
                "identity": project_plan(entry, ref),
                **runtime,
                "trial_operation_types": slot_types,
                "suppliers": suppliers,
                "material_policy": documents.material_policy,
                "deferred_operation_ids": sorted(documents.deferred_operation_ids),
                # 只有整批待料的批次留来源原样；同批部分待料的批次有排程行，按准入闭包读。
                "deferred_batches": [deferred_batches[batch_id] for batch_id in sorted(deferred_batches)],
            }),
            tables["BatchOperations"],
            issues,
        )


def _date_issues(rows, batch_ready_dates):
    due_invalid: Dict[str, bool] = {}
    issues = []
    for row in rows:
        batch = row["original"]["batch"]
        batch_id = batch["batch_id"]
        if batch_id not in due_invalid:
            due_value = batch["due_date"]
            due_invalid[batch_id] = due_value is not None and (type(due_value) is not str or stored_day(due_value) is None)
        if due_invalid[batch_id]:
            issues.append(
                dict(
                    issue("trial_base_date_invalid", "原批次交期或可开工日期无效；保留原值，不能正式采用。", row["task_ref"]),
                    field="due_date",
                )
            )
        if batch_ready_dates[batch_id].invalid:
            issues.append(
                dict(
                    issue("trial_base_date_invalid", "原批次交期或可开工日期无效；保留原值，不能正式采用。", row["task_ref"]),
                    field="ready_date",
                )
            )
    return issues


def _candidate(conn, ref):
    store = CandidateStore(conn)
    with store.snapshot():
        source = read_candidate_source(store, ref)
        run, candidate, capture, facts = source.run, source.candidate, source.capture, source.facts
        scheduled_op_ids = source.scheduled_op_ids
        result = []
        seed_sources = {trace["op_id"]: trace["seed_source"] for trace in candidate["artifact"]["results"]}
        for item in source.raw_tasks:
            op = source.prepared_tasks[item["row_ref"]]
            batch = facts.related("Batches", op["batch_id"])
            interval = source.task_intervals[item["row_ref"]]
            result.append(
                _row(
                    item,
                    op,
                    batch,
                    facts.entity_refs,
                    source_task_ref=None,
                    source_row_ref=item["row_ref"],
                    operation_ref=item["operation_ref"],
                    interval=interval,
                )
            )
            if interval[0] == interval[1]:
                result[-1]["original"]["point_work"] = _candidate_point_work(
                    op, batch, facts.execution[item["operation_ref"]]
                )
            result[-1]["original"]["part"] = facts.related("Parts", batch["part_no"])
            seed_source = seed_sources[op["id"]]
            result[-1]["original"]["source_basis_kind"] = (
                "execution_seed" if seed_source == "execution_fact"
                else "group_actual_derived" if seed_source == MERGED_EXECUTION_GROUP_SOURCE
                else "planned"
            )
        scope = source.disposition
        completeness = candidate_completeness(
            candidate, scope, scheduled_op_ids=scheduled_op_ids, closed_out_ids=source.closed_out_op_ids
        )
        issues = []
        try:
            require_candidate_scope(
                run,
                candidate,
                scope,
                capture,
                scheduled_op_ids=scheduled_op_ids,
                completeness=completeness,
                closed_out_ids=source.closed_out_op_ids,
            )
        except CandidateAdoptionBlocked:
            issues.append(issue("trial_base_incomplete", "候选方案没有覆盖排产时的全部工序，没排上的工序也照样列出。"))
        display_name = candidate["artifact"]["label"]
        # A candidate's tasks carry their operations' own types: what the run recorded is what each slot holds.
        types = slot_operation_types(result, facts.entity_refs, facts.tables["OpTypes"])
        document = {
            "run_ref": run["run_ref"],
            "candidate_ref": ref,
            "identity": {
                "candidate_ref": ref,
                "kind": "candidate",
                "display_name": display_name,
                "completeness": completeness,
            },
            "dispositions": scope,
            "operation_effort": source.receipt.operation_effort,
            "operation_types": types,
        }
        return (
            result,
            CandidateTrialSource(document, capture, facts, closed_out_op_ids=frozenset(source.closed_out_op_ids)),
            facts.tables["BatchOperations"],
            issues,
        )


def prepare_base(conn, intent, *, ledger):
    key, ref = next(iter(intent["base"].items()))
    # 本事务的试调来源修订只读这一次，现场快照与 live_context 共用。
    source_state = trial_source_state(conn)
    capture = ProductionFactsCapture.under_revisions(conn, source_state)
    rows, source, all_ops, issues = (
        _plan(conn, ref, capture) if key == "plan_ref" else _candidate(conn, ref)
    )
    if not rows:
        reject("trial_base_empty", "基础方案没有真实任务行，未从摘要重造任务。")
    if len(rows) > MAX_WINDOW_OPERATIONS:
        reject("query_too_large", f"完整基础范围超过{MAX_WINDOW_OPERATIONS}条，未按可见范围截断。", 413)
    if isinstance(source, CandidateTrialSource):
        # 建稿、归档（scoped_archive）与回读（stored_trial_scope）读同一份活库批次闭包：所选批次按归档里的业务编号
        # 并入（仍有效的批次就是这个编号），旧批次删除后同码重建时照样读到它；身份、结案成员与采用准入仍按永久编号核对。
        capture.bind_scope(resolve_active_scope(
            conn, extra_batch_ids=[source.facts.batch_id(batch_ref) for batch_ref in source.settings["batch_refs"]]
        ))
    live_tables = LiveTables(capture)
    admission_refs_by_op_id = load_admission_operation_refs(live_tables)
    origin = TrialOrigin(
        {"source": source.document},
        rows,
        tables=live_tables,
        source=source,
        admission_refs_by_op_id=admission_refs_by_op_id,
    )
    batch_ready_dates = parse_trial_batch_ready_dates(rows)
    issues.extend(_date_issues(rows, batch_ready_dates))
    _predecessors(rows, all_ops, origin.refs_by_op_id, issues)
    live = live_context(
        conn,
        origin,
        capture,
        ledger=ledger,
        source_state=source_state,
        baseline=official_baseline(capture),
        facts_unchanged=True,
        live_operation_refs=admission_refs_by_op_id,
    )
    # 建稿当次的结案判定随准入冻结：之后给批次补的工序、改的报工不改写这份草稿的结案成员。
    admission = {
        "input": intent,
        "source": source.document,
        "base_issues": issues,
        "baseline": live["baseline"],
        "execution": live["execution"],
        "closed_out_batch_ids": sorted(live["official_scope"].closed_out_batch_ids & live["trial_batch_ids"]),
    }
    origin.bind_admission(admission)
    lost_closed_ops = origin.source_closed_out_op_ids - origin.closed_out_op_ids
    if lost_closed_ops and not any(item["code"] == "trial_base_incomplete" for item in issues):
        for batch_id in sorted({all_ops[op_id]["batch_id"] for op_id in lost_closed_ops}):
            item = issue("trial_base_incomplete", "候选方案没有覆盖排产时的全部工序，没排上的工序也照样列出。")
            item["batch_id"] = batch_id
            issues.append(item)
    _attach_original_context(rows, origin, live)
    resolved_anchors = resolve_execution_anchors(rows, live)
    attach_execution_anchors(rows, resolved_anchors[0])
    return admission, rows, live, resolved_anchors, batch_ready_dates


def _original_external_judge(source: TrialSource, live):
    """试调基准外协工序的冻结周期记录核对（含合并外协段的供应商），成立返回 ``(已核对的记录行, None)``，
    不成立返回 ``(None, 问题)``。候选基准按它保存的工作关系核对：存档的外协记录结论
    （``GenerationFacts.context_verdicts``）与存档按组建一次的成员索引；正式基准取这次事务排产检查的同一份结论
    （``PreflightChecks.external_context``）。"""
    if isinstance(source, CandidateTrialSource):
        verdicts = source.facts.context_verdicts
        members = verdicts.merged_members(
            source.facts.tables["BatchOperations"].values(),
            {batch_id: row["part_no"] for batch_id, row in source.facts.tables["Batches"].items()},
        )
        return partial(verdicts.supplier_verdict, members)
    return live["preflight_facts"].checks().external_context


def _attach_original_context(rows, origin, live):
    original_execution = origin.source_execution
    judge = _original_external_judge(origin.source, live)
    for row in rows:
        original = row["original"]
        original["execution"] = original_execution[row["operation_ref"]]
        original["external_group"] = None
        op = original["operation"]
        if op["source"] == "external":
            context, problem = judge(op["id"], part_no=original["batch"]["part_no"], sequence=op["seq"],
                                     supplier_id=op["supplier_id"], batch_id=op["batch_id"], piece_id=op["piece_id"])
            if context is None:
                reject("trial_base_incomplete", problem)
            if context["group_id"] is not None:
                original["external_group"] = context


def _predecessors(rows, all_ops, operation_refs, issues):
    if any(row["original"]["operation"]["piece_id"] is not None for row in rows):
        try:
            _, predecessors = trial_piece_scope(rows, all_ops, operation_refs)
        except PieceAdoptionBlocked as exc:
            issues.append(issue(exc.code, str(exc)))
            return
        for row in rows:
            row["original"]["predecessor_operation_refs"] = predecessors[row["original"]["operation"]["id"]]
        return

    previous = _batch_predecessors(rows, all_ops, operation_refs)
    for row in rows:
        key = row["original"]["operation"]["id"]
        if key in previous:
            row["original"]["predecessor_operation_refs"] = [previous[key]]


def _batch_predecessors(rows, all_ops, operation_refs):
    batches = {row["original"]["operation"]["batch_id"] for row in rows}
    chains = defaultdict(list)
    for op in all_ops.values():
        if op["batch_id"] in batches:
            chains[op["batch_id"], op["piece_id"]].append(op)
    previous = {}
    for chain in chains.values():
        ordered = sorted(chain, key=lambda op: op["seq"])
        for left, right in zip(ordered, ordered[1:]):
            previous[right["id"]] = operation_refs[left["id"]]
    return previous
