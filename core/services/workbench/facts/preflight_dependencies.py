"""Explain exclusions over the same route relations used by candidate input."""

from datetime import datetime, timedelta
from typing import Any, Collection, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from core.algorithm_contracts.fixed_topology import (
    TopologyBounds,
    reachable_top_two,
    select_other_group,
    topology_bounds,
    topology_pair_problem,
)
from core.models.enums import DEFERRED_OPERATION_REASON_VALUES, DeferredOperationReason
from core.models.target_quantity import target_quantity
from core.models.workbench_preflight import issue
from core.services.scheduler.run.baseline_retention_seeds import (
    BATCH_PINNED_SEED_SOURCE,
    FREEZE_WINDOW_SEED_SOURCE,
)
from core.services.scheduler.run.schedule_input_seed_metadata import MERGED_EXECUTION_GROUP_SOURCE
from core.services.workbench.facts.table_cells import number_text

#: 处置行里表示等料的原因码，就是版本待料工序记录的延后原因（``DeferredOperationReason``）。
_MATERIAL_CODES = frozenset(DEFERRED_OPERATION_REASON_VALUES)
_RESOURCE_GAP_CODES = frozenset({
    "machine_missing",
    "operator_missing",
    "operator_skill_missing",
    "machine_authorization_missing",
})


def material_deferred_reasons(rows, settings) -> Dict[int, str]:
    """Only explicit material waits may remain pending in a stage plan: each such disposition row's op id with its
    deferral reason, material not ready outranking arrival after the run window. ``settings`` are admitted run
    settings or the material policy an official plan recorded from them, so a stage plan always runs the readiness
    check (``admit_preflight_input`` rejects stage without it).

    Resource gaps under ``exclude``, closed operations, invalid material facts and arbitrary omissions never acquire
    the same adoption permission; under ``auto_assign``, preset resource gaps are auto-assigned rather than skipped
    and do not pollute stage material deferral.
    """
    if settings["material_strategy"] != "stage":
        return {}
    allowed_codes = _MATERIAL_CODES | {"predecessor_excluded"}
    if settings.get("missing_resource_policy") == "auto_assign":
        allowed_codes = allowed_codes | _RESOURCE_GAP_CODES
    result = {}
    for row in rows:
        if row["status"] != "skipped":
            continue
        codes = {item["code"] for item in row["issues"]}
        if codes & _MATERIAL_CODES and codes <= allowed_codes:
            result[row["op_id"]] = (DeferredOperationReason.MATERIAL_NOT_READY.value
                                    if DeferredOperationReason.MATERIAL_NOT_READY.value in codes
                                    else DeferredOperationReason.MATERIAL_AFTER_WINDOW.value)
    return result


def material_deferred_ids(rows, settings) -> Set[int]:
    """The op ids ``material_deferred_reasons`` keeps pending."""
    return set(material_deferred_reasons(rows, settings))


def unadoptable_skipped_batches(rows, deferred: Collection[int]) -> Dict[str, str]:
    """Batch id → batch ref of each batch with a skipped disposition row whose op id is not in ``deferred`` (the op
    ids ``material_deferred_reasons`` keeps pending): a skipped operation that is no stage material wait, a material
    wait under the strict strategy included, leaves the result viewable only. The preflight warns about these batches
    (``preflight_result.adoption_warnings``) and candidate adoption refuses them by name
    (``candidate_archive.require_candidate_scope``)."""
    result: Dict[str, str] = {}
    for row in rows:
        if row["status"] == "skipped" and row["op_id"] not in deferred:
            result.setdefault(row["batch_id"], row["batch_ref"])
    return result


def _is_mandatory_protected(row) -> bool:
    if row["status"] != "protected":
        return False
    if row.get("external_execution_cycle") or row.get("execution_disposition") == "continuation":
        return True
    return (row["execution"]["execution_state"] == "complete"
            and row["execution"]["data_quality"] != "invalid")


def predecessor_satisfied(row):
    return row["status"] in ("eligible", "auto_assign_required") or _is_mandatory_protected(row)


def exclude_predecessors(row, predecessors):
    row["predecessor_refs"] = [previous["operation_ref"] for previous in predecessors]
    if row["status"] == "protected":
        return
    for previous in predecessors:
        if not predecessor_satisfied(previous):
            if row["status"] != "blocked":
                row["status"] = "skipped"
            row["issues"].append(issue("predecessor_excluded", "前道工序没有进这次排产，也没有可信的完工记录，后道工序不能跳过它单独排。",
                                       related_operation_ref=previous["operation_ref"], predecessor_sequence=previous["sequence"]))


