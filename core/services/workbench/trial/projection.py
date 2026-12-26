"""Public saved-origin tasks, real comparison metrics and explicit unknowns."""

import math
from collections import defaultdict
from typing import Any, Dict, Mapping, Sequence

from core.models.workbench_action_values import StagedWriteSnapshot
from core.models.workbench_run_effort import days_or_none, hours_or_none, public_effort_ledger
from core.models.workbench_trial import ACTIONS, draft_head_snapshot, draft_write_snapshot, same_baseline_version
from core.services.workbench.facts.delivery_projection import delivery_summaries
from core.services.workbench.facts.trial_origin import (
    BATCH_WITHDRAWN,
    IDENTITY_CHANGED,
)
from core.services.workbench.facts.trial_policy import public_source_identity, root_base
from core.services.workbench.facts.zero_duration import point_event_dto
from core.services.workbench.run.schedule_row_constraints import COMPLETED_ACTUAL

from .arrangements import TrialLabels, is_new_slot, trial_row_change
from .capacity import trial_capacity
from .delivery import current_delivery, delivery_sides
from .effort import WorkRejection, operation_effort_ledger, public_duration, slot_hours_result
from .impacts import (
    build_trial_impacts,
    impact_color_summary,
    project_trial_impact_row,
    trial_operation_summaries,
)
from .occupancy import admission_actuals, closed_out_actuals
from .preparation import (
    apply_changeovers,
    apply_preparation,
    effective_closed_out_unarranged_refs,
    preparation_projection,
    trial_changeovers,
)
from .protection import member_left_issue


def _op_type_ref(origin, op_ref):
    slot_types = origin.source.slot_operation_types
    return (slot_types[op_ref] if op_ref in slot_types else origin.source.document["operation_types"][op_ref])["ref"]


def _baseline_freshness(admission_baseline: Mapping[str, Any], live_baseline: Mapping[str, Any]) -> Dict[str, Any]:
    current = same_baseline_version(admission_baseline, live_baseline)
    return {
        "current": current,
        "baseline": {"plan_ref": admission_baseline["plan_ref"], "version": admission_baseline["version"]},
        "current_official": {"plan_ref": live_baseline["plan_ref"], "version": live_baseline["version"]},
        "message": None if current else "建草稿时的正式计划已更新。",
    }


def tasks_projection(
    rows,
    draft_ref,
    evaluation,
    live,
    *,
    row_changes,
    after_efforts,
    closed_reasons,
    labels: TrialLabels,
    resource_codes: Mapping[str, str],
):
    """A draft's tasks: ``evaluation`` is the check of these rows (``TrialEvaluation``); every task also says why the
    draft takes no edit (``closed_reasons``: its ``draft_closed`` once discarded), after the task's own reasons.
    ``row_changes`` are the rows' changes the batch impacts counted (``trial_operation_summaries``), by row ref;
    ``labels`` name each side's slots and segments (``TrialLabels``)."""
    by_operation = {row["operation_ref"]: row["task_ref"] for row in rows}
    by_task = _task_issue_index(evaluation.issues)
    origin = live["origin"]
    delivery_batches = origin.delivery_batches
    trial_rows = evaluation.trial_intervals.rows
    tasks = []
    for row in rows:
        op_ref = row["operation_ref"]
        blocked = evaluation.row_blocks[row["row_ref"]]
        settled = trial_rows[op_ref]
        hours_result = slot_hours_result(
            row,
            execution=settled.execution,
            effort_item=after_efforts.get(op_ref),
            point_proven=settled.original.witness is not None or settled.current.witness is not None,
            is_effective=op_ref in evaluation.effective_refs,
            prepared_slot_work=evaluation.prepared_slot_work,
        )
        task = _task_projection(
            row,
            settled,
            draft_ref,
            by_operation,
            by_task,
            source_task_ref=row["source_task_ref"],
            source_row_ref=row["source_row_ref"],
            op_type_ref=_op_type_ref(origin, op_ref),
            locked=bool(blocked),
            due_batch=delivery_batches[row["original"]["batch_ref"]],
            due=origin.delivery_dues[row["original"]["batch_ref"]],
            change=row_changes[row["row_ref"]],
            hours_result=hours_result,
            labels=labels,
            resource_codes=resource_codes,
        )
        reasons = [value for value in (blocked, task["duration_reason"]) if value] + closed_reasons
        paused = evaluation.paused_remainders.get(op_ref)
        task["edit_context"] = {
            "can_change": not reasons,
            "blocked_reasons": reasons,
            "pause_constraint": (
                None
                if paused is None
                else {
                    "paused_at": paused.paused_at,
                    "reason": paused.reason,
                    "pause_release_at": paused.pause_release_at.isoformat(),
                    "slot_quantity": paused.slot_quantity,
                }
            ),
        }
        tasks.append(task)
    return tasks


