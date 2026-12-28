"""Counts and public result assembly; no inferred scheduling feasibility."""

from collections import defaultdict
from typing import TYPE_CHECKING, Any, Dict, List, Tuple

from core.models.workbench_preflight import issue, preflight_window, window_text
from core.services.workbench.facts.official_scope_coverage import deferral_wording, deferred_official_reasons
from core.services.workbench.facts.preflight_dependencies import material_deferred_reasons, unadoptable_skipped_batches

if TYPE_CHECKING:
    from .preflight import PreparedPreflight

_RESOURCE_GAP_CODES = frozenset(
    {
        "machine_missing",
        "operator_missing",
        "operator_skill_missing",
        "machine_authorization_missing",
    }
)
_FIELD_GAP_CODES = frozenset(
    {
        "op_type_missing",
        "source_category_mismatch",
        "hours_missing",
        "hours_exceeded",
        "supplier_missing",
        "supplier_skill_missing",
        "external_context_invalid",
        "external_days_missing",
        "machine_identity_missing",
        "operator_identity_missing",
        "supplier_identity_missing",
    }
)

# 排产检查与运行确认预览原因汇总的唯一权威中文分类标题（按 code 区分，避免不同原因码落成同句泛称）。
_REASON_SUMMARY_TITLES = {
    # 工序级阻断与提醒
    "operation_blocked": "工序资料缺项或超出范围",
    "execution_review_required": "已有报工记录待核对",
    "execution_ledger_requires_reconciliation": "合并外协组报工记录待核对",
    "wip_eta_expired": "在制工序预计完工已过，请到现场填预计完工或登记暂停",
    "paused_remaining_quantity_unknown": "暂停工序剩余数量未知，请到现场补齐报工数量",
    "locked_before_run_start": "保留安排早于排产开始日期",
    "locked_predecessor_finish_conflict": "保留安排与同批工序前后顺序冲突",
    "locked_resource_invalid": "保留安排的工序资料或资源资格无效",
    "locked_before_ready_date": "保留安排早于批次齐套日期",
    "locked_material_late": "保留安排不满足物料齐套条件",
    "locked_downtime_conflict": "保留安排或正在加工工序（继续占机）与设备停机冲突",
    "locked_calendar_conflict": "保留安排与当前班表或人员效率不一致",
    "locked_calendar_unproven": "保留安排按当前工作日历无法计算完工时间",
    "locked_point_conflict": "保留零工时安排在当前日历下该时刻不可开工",
    "locked_operation_excluded": "保留安排按当前条件被跳过，无法保留",
    "locked_execution_resource_overlap": "保留安排或正在加工工序（继续占机）超出资源容量",
    "external_cycle_locked_conflict": "保留安排与合并外协组实际周期不一致",
    "external_cycle_actuals_differ": "合并外协组实际周期不一致",
    "execution_resource_interval_unknown": "涉及范围外未确认占用时段的设备或人员",
    "auto_assign_missing_machine_pool": "缺少支持该工种的已启用设备",
    "auto_assign_no_operator_combination": "缺少具备资格且获授权的在岗设备人员组合",
    "execution_continuation_downstream_before_eta": "后道固定开始时间早于前道在制预计完工",
    "mandatory_seed_predecessor_skipped": "已有固定后道依赖的前道工序被跳过",
    "predecessor_window_blocked_by_fixed_successor": "前道无法在固定后道开工前完工",
    "predecessor_window_paused_successor_warning": "前道晚于已暂停后道实际开工，排产将跳过该链",
    # 批次级阻断与提醒
    "route_not_generated": "尚未生成工艺",
    "batch_already_closed_out": "批次已结案退出，不能重复排产",
    "material_stage_invalid": "物料分阶段齐套配置无效",
    "freeze_window_skipped": "前道缺少有效安排，本次不保留不重排时段原安排",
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
        item["message"] if subject_kind == "global" else _REASON_SUMMARY_TITLES.get(item["code"], item["message"])
    )
    return {**item, "summary_title": summary_title, "subject_kind": subject_kind}


