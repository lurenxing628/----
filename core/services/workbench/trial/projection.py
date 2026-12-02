"""Public saved-origin tasks, real comparison metrics and explicit unknowns."""

import math
from collections import defaultdict
from datetime import datetime

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_trial import ACTIONS, ADOPTION_STALENESS_CODES
from core.services.workbench.facts.delivery_projection import (
    DeliveryBatch,
    DeliveryTask,
    delivery_batch_delta,
    delivery_summary,
    parse_stored_due_date,
    project_delivery_batch,
)
from core.services.workbench.facts.operation_effort_evidence import saved_operation_efforts
from core.services.workbench.facts.plan_closeout import is_valid_completed_execution
from core.services.workbench.facts.trial_origin import CandidateTrialSource, invalid_trial_snapshot
from core.services.workbench.facts.trial_policy import public_source_identity
from core.services.workbench.facts.zero_duration import point_event_dto

from .arrangements import same_arrangement
from .calendar import original_duration, prepare_slot_work
from .capacity import trial_capacity
from .effort import operation_effort_ledger
from .preparation import DraftLabels, apply_changeovers, apply_preparation, preparation_projection, trial_changeovers


def tasks_projection(rows, draft_ref, evaluation, live):
    """``evaluation`` is the check of these rows (``TrialEvaluation``)."""
    by_operation = {row["operation_ref"]: row["task_ref"] for row in rows}
    by_task = _task_issue_index(evaluation.issues)
    row_hours = evaluation.row_hours
    tasks = []
    for row in rows:
        blocked = evaluation.row_blocks[row["row_ref"]]
        task = _task_projection(row, draft_ref, by_operation, by_task, evaluation.trial_intervals,
                                source_task_ref=row["source_task_ref"], source_row_ref=row["source_row_ref"],
                                locked=bool(blocked), execution=live["execution"][row["operation_ref"]],
                                precomputed_hours=row_hours.get(row["row_ref"]))
        reason = task["duration_reason"]
        task["edit_context"] = {"can_change": blocked is None and reason is None,
                                "blocked_reasons": [value for value in (blocked, reason) if value]}
        tasks.append(task)
    return tasks


def scenario_tasks(saved, rows, *, trial_intervals):
    """A saved scenario's public tasks, projected again by the draft's task projection from its bound draft rows
    (``rows`` is ``bind_scenario_rows`` of ``saved["tasks"]``, in the same order). The stored task holds only what
    the save saw live, its execution and lock; the issues are the saved validation's, under the scenario's refs, and
    the lineage names the draft row each task came from."""
    by_operation = {row["operation_ref"]: row["task_ref"] for row in rows}
    by_task = _task_issue_index(saved["validation"]["issues"])
    tasks = []
    for stored, row in zip(saved["tasks"], rows):
        task = _task_projection(row, saved["draft_ref"], by_operation, by_task, trial_intervals,
                                source_task_ref=row["draft_task_ref"], source_row_ref=row["draft_row_ref"],
                                locked=stored["locked"], execution=stored["execution"])
        task["edit_context"] = scenario_edit_context()
        tasks.append(task)
    return tasks


def scenario_edit_context():
    """Every task of a saved scenario is read-only."""
    return {"can_change": False,
            "blocked_reasons": [{"code": "scenario_readonly", "message": "试调方案已保存，只能查看不能改。"}]}


def _task_issue_index(issues):
    by_task = defaultdict(list)
    for item in issues:
        for key in ("task_ref", "related_task_ref"):
            if item.get(key) is not None:
                by_task[item[key]].append(item)
    return by_task


