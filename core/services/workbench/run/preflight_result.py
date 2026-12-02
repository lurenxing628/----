"""Counts and public result assembly; no inferred scheduling feasibility."""

from core.models.workbench_preflight import issue, preflight_window, window_text
from core.services.workbench.facts.preflight_dependencies import material_deferred_ids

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


def result_counts(batches, rows, no_route, unready):
    counts = {key: sum(row["status"] == state for row in rows) for key, state in (
        ("ready_tasks", "eligible"), ("auto_assign_required", "auto_assign_required"), ("skipped_tasks", "skipped"),
        ("blocked_tasks", "blocked"), ("protected_tasks", "protected"))}
    counts.update(selected_batches=len(batches), selected_tasks=len(rows), no_route_batches=len(no_route), unready_batches=len(unready))
    counts["missing_resource_tasks"] = sum(any(item["code"] in _RESOURCE_GAP_CODES for item in row["issues"]) for row in rows)
    counts["eligible_tasks"] = counts["ready_tasks"] + counts["auto_assign_required"]
    counts["actual_fact_tasks"] = sum(row["has_execution_facts"] for row in rows)
    # 每行的 held 由排产检查逐行写入：None 表示不保留，否则是保留标记。
    counts["held_tasks"] = sum(row["held"] is not None for row in rows)
    counts["hold_window_tasks"] = sum(row["held"] is not None and row["held"]["basis"] == "hold_window" for row in rows)
    return counts


def result_blockers(rows, no_route, counts):
    blockers = []
    for row in rows:
        if row["status"] == "blocked" and any(item["code"] in _FIELD_GAP_CODES for item in row["issues"]):
            blockers.append(issue("operation_blocked", "这道工序有必填资料没填。请在下面的明细里补齐后重新检查。", operation_ref=row["operation_ref"], operation_code=row["operation_code"], batch_ref=row["batch_ref"]))
        if (row["status"] == "protected" and not row.get("external_execution_cycle")
                and (row["execution"]["execution_state"] != "complete" or row["execution"]["data_quality"] == "invalid")):
            blockers.append(issue("execution_review_required", "已开工工序的报工记录要先复核，暂时不能解除保护。请到现场记录核对。", operation_ref=row["operation_ref"], operation_code=row["operation_code"], batch_ref=row["batch_ref"]))
    blockers.extend(issue("route_not_generated", "这批还没有生成工艺。请到批次管理按工艺模板生成工序。", batch_ref=row["ref"], batch_id=row["batch_id"]) for row in no_route)
    if not counts["eligible_tasks"] and not any(row["status"] == "protected" and row.get("external_execution_cycle") for row in rows):
        blockers.append(issue("no_eligible_tasks", "当前选择范围里没有能排产的工序。请重新勾选批次，或先补齐缺的资料。"))
    return blockers


def result_warnings(settings, counts):
    warnings = [issue("calendar_not_evaluated", "基础资料检查通过后，排产计算将继续核对资源和班表。")]
    if not settings["ready_check"]:
        warnings.append(issue("ready_check_disabled", "这次没有检查齐套状态；原来的齐套记录不变。"))
    if counts["auto_assign_required"]:
        warnings.append(issue("auto_assign_not_evaluated", "待自动分配的工序只查了资料缺口，还没核对有没有可用的设备人员组合。"))
    return warnings


def adoption_warnings(settings, rows):
    """采用要把选中批次的工序全部排上，只有「按工序齐套」下明确等料的工序可以留待以后排（与候选采用同一口径）。

    其余本次跳过的工序会让这次结果只能查看、不能采用；按批次提醒，请用户先取消勾选或处理好跳过原因。
    """
    deferred = material_deferred_ids(rows, settings)
    skipped = {}
    for row in rows:
        if row["status"] == "skipped" and row["op_id"] not in deferred:
            skipped.setdefault(row["batch_id"], row["batch_ref"])
    return [issue("skipped_not_adoptable", "这批有工序本次跳过，排出的结果只能查看、不能采用：采用时选中批次的工序要全部排上。"
                  "要采用，请取消勾选这批，或先按工序明细处理好跳过原因，再重新检查。", batch_ref=ref, batch_id=batch_id)
            for batch_id, ref in sorted(skipped.items())]


def effective_config(settings, hold):
    keys = ("ready_check", "missing_resource_policy", "completed_policy", "material_strategy")
    return {**{key: settings[key] for key in keys}, "hold_window": window_text(hold[0]), "hold_window_source": hold[1]}


_INTERNAL_TASK_KEYS = ("op_id", "external_execution_cycle")


def _public_task_row(row):
    return {key: value for key, value in row.items() if key not in _INTERNAL_TASK_KEYS}


def summarize(settings, batches, rows, no_route, unready, dependency_reasons, notes, hold, *, dates):
    """hold 是本次不重排时段 ((开始, 结束) 或 None, 来源 explicit/default)，原样写进 effective_config；
    dates 是 settings 准入时定型的排产日期范围（``AdmittedRunInput.dates``）。"""
    counts = result_counts(batches, rows, no_route, unready)
    blockers = result_blockers(rows, no_route, counts)
    blockers.extend(dependency_reasons)
    warnings = result_warnings(settings, counts) + adoption_warnings(settings, rows) + notes
    included_refs = {row["batch_ref"] for row in rows if row["status"] in ("eligible", "auto_assign_required")
                     or (row["status"] == "protected" and row.get("external_execution_cycle"))}
    public_tasks = [_public_task_row(row) for row in rows]
    included = [{"batch_ref": row["ref"], "batch_id": row["batch_id"]} for row in batches if row["ref"] in included_refs]
    excluded = [{"batch_ref": row["ref"], "batch_id": row["batch_id"], "reason": "这批没有可排的工序。具体原因见工序明细，或者这批还没生成工艺。"}
                for row in batches if row["ref"] not in included_refs]
    window_start, window_end = preflight_window(dates)
    return {"normalized_input": settings, "scope": {"source": "production", "batch_refs": settings["batch_refs"]},
            "included_batches": included, "excluded_batches": excluded, "tasks": public_tasks, "counts": counts,
            "eligible_tasks": counts["eligible_tasks"], "auto_assign_required": counts["auto_assign_required"],
            "skipped_tasks": counts["skipped_tasks"], "blockers": blockers, "warnings": warnings,
            "no_route_batches": [{"batch_ref": row["ref"], "batch_id": row["batch_id"]} for row in no_route],
            "unready_batches": unready, "effective_config": effective_config(settings, hold), "config_scope": "single_run",
            "effective_start": window_start, "effective_end_exclusive": window_end, "effective_start_basis": "window_lower_bound_not_calendar_slot",
            "calendar_check": "not_evaluated",
            "run_blocked": True, "run_blocked_reasons": [issue("schedule_not_computed", "尚未生成排产结果。")] + blockers}