def result_counts(batches, tasks, no_route, unready, *, blocked_task_count: int):
    ready_tasks = sum(
        not row["blocked"]
        and (row["status"] == "eligible" or (row["status"] == "auto_assign_required" and row["held"] is not None))
        for row in tasks
    )
    auto_assign_required = sum(
        row["status"] == "auto_assign_required" and row["held"] is None and not row["blocked"] for row in tasks
    )
    return {
        "ready_tasks": ready_tasks,
        "auto_assign_required": auto_assign_required,
        "skipped_tasks": sum(row["status"] == "skipped" for row in tasks),
        "blocked_tasks": blocked_task_count,
        "protected_tasks": sum(row["status"] == "protected" for row in tasks),
        "selected_batches": len(batches),
        "selected_tasks": len(tasks),
        "no_route_batches": len(no_route),
        "unready_batches": len(unready),
        "missing_resource_tasks": sum(
            any(item["code"] in _RESOURCE_GAP_CODES for item in row["issues"]) for row in tasks
        ),
        "eligible_tasks": ready_tasks + auto_assign_required,
        "actual_fact_tasks": sum(row["has_execution_facts"] for row in tasks),
        # 每行的 held 由排产检查逐行写入：None 表示不保留，否则是保留标记。
        "held_tasks": sum(row["held"] is not None for row in tasks),
        "hold_window_tasks": sum(row["held"] is not None and row["held"]["basis"] == "hold_window" for row in tasks),
    }


def _is_active_protected_row(row, active_official_op_ids) -> bool:
    if row["status"] != "protected":
        return False
    return bool(
        row.get("external_execution_cycle")
        or row.get("execution_disposition") == "continuation"
        or row["op_id"] in active_official_op_ids
    )


def _is_participating_row(row, active_official_op_ids) -> bool:
    return row["status"] in ("eligible", "auto_assign_required") or _is_active_protected_row(
        row, active_official_op_ids
    )


def result_blockers(rows, no_route):
    """资料缺项的工序与没生成工艺的批次的阻断；已报工受保护工序的报工阻断（含报工数据无效）只由
    ``preflight_reasons.active_seed_reasons`` 报。"""
    blockers = []
    for row in rows:
        if row["status"] == "blocked" and any(item["code"] in _FIELD_GAP_CODES for item in row["issues"]):
            blockers.append(
                issue(
                    "operation_blocked",
                    "这道工序有资料没填或超出范围。请按下面的明细核对补齐后重新检查。",
                    operation_ref=row["operation_ref"],
                    operation_code=row["operation_code"],
                    batch_ref=row["batch_ref"],
                )
            )
    blockers.extend(
        issue(
            "route_not_generated",
            "这批还没有生成工艺。请到批次管理按工艺模板生成工序。",
            batch_ref=row["ref"],
            batch_id=row["batch_id"],
        )
        for row in no_route
    )
    return blockers


def result_warnings(settings):
    warnings = [issue("calendar_not_evaluated", "基础资料检查通过后，排产计算将继续核对资源和班表。")]
    if not settings["ready_check"]:
        warnings.append(issue("ready_check_disabled", "这次没有检查齐套状态；原来的齐套记录不变。"))
    return warnings