def scenario_tasks(
    saved,
    rows,
    origin,
    *,
    trial_intervals,
    active_refs,
    effective_refs,
    saved_efforts,
    labels,
    resource_codes: Mapping[str, str],
):
    """A saved scenario's public tasks, projected again by the draft's task projection from its rows
    (``rows`` in the same order as ``saved["tasks"]``; ``active_refs`` and
    ``effective_refs`` the operation refs of the rows and the members still effective when it was saved,
    ``saved_effective_members``; ``saved_efforts`` the scenario's already-admitted operation effort ledger)."""
    by_operation = {row["operation_ref"]: row["task_ref"] for row in rows}
    by_task = _task_issue_index(saved["validation"]["issues"])
    left = left_reasons(rows, origin, active_refs)
    participating = origin.participating_refs & effective_refs
    tasks = []
    for stored, row in zip(saved["tasks"], rows):
        op_ref = row["operation_ref"]
        settled = trial_intervals.rows[op_ref]
        hours_result = slot_hours_result(
            row,
            execution=settled.execution,
            effort_item=saved_efforts.get(op_ref),
            point_proven=settled.original.witness is not None or settled.current.witness is not None,
            is_effective=op_ref in effective_refs,
            prepared_slot_work=None,
        )
        task = _task_projection(
            row,
            settled,
            saved["draft_ref"],
            by_operation,
            by_task,
            source_task_ref=row["draft_task_ref"],
            source_row_ref=row["draft_row_ref"],
            op_type_ref=_op_type_ref(origin, op_ref),
            locked=stored["locked"],
            due_batch=origin.delivery_batches[row["original"]["batch_ref"]],
            due=origin.delivery_dues[row["original"]["batch_ref"]],
            change=trial_row_change(row, settled, participating, origin=origin),
            hours_result=hours_result,
            labels=labels,
            resource_codes=resource_codes,
        )
        task["edit_context"] = scenario_edit_context(row["task_ref"], left[row["row_ref"]])
        tasks.append(task)
    return tasks


def left_reasons(rows, origin, active_refs):
    """By row ref, why each of ``rows`` holds no current work, or None for a row still effective at one check (its
    operation ref in ``active_refs``, ``TrialEvaluation.active_refs``; a trial holds one row per operation): out of the
    trial since the draft was created (``TrialOrigin.exit_reasons``), or its operation deleted or replaced since."""
    return {
        row["row_ref"]: (
            None
            if row["operation_ref"] in active_refs
            else origin.exit_reasons.get(row["operation_ref"], IDENTITY_CHANGED)
        )
        for row in rows
    }


def scenario_edit_context(task_ref, left):
    """A saved scenario's task ``task_ref`` is read-only; one holding no current work keeps saying why (``left``, its
    ``left_reasons`` code, None for an effective one)."""
    reasons = [] if left is None else [member_left_issue(left, task_ref)]
    reasons.append({"code": "scenario_readonly", "message": "试调方案已保存，只能查看不能改。"})
    return {"can_change": False, "blocked_reasons": reasons}


# 对称二元冲突（设备重叠、人员重叠、合并外协组拆分）归属两端任务抽屉；
# 有向冲突（predecessor_inactive、precedence_violation）只归属违规的后序任务，不挂到无辜前序抽屉上。
_SYMMETRIC_BINARY_ISSUE_CODES = frozenset(
    {
        "machine_overlap",
        "operator_overlap",
        "external_group_split",
    }
)


