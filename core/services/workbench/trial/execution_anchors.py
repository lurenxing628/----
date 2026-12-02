"""Use the scheduler's execution seeds when a trial includes actual production."""

from collections import defaultdict
from typing import Any, Dict, List, Optional, cast

from core.errors import AppError
from core.models.workbench_run_compute import CandidateRunInputError
from core.models.workbench_trial import issue
from core.services.execution.projection import occupied_segments, report_segments
from core.services.scheduler.run.schedule_execution_guardrails import build_execution_guardrails_from_projections
from core.services.scheduler.run.schedule_input_seed_metadata import merged_actual_group_intervals
from core.services.workbench.facts.plan_closeout import (
    MERGED_CYCLE_SPLIT_CODE,
    MergedExternalCycleSplit,
    format_split_merged_cycle_message,
)
from core.services.workbench.facts.stored_algo_inputs import stored_batch, stored_batch_operation
from core.services.workbench.run.input_external import execution_groups


def _require_ref(refs, kind, key):
    if key is None:
        return None
    ref = refs.get((kind, key))
    if ref is None:
        raise CandidateRunInputError("execution_anchor_resource_missing", "已完工工序的实际设备或人员编号缺失。", issues=[])
    return ref


def _require_resource_id(resource_ids, kind, ref):
    key = resource_ids.get((kind, ref))
    if key is None:
        raise CandidateRunInputError("execution_anchor_resource_missing", "已完工工序的实际设备或人员编号缺失。", issues=[])
    return key


def _selected_has_actuals(live):
    """Anchors only matter when a selected operation already reported actual production."""
    execution = live["execution"]
    return any(execution[op_ref]["execution_state"] != "unreported" for op_ref in live["origin"].operation_refs)


def _seed_arrangement(seed, refs):
    """Fix the actual start/end and the machine/operator the seed already used."""
    arrangement = {"start": seed["start_time"].isoformat(),
                   "end": seed["end_time"].isoformat()}
    for kind in ("machine", "operator"):
        key = seed[kind + "_id"]
        arrangement[kind + "_id"] = key
        arrangement[kind + "_ref"] = _require_ref(refs, kind, key)
    return arrangement


def _seed_anchor(seed, refs):
    return {
        "arrangement": _seed_arrangement(seed, refs),
        "basis": "completed_actuals",
        "message": "已完工，按实际开完工时间和资源固定。",
    }


def _closed_out_anchor(row, projection, resource_ids):
    """已整批结案或已退出正式计划的只读实绩锚：一律按真实报工的起止时刻和资源固定，采用时整批退出。"""
    op = row["original"]["operation"]
    if op["source"] == "external":
        machine_id = operator_id = machine_ref = operator_ref = None
    else:
        occupied = occupied_segments(projection)
        primary = occupied[0][2] if occupied else report_segments(projection)[0][2]
        machine_ref, operator_ref = primary.actual_machine_ref, primary.actual_operator_ref
        machine_id = _require_resource_id(resource_ids, "machine", machine_ref)
        operator_id = _require_resource_id(resource_ids, "operator", operator_ref)
    return {
        "arrangement": {
            "start": cast(str, projection.first_actual_start),
            "end": cast(str, projection.confirmed_finish),
            "machine_id": machine_id,
            "machine_ref": machine_ref,
            "operator_id": operator_id,
            "operator_ref": operator_ref,
        },
        "basis": "completed_actuals",
        "message": "已整批结案，按实际开完工时间和资源固定，正式采用时退出新计划。",
    }


def _merged_group_anchors(groups, seeds, actual_ids, refs):
    periods = merged_actual_group_intervals(groups, seeds)
    result = {}
    for op_id, group in groups.items():
        if op_id in actual_ids or group not in periods:
            continue
        start, end = periods[group]
        arrangement = _seed_arrangement({"start_time": start, "end_time": end,
                                        "machine_id": None, "operator_id": None}, refs)
        result[op_id] = {"arrangement": arrangement, "basis": "merged_external_actuals",
                        "message": "合并外协组已有实际记录，整组按同一实际周期固定。"}
    return result


def anchor_issue(exc, *, batch_id: str, task_ref: Optional[str] = None):
    if isinstance(exc, AppError):
        message = ("已有报工工序的实际时间或资源没有通过校验。这不阻止新增或保留试调草稿，"
                   "但草稿会标记为当前不能正式采用；请核对现场记录后重新发起试调，仍不行请联系维护人员。")
    else:
        message = "已开工工序的实际时间或资源不完整，请检查现场记录后重新发起试调。"
    item = issue("execution_anchor_unproven", message, task_ref)
    item["batch_id"] = batch_id
    return item