def _task_projection(row, draft_ref, by_operation, by_task, trial_intervals, *, source_task_ref, source_row_ref,
                     locked, execution, precomputed_hours=None):
    """One trial row as a task: everything but its edit context comes from the row, its draft and these facts."""
    original, current = row["original"], row["current"]
    op, batch = original["operation"], original["batch"]
    orig_witness = trial_intervals["original_points_by_row"].get(row["row_ref"])
    if isinstance(precomputed_hours, WorkbenchCommandRejected):
        hours, duration_reason = _unknown_hours(original, precomputed_hours)
    elif precomputed_hours is not None:
        hours, duration_reason = precomputed_hours, None
    else:
        hours, duration_reason = _hours(original, point_proven=orig_witness is not None)
    orig_arr = original["arrangement"]
    if orig_witness is not None:
        orig_at = orig_witness.at.isoformat()
        original_dto = {
            "machine_ref": orig_arr["machine_ref"],
            "operator_ref": orig_arr["operator_ref"],
            "start": orig_at,
            "end": orig_at,
            **point_event_dto(),
        }
    else:
        original_dto = {key: orig_arr[key] for key in ("machine_ref", "operator_ref", "start", "end")}
    task = {"task_ref": row["task_ref"], "row_ref": row["row_ref"], "draft_ref": draft_ref,
        "operation_ref": row["operation_ref"], "source_task_ref": source_task_ref,
        "source_row_ref": source_row_ref, "batch_ref": original["batch_ref"],
        "batch_id": batch["batch_id"], "part_no": batch["part_no"], "part_name": original["part"]["part_name"],
        "process_label": op["op_type_name"], "sequence": op["seq"], "piece_id": op["piece_id"],
        "source": op["source"], "quantity": hours.get("quantity"), "priority": batch["priority"],
        "batch_quantity": _public_value(batch["quantity"]),
        # 不能改的才画成锁定：正式计划里的锁定标记不再起作用，不拿它当依据。
        "due_date": batch["due_date"], "locked": locked,
        **{key: current[key] for key in ("machine_ref", "operator_ref", "start", "end")},
        "original": original_dto,
        "hours": hours, "duration_reason": duration_reason,
        "changed": not same_arrangement(current, orig_arr),
        "predecessor_refs": [by_operation[ref] for ref in original["predecessor_operation_refs"] if ref in by_operation],
        "predecessor_operation_refs": original["predecessor_operation_refs"],
        "execution_at_creation": original["execution"],
        "execution": execution,
        "issues": by_task[row["task_ref"]]}
    _display_fields(task)
    # 原值先由 _display_fields 记下读不出的存储类型（如 BLOB）；交期再与候选、基线、正式参考同一解析，
    # 明确交期、9999-12-31 未指定、缺失和无效分别表达，不从空值猜。
    task["due_date"], _deadline, task["due_state"], task["due_issue"] = parse_stored_due_date(batch["due_date"])
    anchor = original.get("execution_anchor")
    if anchor is not None:
        task["execution_anchor"] = {key: anchor["arrangement"][key] for key in ("machine_ref", "operator_ref", "start", "end")}
        task["execution_anchor"].update(basis=anchor["basis"], message=anchor["message"])
    # Only a zero-length row its point basis proves is a point event; an unproven one stays a plain arrangement.
    witness = trial_intervals["current_points_by_row"].get(row["row_ref"])
    if witness is not None and duration_reason is None:
        task.update(point_event_dto())
    return task


def _unknown_hours(original, exc: WorkbenchCommandRejected):
    op = original["operation"]
    return {"setup_hours": _public_value(op["setup_hours"]), "unit_hours": _public_value(op["unit_hours"]),
            "total_hours": None, "quantity": None, "basis": "unknown"}, {"code": exc.code, "message": str(exc)}


def _hours(original, *, point_proven):
    try:
        _, _, effort = prepare_slot_work(original)
        return original_duration(original, effort=effort, point_proven=point_proven), None
    except WorkbenchCommandRejected as exc:
        return _unknown_hours(original, exc)


def resources_projection(live):
    tables = live["facts"]["tables"]
    refs = live["preflight_facts"].refs
    return {
        "machines": [
            {"ref": refs["machine", row["machine_id"]], "business_code": row["machine_id"],
             "label": row["name"], "status": row["status"]}
            for row in tables["Machines"]
        ],
        "operators": [
            {"ref": refs["operator", row["operator_id"]], "business_code": row["operator_id"],
             "label": row["name"], "status": row["status"]}
            for row in tables["Operators"]
        ],
        "authorizations": [
            {"machine_ref": refs["machine", row["machine_id"]],
             "operator_ref": refs["operator", row["operator_id"]]}
            for row in tables["OperatorMachine"]
        ],
    }