def _task_issue_index(issues):
    by_task = defaultdict(list)
    for item in issues:
        task_ref = item.get("task_ref")
        if task_ref is not None:
            by_task[task_ref].append(item)
        related_ref = item.get("related_task_ref")
        if related_ref is not None and related_ref != task_ref and item["code"] in _SYMMETRIC_BINARY_ISSUE_CODES:
            by_task[related_ref].append(item)
    return by_task


def _task_projection(
    row,
    settled,
    draft_ref,
    by_operation,
    by_task,
    *,
    source_task_ref,
    source_row_ref,
    op_type_ref,
    locked,
    due_batch,
    due,
    change,
    hours_result,
    labels,
    resource_codes: Mapping[str, str],
):
    """One trial row as a task: everything but its edit context comes from the row, its settled facts (``settled``,
    ``TrialRowFacts``: both sides' witnesses, its timepoint execution, its selected current arrangement and the current
    side's occupied segments), its draft and these facts; its priority from the head its batch shows (``due_batch``,
    ``TrialOrigin.delivery_batches``) and its due date as that head's due parsed once (``due``,
    ``TrialOrigin.delivery_dues``), as the batch's impact bill shows them. Its change (``change``,
    ``TrialOperationChange``) is the one its batch's impacts count; a closed-out row keeps its arrangement as
    background, and a row out of the trial's effective scope shows its pre-replay base. Its original side names what
    its source published (an external row's supplier too) and carries that side's arrangement ref (``row["source_row_ref"]``, the one the
    original side's changeover and overlap events name); its current slot names what holds it (``labels``)."""
    original, current = row["original"], settled.arrangement
    op, batch = original["operation"], original["batch"]
    orig_witness, witness = settled.original.witness, settled.current.witness
    if isinstance(hours_result, WorkRejection):
        hours, duration_reason = _unknown_hours(original, hours_result)
    else:
        hours, duration_reason = public_duration(hours_result), None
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
    original_dto.update(
        row_ref=row["source_row_ref"],
        occupancy=_occupancy(settled.original),
        **{
            kind + "_code": None if orig_arr[kind + "_ref"] is None else resource_codes[orig_arr[kind + "_ref"]]
            for kind in ("machine", "operator")
        },
        **{
            kind + "_label": labels.original_resource(row, kind, orig_arr[kind + "_ref"], actual_index=None).label
            for kind in ("machine", "operator")
        },
    )
    new_slot = is_new_slot(current)
    task = {
        "task_ref": row["task_ref"],
        "row_ref": row["row_ref"],
        "draft_ref": draft_ref,
        "operation_ref": row["operation_ref"],
        "source_task_ref": source_task_ref,
        "source_row_ref": source_row_ref,
        "batch_ref": original["batch_ref"],
        "batch_id": batch["batch_id"],
        "part_no": batch["part_no"],
        "part_name": original["part"]["part_name"],
        "op_type_ref": op_type_ref,
        "process_label": op["op_type_name"],
        "sequence": op["seq"],
        "piece_id": op["piece_id"],
        "source": op["source"],
        "quantity": original["quantity"],
        "priority": due_batch["priority"],
        "batch_quantity": _public_value(original["batch_quantity"]),
        # 不能改的才画成锁定：正式计划里的锁定标记不再起作用，不拿它当依据。
        "due_date": due_batch["due_date"],
        "locked": locked,
        **{key: current[key] for key in ("machine_ref", "operator_ref", "start", "end")},
        **{
            kind + "_code": None if current[kind + "_ref"] is None else resource_codes[current[kind + "_ref"]]
            for kind in ("machine", "operator")
        },
        **{
            kind + "_label": labels.current_resource(kind, current[kind + "_ref"], new_slot=new_slot).label
            for kind in ("machine", "operator")
        },
        "occupancy": _occupancy(settled.current),
        "original": original_dto,
        "hours": hours,
        "duration_reason": duration_reason,
        "changed": change.changed,
        "change_kind": change.change_kind,
        "machine_change_pending": change.machine_change_pending,
        "predecessor_refs": [
            by_operation[ref] for ref in original["predecessor_operation_refs"] if ref in by_operation
        ],
        "predecessor_operation_refs": original["predecessor_operation_refs"],
        "execution_at_creation": original["execution"],
        "execution": settled.execution,
        "issues": by_task[row["task_ref"]],
    }
    _display_fields(task)
    # 原值先由 _display_fields 记下读不出的存储类型（如 BLOB）；交期再取批次头一次解析的结果（与候选、基线、正式参考
    # 同一解析），明确交期、9999-12-31 未指定、缺失和无效分别表达，不从空值猜。
    task["due_date"], _deadline, task["due_state"], task["due_issue"] = due
    anchor = original.get("execution_anchor")
    if anchor is not None:
        task["execution_anchor"] = {
            key: anchor["arrangement"][key] for key in ("machine_ref", "operator_ref", "start", "end")
        }
        task["execution_anchor"].update(basis=anchor["basis"], message=anchor["message"])
    if op["source"] == "external":
        supplier, orig_supplier = labels.supplier(row), labels.original_supplier(row)
        task["supplier_ref"] = supplier.ref
        task["supplier_label"] = supplier.label
        original_dto.update(supplier_ref=orig_supplier.ref, supplier_label=orig_supplier.label)
        ext_group = original["external_group"]
        if ext_group is not None:
            task["external_group"] = {
                "group_ref": ext_group["group_ref"],
                "merge_mode": ext_group["merge_mode"],
                "total_days": days_or_none(ext_group["total_us"]),
            }
    # Only a current side its check settled as a proven point event shows as one (``TrialSide.witness``); an unproven
    # zero-length row, or a completed anchor whose reports no longer are that zero-length completion, stays a plain
    # arrangement. ``duration_reason`` only says why the hours are unknown.
    if witness is not None:
        task.update(point_event_dto())
    return task