def link_chain(chain):
    previous = None
    for row in sorted(chain, key=lambda item: item["sequence"]):
        if previous:
            exclude_predecessors(row, [previous])
        previous = row


def link_predecessors(rows, piece_scope) -> None:
    by_id = {row["op_id"]: row for row in rows}
    for work in sorted(piece_scope.operations, key=lambda item: (item.sequence, item.op_id)):
        exclude_predecessors(by_id[work.op_id], [by_id[key] for key in work.predecessor_op_ids])


def propagate_blocked_predecessors(rows, newly_blocked_refs, affected_batches, marks) -> None:
    """将因范围外未证资源新阻断的工序沿批内前道关系向下游传播为 ``predecessor_excluded``。"""
    by_ref = {row["operation_ref"]: row for row in rows if row["batch_id"] in affected_batches}
    unsatisfied = set(newly_blocked_refs)
    for row in sorted(by_ref.values(), key=lambda item: (item["sequence"], item["op_id"])):
        if row["status"] == "protected":
            continue
        triggered = [by_ref[pred_ref] for pred_ref in row["predecessor_refs"] if pred_ref in unsatisfied]
        if not triggered:
            continue
        if row["status"] == "blocked":
            unsatisfied.add(row["operation_ref"])
            continue
        was_active = row["status"] in ("eligible", "auto_assign_required")
        row["status"] = "skipped"
        for previous in triggered:
            row["issues"].append(
                issue(
                    "predecessor_excluded",
                    "前道工序没有进这次排产，也没有可信的完工记录，后道工序不能跳过它单独排。",
                    related_operation_ref=previous["operation_ref"],
                    predecessor_sequence=previous["sequence"],
                )
            )
        if was_active:
            unsatisfied.add(row["operation_ref"])
            marks.pop(row["op_id"], None)


_PredEntry = Tuple[datetime, TopologyBounds, int, str, Any]
_SuccEntry = Tuple[datetime, int, str, str, str, Any]
_MandatorySeedInfo = Tuple[bool, int, str, str, str]


def _pred_is_later(cand: _PredEntry, existing: _PredEntry) -> bool:
    return (cand[0], cand[2]) > (existing[0], existing[2])


def _pred_group(entry: _PredEntry) -> Any:
    return entry[4]


def _succ_is_earlier(cand: _SuccEntry, existing: _SuccEntry) -> bool:
    return (cand[0], cand[1], cand[3]) < (existing[0], existing[1], existing[3])


def _succ_group(entry: _SuccEntry) -> Any:
    return entry[5]


def _pending_successor_blocker_copy(
    *,
    lower_text: str,
    lead_days: Optional[float],
    earliest_end_text: Optional[str],
    succ_seq: int,
    succ_label: str,
    succ_start_text: str,
    succ_basis: str,
    mandatory_seed: Optional[Tuple[int, str, str]] = None,
) -> str:
    if succ_basis == BATCH_PINNED_SEED_SOURCE:
        succ_desc = f"同批后道第 {succ_seq} 道（{succ_label}）因所在批次已钉死保持从 {succ_start_text} 开工"
    elif succ_basis == FREEZE_WINDOW_SEED_SOURCE:
        succ_desc = f"同批后道第 {succ_seq} 道（{succ_label}）因不重排时段保持从 {succ_start_text} 开工"
    elif succ_basis == MERGED_EXECUTION_GROUP_SOURCE:
        succ_desc = f"同批后道第 {succ_seq} 道（{succ_label}）合并外协组已固定从 {succ_start_text} 开始"
    elif succ_basis == "paused":
        succ_desc = f"同批后道第 {succ_seq} 道（{succ_label}）已在 {succ_start_text} 实际开工（当前已暂停）"
    else:
        succ_desc = f"同批后道第 {succ_seq} 道（{succ_label}）已在 {succ_start_text} 实际开工"
    seed_clause = ""
    if mandatory_seed is not None:
        seed_seq, seed_label, seed_basis = mandatory_seed
        seed_desc = (
            "已固定保留"
            if seed_basis in (BATCH_PINNED_SEED_SOURCE, FREEZE_WINDOW_SEED_SOURCE)
            else "已有实际执行记录"
        )
        seed_clause = f"；同时同批后道第 {seed_seq} 道（{seed_label}）{seed_desc}依赖该前道，不能跳过"
    if lead_days is not None and earliest_end_text is not None:
        return (
            f"这道工序最早只能从 {lower_text} 开始，按外协周期 {number_text(lead_days)} 天最早 {earliest_end_text} 才能完工，"
            f"但{succ_desc}，前道无法在后道开工前完工{seed_clause}。"
            "请到现场记录补录前道实际报工、更正或撤销误登记的后道报工，或把排产开始日期调早、调整保留设置。"
        )
    return (
        f"这道工序最早只能从 {lower_text} 开始，但{succ_desc}，前道无法在后道开工前完工{seed_clause}。"
        "请到现场记录补录前道实际报工、更正或撤销误登记的后道报工，或把排产开始日期调早、调整保留设置。"
    )