def scenario_resources_snapshot(live, public):
    """The resources a saved scenario keeps: ``public`` (the save's ``resources_projection`` of ``live``) and the
    work type names a new slot shows and its adoption records (``ScenarioLabels``). A supplier is never the save's:
    adoption takes it from the source (``adoption_validation._AdoptionResources``)."""
    refs = live["preflight_facts"].refs
    return {
        **public,
        "op_types": [
            {"ref": refs["op_type", row["op_type_id"]], "name": row["name"]}
            for row in live["facts"]["tables"]["OpTypes"]
        ],
    }


def public_scenario_resources(saved_resources):
    """The saved resources a scenario shows; ``saved_resources`` was read for this request only."""
    return {key: saved_resources[key] for key in ("machines", "operators", "authorizations")}


def _delivery_arrangements(rows, origin, execution, closed_out_ids, *, use_anchor: bool):
    """Each batch's arranged ``(row_ref, op_id, confirmed_finish)`` plus unarranged closed-out ops for one side."""
    by_batch = defaultdict(list)
    arranged_op_ids = set()
    for row in rows:
        original = row["original"]
        op_id = original["operation"]["id"]
        arranged_op_ids.add(op_id)
        snap = execution[row["operation_ref"]]
        if use_anchor:
            anchor = original.get("execution_anchor")
            actual = op_id in closed_out_ids or (
                anchor is not None and anchor["basis"] == "completed_actuals"
            )
        else:
            actual = op_id in closed_out_ids or is_valid_completed_execution(snap)
        confirmed = datetime.fromisoformat(snap["confirmed_finish"]) if actual else None
        by_batch[original["batch"]["batch_id"]].append((row["row_ref"], op_id, confirmed))
    unarranged_closed = defaultdict(list)
    for batch in origin.batches.values():
        batch_id = batch["batch_id"]
        for op in origin.operations[batch_id]:
            op_id = op["id"]
            if op_id in closed_out_ids and op_id not in arranged_op_ids:
                op_ref = origin.refs_by_op_id[op_id]
                confirmed = datetime.fromisoformat(execution[op_ref]["confirmed_finish"])
                unarranged_closed[batch_id].append((None, op_id, confirmed))
    return by_batch, unarranged_closed


def _official_before_arrangements(rows, original_by_row):
    """Official-plan ``before`` side: keep the source version's T0 schedule and seeds it already froze."""
    by_batch = defaultdict(list)
    for row in rows:
        original = row["original"]
        op_id = original["operation"]["id"]
        confirmed = (
            original_by_row[row["row_ref"]][1]
            if original["source_basis_kind"] == "execution_seed"
            else None
        )
        by_batch[original["batch"]["batch_id"]].append((row["row_ref"], op_id, confirmed))
    return by_batch, defaultdict(list)


def _delivery_side(
    batches,
    operations,
    arrangements,
    unarranged_closed,
    deferred,
    blocked_batches=(),
    *,
    intervals,
    closed_out_ids,
):
    result = {}
    for ref, batch in batches.items():
        key = batch["batch_id"]
        op_ids = frozenset(row["id"] for row in operations[key])
        side_closed = op_ids & closed_out_ids
        blocked = ("trial_constraints_blocked",) if None in blocked_batches or key in blocked_batches else ()
        actual_ids = set(side_closed)
        tasks = []
        for row_ref, op_id, confirmed in arrangements[key]:
            if confirmed is not None:
                actual_ids.add(op_id)
                tasks.append(DeliveryTask(op_id, confirmed))
            else:
                tasks.append(DeliveryTask(op_id, intervals[row_ref][1]))
        for _row_ref, op_id, confirmed in unarranged_closed[key]:
            tasks.append(DeliveryTask(op_id, confirmed))
        item = DeliveryBatch(
            batch,
            ref,
            op_ids,
            tuple(tasks),
            False,
            blocked,
            closed_out_operation_ids=side_closed,
            actual_operation_ids=frozenset(actual_ids),
        )
        result[ref] = project_delivery_batch(item, deferred_operation_ids=deferred, scope_issues=())
    return result