def adoption_warnings(settings, rows, active_official_op_ids, *, blocked: bool):
    """采用要把选中批次的工序全部排上，只有「按工序齐套」下明确等料的工序可以留待以后排（与候选采用同一口径）。

    其余本次跳过、不符合按工序齐套暂缓条件的工序（严格齐套下等料的也算）会让这次结果只能查看、不能采用；
    按批次提醒，请用户先处理跳过原因。上一版正式计划已排的工序（``active_official_op_ids``）本次等料，采用同样不放行
    （``deferred_official_reasons``）：按批次预告，按这批实际出现的待料原因逐项指引（``deferral_wording``）。两种提醒读同一份
    待料判定。当本次检查已存在启动阻断（``blocked=True``）时，明确说明先处理上述无法启动排产的问题后若仍保留这些跳过/暂缓工序才影响采用。
    """
    deferred_reasons = material_deferred_reasons(rows, settings)
    skipped = unadoptable_skipped_batches(rows, deferred_reasons)
    outcome_text = (
        "先处理上述无法启动排产的问题后，若仍保留这些跳过或暂缓工序，排出的结果只能查看、不能采用"
        if blocked
        else "排出的结果只能查看、不能采用"
    )
    skipped_title = (
        "先处理无法启动排产的问题，再核对不符合暂缓条件的跳过工序"
        if blocked
        else "存在不符合暂缓条件的跳过工序，结果仅可查看、不能采用"
    )
    official_title = (
        "先处理无法启动排产的问题，再核对上一版已排工序的等料暂缓"
        if blocked
        else "上一版正式计划已排工序本次等料暂缓，结果仅可查看、不能采用"
    )
    warnings = [
        issue(
            "skipped_not_adoptable",
            f"这批有工序本次跳过，且不符合按工序齐套暂缓条件，{outcome_text}。请先处理跳过原因后再正式排产。",
            batch_ref=ref,
            batch_id=batch_id,
            summary_title=skipped_title,
            subject_kind="batch",
        )
        for batch_id, ref in sorted(skipped.items())
    ]
    official_deferred = deferred_official_reasons(active_official_op_ids, deferred_reasons)
    if not official_deferred:
        return warnings
    reasons_by_batch = defaultdict(set)
    for row in rows:
        if row["op_id"] in official_deferred:
            reasons_by_batch[row["batch_id"], row["batch_ref"]].add(official_deferred[row["op_id"]])
    for (batch_id, ref), reasons in sorted(reasons_by_batch.items()):
        cause, remedy = deferral_wording(reasons)
        warnings.append(
            issue(
                "official_deferred_not_adoptable",
                f"这批有上一版正式计划已排的工序本次{cause}暂未安排，{outcome_text}。请{remedy}后再正式排产。",
                batch_ref=ref,
                batch_id=batch_id,
                summary_title=official_title,
                subject_kind="batch",
            )
        )
    return warnings


def effective_config(settings, hold):
    keys = ("ready_check", "missing_resource_policy", "completed_policy", "material_strategy")
    return {**{key: settings[key] for key in keys}, "hold_window": window_text(hold[0]), "hold_window_source": hold[1]}


_INTERNAL_TASK_KEYS = ("op_id", "external_execution_cycle")


def _public_task_row(row, *, blocked: bool, extra_blockers):
    public = {key: value for key, value in row.items() if key not in _INTERNAL_TASK_KEYS}
    strip_resource_gaps = row["held"] is not None and not blocked
    issues = [item for item in row["issues"] if not (strip_resource_gaps and item["code"] in _RESOURCE_GAP_CODES)]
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


def preflight_verdict(
    rows,
    no_route,
    dependency_reasons,
    notes,
    *,
    active_official_op_ids,
) -> Tuple[Tuple[Dict[str, Any], ...], Tuple[Dict[str, Any], ...], str]:
    """续用检查与首检共用的预检结论：(blockers, notes, calendar_check)。

    全保护工序（无 eligible/auto_assign_required 但存在活跃受保护工序）不触发 ``no_eligible_tasks``；
    不构造页面明细（tasks、counts、included_batches、excluded_batches、run_blocked_reasons），也不提前固化
    随最终是否无法启动排产变化的采用提醒（由公开出口统一调用 ``public_warnings`` 生成）。
    """
    raw_blockers = result_blockers(rows, no_route) + dependency_reasons
    if not raw_blockers and not any(_is_participating_row(row, active_official_op_ids) for row in rows):
        raw_blockers.append(
            issue("no_eligible_tasks", "当前选择范围里没有能排产的工序。请重新勾选批次，或先补齐缺的资料。")
        )
    blockers = tuple(present_reason(item) for item in raw_blockers)
    presented_notes = tuple(present_reason(item) for item in notes)
    return blockers, presented_notes, "not_evaluated"


