"""Counts and public result assembly; no inferred scheduling feasibility."""

from collections import defaultdict

from core.models.workbench_preflight import issue, preflight_window, window_text
from core.services.workbench.facts.official_scope_coverage import deferral_wording, deferred_official_reasons
from core.services.workbench.facts.preflight_dependencies import material_deferred_reasons, unadoptable_skipped_batches

_RESOURCE_GAP_CODES = frozenset({
    "machine_missing",
    "operator_missing",
    "operator_skill_missing",
    "machine_authorization_missing",
})
_FIELD_GAP_CODES = frozenset({
    "op_type_missing",
    "source_category_mismatch",
    "hours_missing",
    "supplier_missing",
    "supplier_skill_missing",
    "external_context_invalid",
    "external_days_missing",
    "ready_date_invalid",
    "machine_identity_missing",
    "operator_identity_missing",
    "supplier_identity_missing",
})

# 排产检查与运行确认预览原因汇总的唯一权威中文分类标题（按 code 区分，避免不同原因码落成同句泛称）。
_REASON_SUMMARY_TITLES = {
    # 工序级阻断与提醒
    "operation_blocked": "缺少必填资料",
    "execution_review_required": "已有报工记录待核对",
    "wip_eta_expired": "在制工序预计完工已过，请到现场填预计完工或登记暂停",
    "paused_remaining_quantity_unknown": "暂停工序剩余数量未知，请到现场补齐报工数量",
    "locked_before_run_start": "保留安排早于排产开始日期",
    "locked_predecessor_finish_conflict": "保留安排与同批工序前后顺序冲突",
    "locked_resource_invalid": "保留安排的设备、人员或工序资料无效",
    "locked_before_ready_date": "保留安排早于批次齐套日期",
    "locked_material_late": "保留安排早于物料到齐日期",
    "locked_downtime_conflict": "保留安排或在制续占与设备停机冲突",
    "locked_calendar_conflict": "保留安排与当前班表或工时设置不一致",
    "locked_calendar_unproven": "保留安排按当前工作日历无法计算完工时间",
    "locked_point_conflict": "保留零工时安排在当前日历下不能成立",
    "locked_external_resource_conflict": "外协保留安排占用了本厂设备或人员",
    "locked_external_cycle_conflict": "外协保留安排与当前外协周期不一致",
    "locked_operation_excluded": "保留安排按当前条件被跳过，无法保留",
    "locked_execution_resource_overlap": "保留安排或在制续占与实际生产占用重叠",
    "external_cycle_locked_conflict": "保留安排与合并外协组实际周期不一致",
    "external_cycle_actuals_differ": "合并外协组实际周期不一致",
    "execution_resource_interval_unknown": "涉及范围外未确认占用时段的设备或人员",
    "auto_assign_missing_machine_pool": "缺少支持该工种的已启用设备",
    "auto_assign_no_operator_combination": "缺少具备资格且获授权的在岗设备人员组合",
    "capacity_window_insufficient": "当前日期范围名义产能可能不足",
    "execution_resource_unknown": "实际报工缺少可识别的设备或人员编号",
    "execution_continuation_downstream_before_eta": "后道实际开工早于前道在制预计完工",
    "execution_completed_downstream_before_actual_finish": "后道实际开工早于前道实际完工",
    "mandatory_seed_predecessor_skipped": "已有固定后道依赖的前道工序被跳过",
    "predecessor_window_blocked_by_fixed_successor": "前道无法在固定后道开工前完工",
    "predecessor_window_paused_successor_warning": "前道晚于已暂停后道实际开工，排产将跳过该链",
    # 批次级阻断与提醒
    "route_not_generated": "尚未生成工艺",
    "batch_already_closed_out": "批次已结案退出，不能重复排产",
    "material_stage_invalid": "物料分阶段齐套配置无效",
    "freeze_window_skipped": "前道缺少有效安排，本次不保留不重排时段原安排",
    "skipped_not_adoptable": "存在不符合暂缓条件的跳过工序，结果仅可查看、不能采用",
    "official_deferred_not_adoptable": "上一版正式计划已排工序本次等料暂缓，结果仅可查看、不能采用",
    "piece_scope_incomplete": "分件数量与批次数量或工序覆盖不一致",
    "piece_dependency_ambiguous": "同序号同时存在共同工序与分件工序",
    "piece_stage_incomplete": "分件阶段缺少部分分件工序",
}


def _reason_subject_kind(item):
    if item.get("operation_ref") or item.get("operation_code"):
        return "operation"
    if item.get("batch_ref") or item.get("batch_id"):
        return "batch"
    return "global"


def present_reason(item):
    """为排产检查原因、提醒与运行确认预览阻断补齐权威 ``summary_title`` 与 ``subject_kind``（不原地改写原字典）。"""
    subject_kind = _reason_subject_kind(item)
    summary_title = (
        item["message"]
        if subject_kind == "global"
        else _REASON_SUMMARY_TITLES.get(item["code"], item["message"])
    )
    return {**item, "summary_title": summary_title, "subject_kind": subject_kind}