def _blocked_delivery_batches(checked, rows):
    """The batches the blockers stop delivering, ``None`` for every batch; rows are indexed only when one names a task."""
    if checked["constraints_status"] != "blocked":
        return set()
    # 原批次交期无效不算阻断交付的约束问题；可开工日期无效照常阻断所在批次（问题恒带 field）。
    blockers = [item for item in checked["issues"] if item["severity"] == "blocker" and item["code"] not in
                ADOPTION_STALENESS_CODES and (item["code"], item.get("field")) != ("trial_base_date_invalid", "due_date")]
    keys = ("task_ref", "related_task_ref")
    batch_of = ({row["task_ref"]: row["original"]["batch"]["batch_id"] for row in rows}
                if any(key in item for item in blockers for key in keys) else {})
    blocked = set()
    for item in blockers:
        blocked.update([batch_of[item[key]] for key in keys if item.get(key) in batch_of] or [item.get("batch_id")])
    return blocked


def _stale_confirmed_delivery_batches(rows, origin, live):
    """草稿读取/编辑/保存时，逐批核实 after 侧依赖确认实绩的批次在当前 live 下是否仍成立。"""
    live_execution = live["execution"]
    admission_execution = origin.admission["execution"]
    closed_out_op_ids = origin.closed_out_op_ids
    confirmed_ops_by_batch = defaultdict(set)
    closed_batches = set()
    for row in rows:
        original = row["original"]
        op_id = original["operation"]["id"]
        anchor = original.get("execution_anchor")
        if op_id in closed_out_op_ids or (anchor is not None and anchor["basis"] == "completed_actuals"):
            confirmed_ops_by_batch[original["batch"]["batch_id"]].add(row["operation_ref"])
    for batch in origin.batches.values():
        batch_id = batch["batch_id"]
        for op in origin.operations[batch_id]:
            if op["id"] in closed_out_op_ids:
                closed_batches.add(batch_id)
                confirmed_ops_by_batch[batch_id].add(origin.refs_by_op_id[op["id"]])
    if not confirmed_ops_by_batch:
        return set()
    stale = set()
    for batch_id, op_refs in confirmed_ops_by_batch.items():
        for op_ref in op_refs:
            live_snap = live_execution[op_ref]
            if (
                not is_valid_completed_execution(live_snap)
                or live_snap["confirmed_finish"] != admission_execution[op_ref]["confirmed_finish"]
            ):
                stale.add(batch_id)
                break
    remaining_closed = closed_batches - stale
    if remaining_closed:
        stale.update(remaining_closed - live["official_scope"].closed_out_batch_ids)
    return stale