def _occupancy(side):
    """One side's occupied segments (``TrialSide.history_segments`` as ``actual`` and ``segments`` as ``actual`` on a
    completed anchor else ``planned``, the one segment fact resources, capacity and changeovers read), sorted stably
    by ``(start, end)``; external work and pure point events without positive actual reports occupy none."""
    seg_role = "actual" if side.role == COMPLETED_ACTUAL else "planned"
    tagged = [(start, end, machine, operator, "actual") for start, end, machine, operator in side.history_segments] + [
        (start, end, machine, operator, seg_role) for start, end, machine, operator in side.segments
    ]
    tagged.sort(key=lambda seg: seg[:2])
    return [
        {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "machine_ref": machine,
            "operator_ref": operator,
            "role": role,
        }
        for start, end, machine, operator, role in tagged
    ]


def _unknown_hours(original, rejection: WorkRejection):
    op = original["operation"]
    hours = {
        "setup_hours": hours_or_none(op["setup_us"]),
        "unit_hours": hours_or_none(op["unit_us"]),
        "total_hours": None,
        "quantity": None,
        "basis": "unknown",
    }
    return hours, {"code": rejection.code, "message": rejection.message}


def resources_projection(live, *, option_rows):
    capture = live["capture"]
    refs = live["preflight_facts"].refs
    result: Dict[str, Any] = {
        "machines": [
            {
                "ref": refs["machine", row["machine_id"]],
                "business_code": row["machine_id"],
                "label": row["name"],
                "status": row["status"],
            }
            for row in capture.table("Machines")
        ],
        "operators": [
            {
                "ref": refs["operator", row["operator_id"]],
                "business_code": row["operator_id"],
                "label": row["name"],
                "status": row["status"],
                "max_concurrent_machines": row["max_concurrent_machines"],
            }
            for row in capture.table("Operators")
        ],
        "authorizations": [
            {"machine_ref": refs["machine", row["machine_id"]], "operator_ref": refs["operator", row["operator_id"]]}
            for row in capture.table("OperatorMachine")
        ],
    }
    if option_rows is None:
        return result
    origin = live["origin"]
    slot_types = origin.source.slot_operation_types
    op_types = {}
    for row in option_rows:
        op_ref = row["operation_ref"]
        op = row["original"]["operation"]
        if op_ref not in origin.participating_refs or op["source"] != "internal":
            continue
        # 没有工种的工序，工种编号与工种永久编号同为空（``operation_type_identity``），只判后者。
        op_type_ref = slot_types[op_ref]["ref"]
        if op_type_ref is not None and op_type_ref not in op_types:
            op_types[op_type_ref] = op["op_type_id"]
    checks = live["preflight_facts"].checks()
    machines_by_op_type = {}
    operators_by_op_type_machine = {}
    for op_type_ref, op_type_id in op_types.items():
        eligible = checks.eligible_machines(op_type_id)
        machines_by_op_type[op_type_ref] = [refs[("machine", m_id)] for m_id in eligible]
        operators_by_op_type_machine[op_type_ref] = {
            refs[("machine", m_id)]: [
                refs[("operator", o_id)]
                for o_id in checks.authorized_operators_for_machine(m_id)
                if checks.operator_fits_authorized_machine(op_type_id, o_id)
            ]
            for m_id in eligible
        }
    result["machines_by_op_type"] = machines_by_op_type
    result["operators_by_op_type_machine"] = operators_by_op_type_machine
    return result