def result_counts(batches, rows, no_route, unready, *, blocked_op_refs):
    ready_tasks = sum(
        row["status"] == "eligible" and row["operation_ref"] not in blocked_op_refs
        for row in rows
    )
    auto_assign_required = sum(
        row["status"] == "auto_assign_required" and row["operation_ref"] not in blocked_op_refs
        for row in rows
    )
    counts = {
        "ready_tasks": ready_tasks,
        "auto_assign_required": auto_assign_required,
        "skipped_tasks": sum(row["status"] == "skipped" for row in rows),
        "blocked_tasks": len(blocked_op_refs),
        "protected_tasks": sum(row["status"] == "protected" for row in rows),
        "selected_batches": len(batches),
        "selected_tasks": len(rows),
        "no_route_batches": len(no_route),
        "unready_batches": len(unready),
        "missing_resource_tasks": sum(
            any(item["code"] in _RESOURCE_GAP_CODES for item in row["issues"]) for row in rows
        ),
        "eligible_tasks": ready_tasks + auto_assign_required,
        "actual_fact_tasks": sum(row["has_execution_facts"] for row in rows),
        # 每行的 held 由排产检查逐行写入：None 表示不保留，否则是保留标记。
        "held_tasks": sum(row["held"] is not None for row in rows),
        "hold_window_tasks": sum(
            row["held"] is not None and row["held"]["basis"] == "hold_window" for row in rows
        ),
    }
    return counts


def _is_active_protected_row(row, active_official_op_ids) -> bool:
    if row["status"] != "protected":
        return False
    return bool(
        row.get("external_execution_cycle")
        or row.get("execution_disposition") == "continuation"
        or row["op_id"] in active_official_op_ids
    )


def _row_disposition_target(row):
    return {
        "operation_ref": row["operation_ref"],
        "operation_code": row["operation_code"],
        "batch_ref": row["batch_ref"],
        "batch_id": row["batch_id"],
    }


def result_blockers(rows, no_route):
    blockers = []
    for row in rows:
        if row["status"] == "blocked" and any(item["code"] in _FIELD_GAP_CODES for item in row["issues"]):
            blockers.append(issue("operation_blocked", "这道工序有必填资料没填。请在下面的明细里补齐后重新检查。", operation_ref=row["operation_ref"], operation_code=row["operation_code"], batch_ref=row["batch_ref"]))
        if (row["status"] == "protected" and not row.get("external_execution_cycle")
                and row["execution"]["data_quality"] == "invalid"):
            blockers.append(issue(
                "execution_review_required",
                "已开工工序的报工记录要先复核，暂时不能解除保护。请到现场记录核对。",
                operation_ref=row["operation_ref"],
                operation_code=row["operation_code"],
                batch_ref=row["batch_ref"],
                batch_id=row["batch_id"],
                disposition_target=_row_disposition_target(row),
            ))
    blockers.extend(issue("route_not_generated", "这批还没有生成工艺。请到批次管理按工艺模板生成工序。", batch_ref=row["ref"], batch_id=row["batch_id"]) for row in no_route)
    return blockers


def result_warnings(settings):
    warnings = [issue("calendar_not_evaluated", "基础资料检查通过后，排产计算将继续核对资源和班表。")]
    if not settings["ready_check"]:
        warnings.append(issue("ready_check_disabled", "这次没有检查齐套状态；原来的齐套记录不变。"))
    return warnings


def adoption_warnings(settings, rows, active_official_op_ids):
    """采用要把选中批次的工序全部排上，只有「按工序齐套」下明确等料的工序可以留待以后排（与候选采用同一口径）。

    其余本次跳过、不符合按工序齐套暂缓条件的工序（严格齐套下等料的也算）会让这次结果只能查看、不能采用；
    按批次提醒，请用户先处理跳过原因。上一版正式计划已排的工序（``active_official_op_ids``）本次等料，采用同样不放行
    （``deferred_official_reasons``）：按批次预告，按这批实际出现的待料原因逐项指引（``deferral_wording``）。两种提醒读同一份
    待料判定。
    """
    deferred_reasons = material_deferred_reasons(rows, settings)
    skipped = unadoptable_skipped_batches(rows, deferred_reasons)
    warnings = [issue("skipped_not_adoptable", "这批有工序本次跳过，且不符合按工序齐套暂缓条件，排出的结果只能查看、不能采用。请先处理跳过原因后再正式排产。",
                      batch_ref=ref, batch_id=batch_id)
                for batch_id, ref in sorted(skipped.items())]
    official_deferred = deferred_official_reasons(active_official_op_ids, deferred_reasons)
    if not official_deferred:
        return warnings
    reasons_by_batch = defaultdict(set)
    for row in rows:
        if row["op_id"] in official_deferred:
            reasons_by_batch[row["batch_id"], row["batch_ref"]].add(official_deferred[row["op_id"]])
    for (batch_id, ref), reasons in sorted(reasons_by_batch.items()):
        cause, remedy = deferral_wording(reasons)
        warnings.append(issue("official_deferred_not_adoptable",
                              f"这批有上一版正式计划已排的工序本次{cause}暂未安排，排出的结果只能查看、不能采用。请{remedy}后再正式排产。",
                              batch_ref=ref, batch_id=batch_id))
    return warnings