def _split_problems(splits_by_batch, rows_by_batch):
    """试调批次的合并外协周期分裂：每组一条，带批次，组内第一道落在试调行里的工序给出 ``task_ref``。"""
    problems: List[Dict[str, Any]] = []
    for batch_id in sorted(splits_by_batch):
        task_ref_by_op = {row["original"]["operation"]["id"]: row["task_ref"] for row in rows_by_batch[batch_id]}
        for split in splits_by_batch[batch_id]:
            first_task_ref = next(
                (task_ref_by_op[op_id] for op_id, *_ in split.members if op_id in task_ref_by_op),
                None,
            )
            item = issue(MERGED_CYCLE_SPLIT_CODE, format_split_merged_cycle_message(split), first_task_ref)
            item["batch_id"] = batch_id
            problems.append(item)
    return problems


def resolve_execution_anchors(rows, live):
    """(anchors, problems)：按批次隔离解析执行锚，单个批次报工未通过校验不误伤兄弟批次的健康实绩或合并外协锚。

    试调批次的结案与合并外协周期分裂取 ``live_context`` 这一次的结案判定（``live["official_scope"]``）：已整批
    结案或已退出当前正式计划的批次采用时整批退出，不要求压成一条连续排程种子，但仍生成 completed_actuals 执行锚，
    并在试调中按真实各段保护占用。分裂按批次的全部现有工序判定，试调来源之后才补进同批的合并外协工序也算在内，
    所以来源工序都还没报工时照样报出分裂；分裂的批次不生成执行锚。"""
    scope, trial_batch_ids = live["official_scope"], live["trial_batch_ids"]
    splits_by_batch: Dict[str, List[MergedExternalCycleSplit]] = defaultdict(list)
    for split in scope.split_merged_cycles:
        if split.batch_id in trial_batch_ids:
            splits_by_batch[split.batch_id].append(split)
    rows_by_batch = defaultdict(list)
    for row in rows:
        rows_by_batch[row["original"]["operation"]["batch_id"]].append(row)
    problems = _split_problems(splits_by_batch, rows_by_batch)
    if not _selected_has_actuals(live):
        return {}, problems
    by_batch = {
        batch_id: op_ids for batch_id, op_ids in live["closeout_by_batch"].items() if batch_id in trial_batch_ids
    }
    closed_out = scope.closed_out_batch_ids & trial_batch_ids
    version = live["baseline"]["version"] or 0
    operations = [stored_batch_operation(row["original"]["operation"]) for row in rows]
    facts = live["preflight_facts"]
    projections = facts.admitted_execution()
    batches = {row["batch_id"]: stored_batch(row) for row in facts.tables["Batches"]}
    groups = execution_groups(facts, batches, operations)
    ops_by_batch = defaultdict(list)
    for op in operations:
        ops_by_batch[op.batch_id].append(op)
    groups_by_batch = defaultdict(dict)
    for op_id, group in groups.items():
        if group is not None:
            groups_by_batch[group[0]][op_id] = group
    refs = facts.refs
    resource_ids = {(kind, ref): key for (kind, key), ref in refs.items()} if closed_out else None
    result = {}
    for batch_id in sorted(by_batch):
        if batch_id in splits_by_batch or not rows_by_batch[batch_id]:
            continue
        task_ref_by_op = {row["original"]["operation"]["id"]: row["task_ref"] for row in rows_by_batch[batch_id]}
        failed_op_id = None
        try:
            if batch_id in closed_out:
                batch_anchors = {}
                for row in rows_by_batch[batch_id]:
                    failed_op_id = row["original"]["operation"]["id"]
                    # 已被替换的来源工序没有自己的实绩，不伪造结案锚：由 TrialProtection 报 operation_identity_changed。
                    if facts.operation_refs.get(failed_op_id) != row["operation_ref"]:
                        continue
                    batch_anchors[failed_op_id] = _closed_out_anchor(
                        row, facts.execution_projections[row["operation_ref"]], resource_ids
                    )
            else:
                _, completed, seeds, _ = build_execution_guardrails_from_projections(
                    ops_by_batch[batch_id],
                    prev_version=version,
                    execution_projections=projections,
                    facts=facts,
                    guarded_op_ids=set(by_batch[batch_id]),
                )
                batch_anchors = _merged_group_anchors(groups_by_batch[batch_id], seeds, completed, refs)
                for seed in seeds:
                    failed_op_id = seed["op_id"]
                    batch_anchors[failed_op_id] = _seed_anchor(seed, refs)
            result.update(batch_anchors)
        except (AppError, CandidateRunInputError) as exc:
            op_id = (
                exc.details.get("op_id")
                if isinstance(exc, AppError) and isinstance(exc.details, dict)
                else None
            )
            if op_id is None:
                op_id = failed_op_id
            problems.append(anchor_issue(exc, batch_id=batch_id, task_ref=task_ref_by_op.get(op_id)))
    return result, problems


def attach_execution_anchors(rows, anchors):
    """Fix each anchored row at its execution anchor. The anchors' problems are live diagnostics: every check reads
    them from its own ``resolve_execution_anchors``, never from the draft admission."""
    for row in rows:
        anchor = anchors.get(row["original"]["operation"]["id"])
        if anchor is not None:
            row["original"]["execution_anchor"] = anchor
            row["current"] = anchor["arrangement"]