def _pending_paused_warning_copy(
    *,
    batch_id: str,
    seq: int,
    label: str,
    lower_text: str,
    lead_days: Optional[float],
    earliest_end_text: Optional[str],
    succ_seq: int,
    succ_label: str,
    succ_start_text: str,
) -> str:
    if lead_days is not None and earliest_end_text is not None:
        return (
            f"批次 {batch_id} 第 {seq} 道（{label}）最早只能从 {lower_text} 开始，"
            f"按外协周期 {number_text(lead_days)} 天最早 {earliest_end_text} 才能完工，"
            f"晚于同批已暂停后道第 {succ_seq} 道（{succ_label}）的实际开工时间 {succ_start_text}；"
            "本次若继续排产，将跳过该暂停工序链，仅为其余健康批次生成部分结果。"
        )
    return (
        f"批次 {batch_id} 第 {seq} 道（{label}）最早只能从 {lower_text} 开始，"
        f"无法在同批已暂停后道第 {succ_seq} 道（{succ_label}）的实际开工时间 {succ_start_text} 之前完工；"
        "本次若继续排产，将跳过该暂停工序链，仅为其余健康批次生成部分结果。"
    )


def _precedence_blocker_copy(
    *, start_text: str, finish_text: str, pred_basis: str, pred_seq: int, pred_label: str,
) -> Tuple[str, str]:
    if pred_basis == "continuation":
        return (
            "execution_continuation_downstream_before_eta",
            f"这道工序已在 {start_text} 开工，但同批前道第 {pred_seq} 道（{pred_label}）正在加工，"
            f"预计 {finish_text} 才完工，晚于后道实际开工时间。请到现场记录核对前道的预计完工时间或后道报工。",
        )
    if pred_basis == "batch_pinned":
        return (
            "locked_predecessor_finish_conflict",
            f"这道工序已在 {start_text} 开工，但同批前道第 {pred_seq} 道（{pred_label}）因所在批次已钉死"
            f"保持原安排至 {finish_text}，晚于后道实际开工时间。请到现场记录核对前后道报工，或先解除该批次钉死。",
        )
    if pred_basis == "hold_window":
        return (
            "locked_predecessor_finish_conflict",
            f"这道工序已在 {start_text} 开工，但同批前道第 {pred_seq} 道（{pred_label}）因不重排时段"
            f"保持原安排至 {finish_text}，晚于后道实际开工时间。请到现场记录核对前后道报工，或到排产检查把不重排时段改短或不设。",
        )
    return (
        "execution_completed_downstream_before_actual_finish",
        f"这道工序已在 {start_text} 开工，但同批前道第 {pred_seq} 道（{pred_label}）实际 "
        f"{finish_text} 才完工，晚于后道实际开工时间。请到现场记录核对前后道的报工时间。",
    )