def scenario_resources_snapshot(live, public):
    """The resources a save locks to name its new slots by (``TrialLabels``): ``public`` (that read's
    ``resources_projection`` of ``live``) and its work type names, the same names a draft read takes from the live
    capture (``TrialLabels.live``). A save keeps it and its adoption records it. A supplier is never the save's:
    adoption takes it from the source."""
    refs = live["preflight_facts"].refs
    return {
        **public,
        "op_types": [
            {"ref": refs["op_type", row["op_type_id"]], "name": row["name"]} for row in live["capture"].table("OpTypes")
        ],
    }


def public_scenario_resources(saved_resources):
    """The saved resources a scenario shows; ``saved_resources`` was read for this request only."""
    return {key: saved_resources[key] for key in ("machines", "operators", "authorizations")}


def comparison(evaluation, rows, origin, *, live, labels: TrialLabels, closed_out_unarranged_refs, op_summaries_by_ref):
    """The delivery comparison totals and batch-level impacts of every source batch (``TrialOrigin.delivery_batches``):
    the source side over all of them, the current side's totals over the batches still worked at this check
    (``current_delivery``). Each side's delivery is ``delivery_sides``'s."""
    delivery = delivery_sides(
        rows,
        origin,
        evaluation=evaluation,
        live=live,
        labels=labels,
        closed_out_unarranged_refs=closed_out_unarranged_refs,
    )
    classified_impacts = build_trial_impacts(op_summaries_by_ref, delivery, origin)
    return _comparison(delivery.before_summary, delivery.after_summary, classified_impacts), classified_impacts