def comparison(tasks, checked, rows, origin, *, trial_intervals, stale_batches):
    original_by_row = trial_intervals["original_by_row"]
    current_by_row = trial_intervals["current_by_row"]
    groups = defaultdict(list)
    for task in tasks:
        groups[task["batch_ref"]].append(task)
    batches, operations = origin.batches, origin.operations
    after_closed = origin.closed_out_op_ids
    after_deferred = origin.deferred
    after_arranged, after_unarranged = _delivery_arrangements(
        rows, origin, origin.admission["execution"], after_closed, use_anchor=True
    )
    if isinstance(origin.source, CandidateTrialSource):
        before_closed = origin.source_closed_out_op_ids
        before_deferred = origin.source_deferred
        before_arranged, before_unarranged = _delivery_arrangements(
            rows, origin, origin.source_execution, before_closed, use_anchor=False
        )
    else:
        before_closed = frozenset()
        before_deferred = origin.source_deferred
        before_arranged, before_unarranged = _official_before_arrangements(rows, original_by_row)
    before = _delivery_side(
        batches,
        operations,
        before_arranged,
        before_unarranged,
        before_deferred,
        intervals=original_by_row,
        closed_out_ids=before_closed,
    )
    blocked = _blocked_delivery_batches(checked, rows) | stale_batches
    after = _delivery_side(
        batches,
        operations,
        after_arranged,
        after_unarranged,
        after_deferred,
        blocked,
        intervals=current_by_row,
        closed_out_ids=after_closed,
    )
    deliveries = []
    for batch_ref, batch in batches.items():
        group, previous, current = groups[batch_ref], before[batch_ref], after[batch_ref]
        delta = delivery_batch_delta(previous, current)
        deliveries.append({"batch_ref": batch_ref, "batch_id": batch["batch_id"], "part_name": current["part_label"],
            "quantity": _public_value(batch["quantity"]), "priority": _public_value(batch["priority"]),
            "due_date": current["due_date"], "due_state": current["due_state"], "due_issue": current["due_issue"],
            "due_exclusive": current["delivery_deadline_exclusive"], "baseline_finish": previous["planned_finish"],
            "finish": current["planned_finish"], "partial_baseline_finish": previous["partial_planned_finish"],
            "partial_finish": current["partial_planned_finish"], "completion_state": current["completion_state"],
            "risk": current["risk"], "late_hours": current["delay_hours"], "before": previous, "after": current, **delta,
            "improvement_hours": None if delta["finish_delta_hours"] is None else -delta["finish_delta_hours"],
            "changed": any(row["changed"] for row in group),
            "moved": any(row["machine_ref"] != row["original"]["machine_ref"] for row in group)})
    summary, original_summary = delivery_summary(list(after.values())), delivery_summary(list(before.values()))
    return {"basis": "draft_original", "batches": deliveries, "changed_operations": sum(row["changed"] for row in tasks),
            "moved_operations": sum(row["machine_ref"] != row["original"]["machine_ref"] for row in tasks),
            "late_count": summary["overdue_count"], "total_delay_hours": summary["total_tardiness_hours"],
            "delivery_summary": summary, "before_delivery_summary": original_summary}


def _public_value(value):
    if value is None or type(value) in (str, int, bool):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    return None


def _display_fields(task):
    task["data_gaps"] = []
    for key in ("part_no", "part_name", "process_label", "sequence", "piece_id", "source", "quantity", "priority", "due_date"):
        value = _public_value(task[key])
        if value is None and task[key] is not None:
            task["data_gaps"].append({"field": key, "storage_type": type(task[key]).__name__, "message": "原始内容格式无效，暂无法显示。"})
        task[key] = value