def fixed_execution_precedence_reasons(
    rows: Collection[Dict[str, Any]],
    *,
    operations: Sequence[Mapping[str, Any]],
    batches: Sequence[Mapping[str, Any]],
    checks: Any,
    settings: Mapping[str, Any],
    window_start: datetime,
    ready_dates_by_batch: Mapping[str, Tuple[Optional[str], bool]],
    ledger_changes_by_op: Mapping[int, Mapping[str, Any]],
    cycles: Mapping[int, Tuple[datetime, datetime]],
    held_seeds: Sequence[Mapping[str, Any]],
    groups: Mapping[int, Any],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, datetime], Dict[str, datetime]]:
    """按批内真实传递工艺图统一核验固定前后道顺序，以及待排前道 × 后道固定首开的免搜索确定性窗口。

    - 正向传播固定前道（完工实绩、续占预计完工、合并外协实际周期、有效保留安排）的最晚完工下界，核验固定后道倒置；
    - 单次反向传播所有带固定首开的异组后道（含已开工暂停工序），待排前道违背最早可达上界时，按受阻前道自身是否属于
      有效必出种子前道闭包做唯一判定：在闭包内直接硬阻断，否则为末端暂停链发出部分结果告警。"""
    held_by_op = {seed["op_id"]: seed for seed in held_seeds}
    ordered_rows = sorted(rows, key=lambda item: (item["batch_id"], item["sequence"], item["op_id"]))
    mandatory_seed_info: Dict[str, _MandatorySeedInfo] = {}
    for row in ordered_rows:
        op_ref = row["operation_ref"]
        if _is_mandatory_protected(row):
            seed_basis = MERGED_EXECUTION_GROUP_SOURCE if row.get("external_execution_cycle") else "actual"
            mandatory_seed_info[op_ref] = (False, row["sequence"], op_ref, row["label"], seed_basis)
        elif row["op_id"] in held_by_op:
            seed = held_by_op[row["op_id"]]
            mandatory_seed_info[op_ref] = (
                row["status"] == "skipped",
                row["sequence"],
                op_ref,
                row["label"],
                seed["seed_source"],
            )
    mandatory_ancestors: Dict[str, _MandatorySeedInfo] = {}
    if mandatory_seed_info:
        for row in reversed(ordered_rows):
            op_ref = row["operation_ref"]
            own_seed = mandatory_seed_info.get(op_ref)
            downstream = mandatory_ancestors.get(op_ref)
            if own_seed is not None and (downstream is None or own_seed < downstream):
                propagated: Optional[_MandatorySeedInfo] = own_seed
            else:
                propagated = downstream
            if propagated is None:
                continue
            for pred_ref in row["predecessor_refs"]:
                existing = mandatory_ancestors.get(pred_ref)
                if existing is None or propagated < existing:
                    mandatory_ancestors[pred_ref] = propagated

    fixed_preds: Dict[str, _PredEntry] = {}
    started_bounds: Dict[str, Tuple[datetime, TopologyBounds]] = {}
    fixed_succs: Dict[str, _SuccEntry] = {}
    for row in ordered_rows:
        op_id = row["op_id"]
        op_ref = row["operation_ref"]
        changes = ledger_changes_by_op.get(op_id)
        bounds: Optional[TopologyBounds] = None
        start_basis = "actual"
        is_started = False
        if changes is not None:
            kind = changes["disposition_kind"]
            if kind == "completed":
                bounds = topology_bounds(
                    first_actual_start=changes["first_actual_start"],
                    interval=(changes["actual_start_time"], changes["actual_end_time"]),
                    finish_basis="completed",
                )
                is_started = True
            elif kind == "continuation":
                bounds = topology_bounds(
                    first_actual_start=changes["first_actual_start"],
                    interval=(changes["continuation_tail_start"], changes["continuation_eta"]),
                    finish_basis="continuation",
                )
                is_started = True
            elif kind == "paused" and changes["first_actual_start"] is not None:
                bounds = topology_bounds(
                    first_actual_start=changes["first_actual_start"],
                    interval=None,
                    finish_basis="paused",
                )
                start_basis = "paused"
                is_started = True
        elif op_id in cycles:
            bounds = topology_bounds(
                first_actual_start=None,
                interval=cycles[op_id],
                finish_basis="merged_external_actual",
            )
            start_basis = MERGED_EXECUTION_GROUP_SOURCE
            is_started = True
        elif op_id in held_by_op:
            seed = held_by_op[op_id]
            start_basis = seed["seed_source"]
            basis = "batch_pinned" if start_basis == BATCH_PINNED_SEED_SOURCE else "hold_window"
            bounds = topology_bounds(
                first_actual_start=None,
                interval=(seed["start_time"], seed["end_time"]),
                finish_basis=basis,
            )
        if bounds is None:
            continue
        bound_start = bounds.start
        assert bound_start is not None
        row_group = groups.get(op_id)
        if is_started:
            started_bounds[op_ref] = (bound_start, bounds)
        fixed_succs[op_ref] = (bound_start, row["sequence"], row["label"], op_ref, start_basis, row_group)
        if bounds.finish is not None:
            fixed_preds[op_ref] = (bounds.finish, bounds, row["sequence"], row["label"], row_group)

    order = [row["operation_ref"] for row in ordered_rows]
    predecessors = {row["operation_ref"]: row["predecessor_refs"] for row in ordered_rows}
    reaching_finish = (
        reachable_top_two(order, predecessors, fixed_preds, is_better=_pred_is_later, group_fn=_pred_group)
        if fixed_preds
        else {}
    )
    blockers: List[Dict[str, Any]] = []
    if mandatory_ancestors:
        for row in ordered_rows:
            if row["status"] != "skipped" or row["op_id"] in held_by_op:
                continue
            if all(item["code"] == "predecessor_excluded" for item in row["issues"]):
                continue
            ancestor_seed = mandatory_ancestors.get(row["operation_ref"])
            if ancestor_seed is None:
                continue
            seed_skipped, seed_seq, seed_op_ref, seed_label, seed_basis = ancestor_seed
            if seed_skipped:
                continue
            seed_desc = (
                "已固定保留"
                if seed_basis in (BATCH_PINNED_SEED_SOURCE, FREEZE_WINDOW_SEED_SOURCE)
                else "已有实际执行记录"
            )
            message = (
                f"批次 {row['batch_id']} 第 {row['sequence']} 道（{row['label']}）按当前齐套或资源跳过规则未纳入排产，"
                f"但后道第 {seed_seq} 道（{seed_label}）{seed_desc}，不能跳过前道单独排。"
                f"请补齐第 {row['sequence']} 道资料、调整跳过规则或核对现场报工。"
            )
            blockers.append(
                issue(
                    "mandatory_seed_predecessor_skipped",
                    message,
                    operation_ref=row["operation_ref"],
                    operation_code=row["operation_code"],
                    batch_ref=row["batch_ref"],
                    batch_id=row["batch_id"],
                    successor_operation_ref=seed_op_ref,
                    successor_sequence=seed_seq,
                )
            )
    if reaching_finish and started_bounds:
        for row in ordered_rows:
            op_ref = row["operation_ref"]
            started_entry = started_bounds.get(op_ref)
            if started_entry is None:
                continue
            succ_start, succ_bounds = started_entry
            row_group = groups.get(row["op_id"])
            worst = select_other_group(reaching_finish[op_ref], row_group, group_fn=_pred_group)
            if worst is None:
                continue
            pred_finish, pred_bounds, pred_seq, pred_label, pred_group = worst
            problem = topology_pair_problem(
                pred_bounds, succ_bounds, previous_group=pred_group, current_group=row_group,
            )
            if problem == "precedence_violation":
                code, message = _precedence_blocker_copy(
                    start_text=succ_start.isoformat(sep=" "),
                    finish_text=pred_finish.isoformat(sep=" "),
                    pred_basis=pred_bounds.finish_basis,
                    pred_seq=pred_seq,
                    pred_label=pred_label,
                )
                row["issues"].append(issue(code, message))
                blockers.append(
                    issue(
                        code,
                        message,
                        operation_ref=op_ref,
                        operation_code=row["operation_code"],
                        batch_ref=row["batch_ref"],
                        batch_id=row["batch_id"],
                    )
                )

    fixed_finish_by_ref = {op_ref: entry[0] for op_ref, entry in fixed_preds.items()}
    fixed_successor_by_ref: Dict[str, datetime] = {}
    warnings: List[Dict[str, Any]] = []
    if not fixed_succs:
        return blockers, warnings, fixed_finish_by_ref, fixed_successor_by_ref

    successors: Dict[str, List[str]] = {op_ref: [] for op_ref in order}
    for row in ordered_rows:
        op_ref = row["operation_ref"]
        for pred_ref in row["predecessor_refs"]:
            successors[pred_ref].append(op_ref)
    rev_order = order[::-1]
    reaching_succ = reachable_top_two(
        rev_order, successors, fixed_succs, is_better=_succ_is_earlier, group_fn=_succ_group
    )
    earliest_succ_by_ref: Dict[str, _SuccEntry] = {}
    for row in ordered_rows:
        op_ref = row["operation_ref"]
        earliest_succ = select_other_group(reaching_succ[op_ref], groups.get(row["op_id"]), group_fn=_succ_group)
        if earliest_succ is not None:
            earliest_succ_by_ref[op_ref] = earliest_succ
            fixed_successor_by_ref[op_ref] = earliest_succ[0]

    pending_rows = [
        row
        for row in ordered_rows
        if row["status"] in ("eligible", "auto_assign_required") and row["op_id"] not in held_by_op
    ]
    if not pending_rows:
        return blockers, warnings, fixed_finish_by_ref, fixed_successor_by_ref

    ops_by_id = {op["id"]: op for op in operations}
    batches_by_id = {batch["batch_id"]: batch for batch in batches}
    ready_check = settings["ready_check"]
    for row in pending_rows:
        op_id = row["op_id"]
        op_ref = row["operation_ref"]
        row_group = groups.get(op_id)
        earliest_succ = earliest_succ_by_ref.get(op_ref)
        if earliest_succ is None:
            continue
        lower_bound = window_start
        if ready_check:
            ready_day = ready_dates_by_batch[row["batch_id"]][0]
            if ready_day is not None:
                lower_bound = max(lower_bound, datetime.fromisoformat(ready_day))
            if row["material_ready_date"] is not None:
                lower_bound = max(lower_bound, datetime.fromisoformat(row["material_ready_date"]))
        changes = ledger_changes_by_op.get(op_id)
        if changes is not None and changes["disposition_kind"] == "paused":
            lower_bound = max(lower_bound, changes["pause_release_at"])
        if reaching_finish:
            worst_pred = select_other_group(reaching_finish[op_ref], row_group, group_fn=_pred_group)
            if worst_pred is not None:
                lower_bound = max(lower_bound, worst_pred[0])

        succ_start, succ_seq, succ_label, succ_op_ref, succ_basis, _succ_grp = earliest_succ
        op = ops_by_id[op_id]
        if op["source"] == "external":
            lead_days: Optional[float] = float(checks.external_days(op))
            earliest_end: Optional[datetime] = lower_bound + timedelta(days=lead_days)
            if earliest_end <= succ_start:
                continue
        else:
            lead_days = None
            earliest_end = None
            slot_qty = (
                row["slot_quantity"]
                if row.get("execution_disposition") == "paused"
                else target_quantity(op["piece_id"], batches_by_id[row["batch_id"]]["quantity"])[1]
            )
            positive_duration = (float(op["setup_hours"]) + float(op["unit_hours"]) * float(slot_qty)) > 0.0
            if not (lower_bound >= succ_start if positive_duration else lower_bound > succ_start):
                continue

        lower_text = lower_bound.isoformat(sep=" ")
        earliest_end_text = None if earliest_end is None else earliest_end.isoformat(sep=" ")
        succ_start_text = succ_start.isoformat(sep=" ")
        ancestor_seed = mandatory_ancestors.get(op_ref)
        if ancestor_seed is not None and not ancestor_seed[0]:
            mandatory_seed = (
                (ancestor_seed[1], ancestor_seed[3], ancestor_seed[4])
                if succ_basis == "paused" and ancestor_seed[2] != succ_op_ref
                else None
            )
            message = _pending_successor_blocker_copy(
                lower_text=lower_text,
                lead_days=lead_days,
                earliest_end_text=earliest_end_text,
                succ_seq=succ_seq,
                succ_label=succ_label,
                succ_start_text=succ_start_text,
                succ_basis=succ_basis,
                mandatory_seed=mandatory_seed,
            )
            blockers.append(
                issue(
                    "predecessor_window_blocked_by_fixed_successor",
                    message,
                    operation_ref=op_ref,
                    operation_code=row["operation_code"],
                    batch_ref=row["batch_ref"],
                    batch_id=row["batch_id"],
                    successor_operation_ref=succ_op_ref,
                    successor_sequence=succ_seq,
                    successor_start=succ_start_text,
                )
            )
            continue
        if succ_basis == "paused":
            message = _pending_paused_warning_copy(
                batch_id=row["batch_id"],
                seq=row["sequence"],
                label=row["label"],
                lower_text=lower_text,
                lead_days=lead_days,
                earliest_end_text=earliest_end_text,
                succ_seq=succ_seq,
                succ_label=succ_label,
                succ_start_text=succ_start_text,
            )
            warnings.append(
                issue(
                    "predecessor_window_paused_successor_warning",
                    message,
                    operation_ref=op_ref,
                    operation_code=row["operation_code"],
                    batch_ref=row["batch_ref"],
                    batch_id=row["batch_id"],
                    successor_operation_ref=succ_op_ref,
                    successor_sequence=succ_seq,
                    successor_start=succ_start_text,
                )
            )
    return blockers, warnings, fixed_finish_by_ref, fixed_successor_by_ref