def public_warnings(prepared: "PreparedPreflight", *, blocked: bool) -> List[Dict[str, Any]]:
    """首检与运行确认预览共用的提醒出口：按最终是否无法启动排产生成采用提醒并合并检查说明与附注。"""
    settings = prepared.run_input.settings
    return [
        *(present_reason(item) for item in result_warnings(settings)),
        *adoption_warnings(
            settings,
            prepared.evaluation_rows,
            prepared.official_scope.active_official_op_ids,
            blocked=blocked,
        ),
        *prepared.notes,
    ]


def project_preflight_public_data(prepared: "PreparedPreflight") -> Dict[str, Any]:
    """首检公开页面 DTO 投影（唯一出口）：从已定型的 ``PreparedPreflight`` 构造完整页面载荷。"""
    settings = prepared.run_input.settings
    batches = prepared.selection.raw_batches
    rows = prepared.evaluation_rows
    no_route = prepared.no_route_batches
    unready = [{"batch_ref": row["ref"], "batch_id": row["batch_id"]} for row in prepared.unready_batches]
    active_official_op_ids = prepared.official_scope.active_official_op_ids
    blockers = list(prepared.blockers)
    warnings = public_warnings(prepared, blocked=bool(prepared.blockers))
    blockers_by_op_ref = defaultdict(list)
    for item in blockers:
        op_ref = item.get("operation_ref")
        if op_ref:
            blockers_by_op_ref[op_ref].append(item)
    blocked_op_refs = {row["operation_ref"] for row in rows if row["status"] == "blocked"} | set(blockers_by_op_ref)
    public_tasks = [
        _public_task_row(
            row,
            blocked=row["operation_ref"] in blocked_op_refs,
            extra_blockers=blockers_by_op_ref.get(row["operation_ref"], ()),
        )
        for row in rows
    ]
    counts = result_counts(batches, public_tasks, no_route, unready, blocked_task_count=len(blocked_op_refs))
    run_blocked_reasons = [present_reason(issue("schedule_not_computed", "尚未生成排产结果。"))] + blockers
    included_refs = {row["batch_ref"] for row in rows if _is_participating_row(row, active_official_op_ids)}
    included = [
        {"batch_ref": row["ref"], "batch_id": row["batch_id"]} for row in batches if row["ref"] in included_refs
    ]
    excluded = [
        {
            "batch_ref": row["ref"],
            "batch_id": row["batch_id"],
            "reason": "这批没有可排的工序。具体原因见工序明细，或者这批还没生成工艺。",
        }
        for row in batches
        if row["ref"] not in included_refs
    ]
    window_start, window_end = preflight_window(prepared.run_input.dates)
    result: Dict[str, Any] = {
        "normalized_input": settings,
        "scope": {"source": "production", "batch_refs": settings["batch_refs"]},
        "selected_batch_refs": list(prepared.selected_batch_refs),
        "chassis_batch_refs": list(prepared.chassis_batch_refs),
        "effective_batch_refs": list(settings["batch_refs"]),
        "included_batches": included,
        "excluded_batches": excluded,
        "tasks": public_tasks,
        "counts": counts,
        "eligible_tasks": counts["eligible_tasks"],
        "auto_assign_required": counts["auto_assign_required"],
        "skipped_tasks": counts["skipped_tasks"],
        "blockers": blockers,
        "warnings": warnings,
        "ready_to_schedule": not blockers,
        "no_route_batches": [{"batch_ref": row["ref"], "batch_id": row["batch_id"]} for row in no_route],
        "unready_batches": unready,
        "effective_config": effective_config(settings, prepared.hold_window_spec),
        "config_scope": "single_run",
        "effective_start": window_start,
        "effective_end_exclusive": window_end,
        "effective_start_basis": "window_lower_bound_not_calendar_slot",
        "calendar_check": prepared.calendar_check,
        "run_blocked": True,
        "run_blocked_reasons": run_blocked_reasons,
    }
    if prepared.capacity_overview is not None:
        result["capacity_overview"] = prepared.capacity_overview
    result["run_options"] = prepared.run_options
    return result