def effective_config(settings, hold):
    keys = ("ready_check", "missing_resource_policy", "completed_policy", "material_strategy")
    return {**{key: settings[key] for key in keys}, "hold_window": window_text(hold[0]), "hold_window_source": hold[1]}


_INTERNAL_TASK_KEYS = ("op_id", "external_execution_cycle")


def _public_task_row(row, *, blocked: bool, extra_blockers):
    public = {key: value for key, value in row.items() if key not in _INTERNAL_TASK_KEYS}
    issues = list(row["issues"])
    seen = {(item["code"], item["message"]) for item in issues}
    for item in extra_blockers:
        key = (item["code"], item["message"])
        if key not in seen:
            seen.add(key)
            extra = {}
            if item.get("disposition_target") is not None:
                extra["disposition_target"] = item["disposition_target"]
            if item.get("maintenance_target") is not None:
                extra["maintenance_target"] = item["maintenance_target"]
            issues.append(issue(item["code"], item["message"], **extra))
    public["issues"] = issues
    public["blocked"] = blocked
    return public


def summarize(settings, batches, rows, no_route, unready, dependency_reasons, notes, hold, *, dates,
              active_official_op_ids, selected_batch_refs, chassis_batch_refs, capacity_overview=None):
    """hold 是本次不重排时段 ((开始, 结束) 或 None, 来源 explicit/default)，原样写进 effective_config；
    dates 是 settings 准入时定型的排产日期范围（``AdmittedRunInput.dates``）；active_official_op_ids 是这次排产检查
    判定的上一版正式计划活跃范围（``OfficialScopeResult.active_official_op_ids``）；selected_batch_refs 是扣除在用
    底盘后的纯手选增补批次永久编号（升序），chassis_batch_refs 是自动带入的最新正式版存活底盘批次永久编号（升序）。"""
    blockers = result_blockers(rows, no_route) + dependency_reasons
    blockers_by_op_ref = defaultdict(list)
    for item in blockers:
        op_ref = item.get("operation_ref")
        if op_ref:
            blockers_by_op_ref[op_ref].append(item)
    blocked_op_refs = {row["operation_ref"] for row in rows if row["status"] == "blocked"} | set(blockers_by_op_ref)
    counts = result_counts(batches, rows, no_route, unready, blocked_op_refs=blocked_op_refs)
    if (
        not counts["eligible_tasks"]
        and not blockers
        and not any(_is_active_protected_row(row, active_official_op_ids) for row in rows)
    ):
        blockers.append(issue("no_eligible_tasks", "当前选择范围里没有能排产的工序。请重新勾选批次，或先补齐缺的资料。"))
    blockers = [present_reason(item) for item in blockers]
    warnings = [
        present_reason(item)
        for item in result_warnings(settings) + adoption_warnings(settings, rows, active_official_op_ids) + notes
    ]
    run_blocked_reasons = [present_reason(issue("schedule_not_computed", "尚未生成排产结果。"))] + blockers
    included_refs = {
        row["batch_ref"]
        for row in rows
        if row["status"] in ("eligible", "auto_assign_required")
        or _is_active_protected_row(row, active_official_op_ids)
    }
    public_tasks = [
        _public_task_row(
            row,
            blocked=row["operation_ref"] in blocked_op_refs,
            extra_blockers=blockers_by_op_ref.get(row["operation_ref"], ()),
        )
        for row in rows
    ]
    included = [{"batch_ref": row["ref"], "batch_id": row["batch_id"]} for row in batches if row["ref"] in included_refs]
    excluded = [{"batch_ref": row["ref"], "batch_id": row["batch_id"], "reason": "这批没有可排的工序。具体原因见工序明细，或者这批还没生成工艺。"}
                for row in batches if row["ref"] not in included_refs]
    window_start, window_end = preflight_window(dates)
    result = {"normalized_input": settings, "scope": {"source": "production", "batch_refs": settings["batch_refs"]},
              "selected_batch_refs": list(selected_batch_refs),
              "chassis_batch_refs": list(chassis_batch_refs),
              "effective_batch_refs": list(settings["batch_refs"]),
              "included_batches": included, "excluded_batches": excluded, "tasks": public_tasks, "counts": counts,
              "eligible_tasks": counts["eligible_tasks"], "auto_assign_required": counts["auto_assign_required"],
              "skipped_tasks": counts["skipped_tasks"], "blockers": blockers, "warnings": warnings,
              "ready_to_schedule": not blockers,
              "no_route_batches": [{"batch_ref": row["ref"], "batch_id": row["batch_id"]} for row in no_route],
              "unready_batches": unready, "effective_config": effective_config(settings, hold), "config_scope": "single_run",
              "effective_start": window_start, "effective_end_exclusive": window_end, "effective_start_basis": "window_lower_bound_not_calendar_slot",
              "calendar_check": "not_evaluated",
              "run_blocked": True, "run_blocked_reasons": run_blocked_reasons}
    if capacity_overview is not None:
        result["capacity_overview"] = capacity_overview
    return result