def comparison_from_impacts(persisted_impacts: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """The comparison rebuilt from persisted ``WorkbenchPlanImpacts`` rows, both sides summarized over the delivery
    rows they saved (``delivery_summaries``)."""
    before, after = delivery_summaries(
        [row["details"]["before"] for row in persisted_impacts],
        [row["details"]["after"] for row in persisted_impacts if row["details"]["after"] is not None],
    )
    return _comparison(before, after, persisted_impacts)


def _comparison(before_summary, after_summary, impacts: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """The delivery & edit-count comparison of a trial's impacts, each side's delivery summarized."""
    return {
        "basis": "draft_original",
        **current_delivery(after_summary),
        "before_delivery_summary": before_summary,
        "changed_operations": sum(row["details"]["op_changed"] for row in impacts),
        "moved_operations": sum(row["machine_change_count"] for row in impacts),
    }


def _public_value(value):
    if value is None or type(value) in (str, int, bool):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    return None


def _display_fields(task):
    task["data_gaps"] = []
    for key in (
        "part_no",
        "part_name",
        "process_label",
        "sequence",
        "piece_id",
        "source",
        "quantity",
        "priority",
        "due_date",
    ):
        value = _public_value(task[key])
        if value is None and task[key] is not None:
            task["data_gaps"].append(
                {"field": key, "storage_type": type(task[key]).__name__, "message": "原始内容格式无效，暂无法显示。"}
            )
        task[key] = value


def draft_projection(head, rows, evaluation, live, context_factory, *, resource_codes: Mapping[str, str]):
    """A draft read's full view. ``evaluation`` is the check of ``rows`` (``TrialEvaluation``); every part of the
    projection reads it. The current side's capacity counts the completed actuals of the closed-out members without a
    trial row (``occupancy.closed_out_actuals``). Its changeovers count the completed work its effective rows do not
    hold (``occupancy.admission_actuals``), reading the admission's actual segments parsed once
    (``TrialOrigin.admission_actual_segments``). Its tasks and changeovers are named by one reading of this read's
    live capture (``TrialLabels.live``), the capture a save locks its resources from (``scenario_resources_snapshot``)."""
    ref, admission = head["draft_ref"], head["admission"]
    checked, trial_intervals = evaluation.validation, evaluation.trial_intervals
    origin = live["origin"]
    # 已放弃的草稿只读：写入上下文与每道任务（排在任务自身原因之后）同说这一条；写入绑定只给还能改的草稿签发，
    # 已放弃的草稿不建写入快照。
    closed = (
        [] if head["status"] == "editing" else [{"code": "draft_closed", "message": "该草稿已放弃，只能查看不能修改。"}]
    )
    if not closed:
        context = context_factory(
            ref,
            ACTIONS,
            StagedWriteSnapshot(
                head_snapshot=draft_head_snapshot(head),
                full_snapshot=draft_write_snapshot(
                    head,
                    baseline_ref=live["baseline"]["plan_ref"],
                    baseline_version=live["baseline"]["version"],
                ),
            ),
        )
    else:
        context = {
            "write_token": None,
            "expires_at": None,
            "capabilities": {action: False for action in ACTIONS},
            "blocked_reasons": closed,
        }
    contexts = origin.contexts(rows)
    closed_out_unarranged = effective_closed_out_unarranged_refs(contexts, evaluation.effective_refs, live["execution"])
    op_summaries_by_ref, row_changes = trial_operation_summaries(
        rows,
        participating_refs=origin.participating_refs,
        contexts=contexts,
        effective_refs=evaluation.effective_refs,
        closed_out_unarranged_refs=closed_out_unarranged,
        trial_rows=trial_intervals.rows,
        origin=origin,
    )
    unplanned = unplanned_operations(
        contexts, evaluation.unarranged_issues, closed_out_unarranged_refs=closed_out_unarranged
    )
    before_efforts = origin.before_efforts
    ledger = operation_effort_ledger(
        rows,
        admission,
        trial_rows=trial_intervals.rows,
        before_efforts=before_efforts,
        unarranged_refs=origin.unarranged,
        effective_refs=evaluation.effective_refs,
        dispositions=evaluation.dispositions,
        live_execution=live["execution"],
        prepared_slot_work=evaluation.prepared_slot_work,
    )
    after_efforts = {item["operation_ref"]: item for item in ledger["items"]} if ledger else {}
    # 任务与换型同用这一个取名器：新排槽按本次读到的现场资源取名，真新槽取名时才按引用读（保存锁定的快照取自同一份
    # 现场，``scenario_resources_snapshot``）。
    labels = TrialLabels.live(origin, live["capture"])
    tasks = tasks_projection(
        rows,
        ref,
        evaluation,
        live,
        row_changes=row_changes,
        after_efforts=after_efforts,
        closed_reasons=closed,
        labels=labels,
        resource_codes=resource_codes,
    )
    pairs, preparation = preparation_projection(
        admission,
        before_efforts,
        after_efforts,
        current_execution=live["execution"],
        current_evidence={"kind": "trial", "draft_ref": ref},
        contexts=contexts,
        effective_refs=evaluation.effective_refs,
        exit_reasons=origin.exit_reasons,
        closed_out_unarranged_refs=closed_out_unarranged,
        trial_rows=trial_intervals.rows,
    )
    apply_preparation(tasks, unplanned, pairs)
    compared, classified_impacts = comparison(
        evaluation,
        rows,
        origin,
        live=live,
        labels=labels,
        closed_out_unarranged_refs=closed_out_unarranged,
        op_summaries_by_ref=op_summaries_by_ref,
    )
    compared["preparation_common"] = preparation
    # 编辑池只为能改的行（``edit_context.can_change``）枚举。
    resources = resources_projection(
        live,
        option_rows=None if closed else [row for row, task in zip(rows, tasks) if task["edit_context"]["can_change"]],
    )
    apply_changeovers(
        compared,
        trial_changeovers(
            rows,
            labels,
            arranged_refs=origin.arranged_refs,
            trial_intervals=trial_intervals,
            active_rows=evaluation.active_rows,
            active_refs=evaluation.active_refs,
            actuals=admission_actuals(origin, evaluation.active_refs),
        ),
        resource_codes=resource_codes,
    )
    capacity = trial_capacity(
        origin.calendar_tables,
        source_ref={"kind": "trial_draft", "draft_ref": ref},
        trial_intervals=trial_intervals,
        active_rows=evaluation.active_rows,
        closed_out=closed_out_actuals(origin),
    )
    root = root_base(admission)
    trial_nav_ctx: Dict[str, Any] = {"plan_ref": root["plan_ref"]} if "plan_ref" in root else {}
    # The head, its admission and the ledger belong to this request, and nothing changes them after this projection.
    result = {
        "draft_ref": ref,
        "status": head["status"],
        "base": admission["input"]["base"],
        "base_identity": public_source_identity(admission["source"]),
        "derivation": admission["derivation"],
        "scope": admission["input"]["scope"],
        "baseline": {"plan_ref": admission["baseline"]["plan_ref"], "version": admission["baseline"]["version"]},
        "created_at": head["created_at"],
        "updated_at": head["updated_at"],
        "tasks": tasks,
        "task_count": len(tasks),
        "tasks_complete": True,
        "validation": checked,
        "unplanned_operations": unplanned,
        "scope_complete": not unplanned,
        "validation_at_last_write": head["validation"],
        "resources": resources,
        "operation_effort": public_effort_ledger(ledger),
        "comparison": compared,
        "impacts": [
            project_trial_impact_row(
                item,
                nav_context=trial_nav_ctx,
                basis="trial_live",
            )
            for item in classified_impacts
        ],
        "impact_summary": impact_color_summary(classified_impacts),
        "capacity": capacity,
        "time_scope": {
            "start": capacity["start"],
            "end": capacity["end"],
            "time_basis": "factory_local",
            "selection": "complete_base",
        },
        "name": head["name"],
        "revision": head["revision"],
        "write_context": context,
        "baseline_freshness": _baseline_freshness(admission["baseline"], live["baseline"]),
    }
    return result


#: 没有安排、建稿前已退出本次试调或之后已删除的来源成员在未安排清单里的说明，按原因码。
_UNPLANNED_EXIT_MESSAGES = {
    IDENTITY_CHANGED: "这道工序在来源计划中没有安排，之后已删除或被替换。",
    BATCH_WITHDRAWN: "这道工序在来源计划中没有安排，所在批次已在当前正式计划撤出，不参与本次试调。",
}


def unplanned_operations(contexts, unarranged_issues, *, closed_out_unarranged_refs):
    """Unarranged source members except effective closed-out ones still complete at this timepoint
    (``closed_out_unarranged_refs``). Voided or deleted/replaced closed-out unarranged members enter this list so
    ``scope_complete`` reflects them and saved scenarios record ``IDENTITY_CHANGED`` for ``saved_effective_members``
    recovery."""
    result = []
    for ref, context in contexts.items():
        if context["arranged"] or ref in closed_out_unarranged_refs:
            continue
        op = context["operation"]
        item = {
            "operation_ref": ref,
            "batch_ref": context["batch_ref"],
            "piece_id": op["piece_id"],
            "sequence": op["seq"],
            "batch_id": context["batch"]["batch_id"],
            "process_label": op["op_type_name"],
        }
        if "disposition" in context:
            item["predecessor_refs"] = context["disposition"]["predecessor_refs"]
        found = unarranged_issues.get(ref)
        if context["exit_reason"] is not None:
            code = context["exit_reason"]
            item["reason"] = {"code": code, "message": _UNPLANNED_EXIT_MESSAGES[code]}
        elif found is not None:
            message = (
                _UNPLANNED_EXIT_MESSAGES[IDENTITY_CHANGED] if found["code"] == IDENTITY_CHANGED else found["message"]
            )
            item["reason"] = {"code": found["code"], "message": message}
        else:
            item["reason"] = {
                "code": "base_operation_unscheduled",
                "message": "这道工序在来源计划中因待料暂缓安排。"
                if context["source_deferred"]
                else "这道工序在来源计划中没有安排。",
            }
        result.append(item)
    return result