def draft_projection(head, rows, evaluation, live, context_factory, *, scenario_ref):
    """``evaluation`` is the check of ``rows`` (``TrialEvaluation``); every part of the projection reads it."""
    ref, admission = head["draft_ref"], head["admission"]
    checked, trial_intervals = evaluation.validation, evaluation.trial_intervals
    origin = live["origin"]
    if scenario_ref is None:
        # 写入绑定只给还能改的草稿签发；已保存或已放弃的草稿只读，不建写入快照。
        if head["status"] == "editing":
            context = context_factory(ref, ACTIONS, write_snapshot(head, rows, live))
        else:
            context = {"write_token": None, "expires_at": None,
                       "capabilities": {action: False for action in ACTIONS},
                       "blocked_reasons": [{"code": "draft_closed", "message": "该草稿已保存或明确放弃，只能读取原记录。"}]}
        current_evidence = {"kind": "trial", "draft_ref": ref}
    else:
        current_evidence = {"kind": "scenario", "scenario_ref": scenario_ref}
    tasks = tasks_projection(rows, ref, evaluation, live)
    contexts = origin.contexts(rows)
    if scenario_ref is None and head["status"] != "editing":
        for task in tasks:
            task["edit_context"]["can_change"] = False
            task["edit_context"]["blocked_reasons"].extend(context["blocked_reasons"])
    unplanned = unplanned_operations(contexts, evaluation.unarranged_issues)
    before_efforts = saved_operation_efforts(admission["source"]["operation_effort"], on_corrupt=invalid_trial_snapshot)
    closed_out_refs = frozenset(origin.refs_by_op_id[op_id] for op_id in origin.closed_out_op_ids)
    ledger, after_efforts = operation_effort_ledger(
        rows, admission, before_efforts=before_efforts, closed_out_refs=closed_out_refs
    )
    pairs, preparation = preparation_projection(admission, before_efforts, after_efforts,
        current_evidence=current_evidence, contexts=contexts)
    apply_preparation(tasks, unplanned, pairs)
    stale_batches = _stale_confirmed_delivery_batches(rows, origin, live)
    compared = comparison(
        tasks, checked, rows, origin, trial_intervals=trial_intervals, stale_batches=stale_batches
    )
    compared["preparation_common"] = preparation
    if scenario_ref is None:
        apply_changeovers(
            compared,
            trial_changeovers(rows, DraftLabels(origin), trial_intervals=trial_intervals, active_rows=evaluation.active_rows),
        )
    first_start, last_end = trial_intervals["current_bounds"]
    # The head, its admission and the ledger belong to this request, and nothing changes them after this projection.
    result = {"draft_ref": ref, "status": head["status"], "base": admission["input"]["base"],
            "base_identity": public_source_identity(admission["source"]), "scope": admission["input"]["scope"],
            "baseline": {"plan_ref": admission["baseline"]["plan_ref"], "version": admission["baseline"]["version"]},
            "created_at": head["created_at"], "updated_at": head["updated_at"], "tasks": tasks,
            "task_count": len(tasks), "tasks_complete": True, "validation": checked,
            "unplanned_operations": unplanned, "scope_complete": not unplanned,
            "validation_at_last_write": head["validation"],
            "resources": resources_projection(live), "operation_effort": ledger,
            "comparison": compared,
            "capacity": trial_capacity(
                rows,
                origin.calendar_tables,
                source_ref={"kind": "trial_draft", "draft_ref": ref},
                trial_intervals=trial_intervals,
                active_rows=evaluation.active_rows,
            ),
            "time_scope": {"start": first_start.isoformat(), "end": last_end.isoformat(),
                           "time_basis": "factory_local", "selection": "complete_base"}}
    if scenario_ref is None:
        result["write_context"] = context
    else:
        result["scenario_task_count"] = len(tasks)
    return result


def unplanned_operations(contexts, unarranged_issues):
    """The source members still unarranged and not closed out. ``unarranged_issues`` are the same check's problems
    of those members (``TrialEvaluation.unarranged_issues``), so a member deleted or replaced since, or started or
    reported since, says so instead of its old deferral.

    Every row is the member's own context (its operation and batch as the source held them), so both sources give
    one shape, a whole batch deferred included; only a candidate source's dispositions also link predecessors."""
    result = []
    for ref, context in contexts.items():
        if context["arranged"] or context["closed_out"]:
            continue
        op = context["operation"]
        item = {"operation_ref": ref, "batch_ref": context["batch_ref"], "piece_id": op["piece_id"],
                "sequence": op["seq"], "batch_id": context["batch"]["batch_id"], "process_label": op["op_type_name"]}
        if "disposition" in context:
            item["predecessor_refs"] = context["disposition"]["predecessor_refs"]
        found = unarranged_issues.get(ref)
        if found is not None:
            message = (
                "这道工序在基础方案中没有安排，之后已删除或被替换。"
                if found["code"] == "operation_identity_changed"
                else found["message"]
            )
            item["reason"] = {"code": found["code"], "message": message}
        else:
            item["reason"] = {"code": "base_operation_unscheduled", "message":
                "这道工序在基础方案中因待料暂缓安排。" if context["deferred"] else "这道工序在基础方案中没有安排。"}
        result.append(item)
    return result


def write_snapshot(head, rows, live):
    return {"draft_ref": head["draft_ref"], "revision": head["revision"], "status": head["status"],
            "revisions": live["revisions"],
            "rows": [(row["row_ref"], row["current"]) for row in rows]}
