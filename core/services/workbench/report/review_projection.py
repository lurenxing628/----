"""One ledger projection, one plan-finish cohort, no second completion reducer."""

from __future__ import annotations

from datetime import datetime

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.report.plan_labels import operation_label, planned_review_labels
from core.services.workbench.facts.execution_projection import EXECUTION_STATE_TEXT
from core.services.workbench.facts.execution_values import execution_deviation
from core.services.workbench.facts.export_cells import messages_text
from core.shared.local_datetime import us_to_datetime, us_to_iso

from .review_export_labels import export_labels
from .review_records import actual_resource, project_records, resource_directory
from .review_summary import hour_fields


def resource(facts, kind, key):
    if key is None:
        return {"ref": None, "label": "未填写"}
    return facts["resources"][kind][key]


def project_operation(row, projection, facts, as_of):
    """``row`` 是对照工序的计划基准行：计划起止、计划资源与完工偏差按它算；``task_ref`` / ``task_plan_ref`` 是
    跳转身份（工序仍在当前正式计划里就是当前计划的任务，批次整批结案退出后是它最后排入的那份计划的任务）。
    ``data_gaps`` 是缺口原因列表（汇总去重、详情警示用）；``data_gaps_text`` 是列表与两种下载共用的“数据缺口”格：
    有有效报工时写缺口原因，核过没有缺口写“无”；还没有有效报工时留空（报表范围只含有效工序、批次数量为正整数，
    这时不会有缺口原因）。"""
    gaps = [gap["message"] for gap in projection["data_gaps"]]
    report_count = len(projection["reports"])
    planned_end_dt = us_to_datetime(row["end_us"])
    confirmed_finish = projection["confirmed_finish"]
    deviation = execution_deviation(planned_end_dt, projection, as_of)
    batch = resource(facts, "batch", row["batch_id"])
    machine, operator = resource(facts, "machine", row["machine_id"]), resource(facts, "operator", row["operator_id"])
    status = projection["execution_state"]
    return {"operation_ref": projection["operation_ref"], "task_ref": row["task_ref"], "task_plan_ref": row["task_plan_ref"],
            "batch_ref": batch["ref"], "batch_label": batch["label"], "operation_label": operation_label(row),
            "operation_source": row["source"],
            "planned_start": us_to_iso(row["start_us"]), "planned_end": us_to_iso(row["end_us"]),
            "actual_start": projection["first_actual_start"],
            "confirmed_finish": confirmed_finish, "completion_basis": projection["completion_basis"],
            "execution_state": status,
            "execution_label": EXECUTION_STATE_TEXT[status],
            **{key: projection[key] for key in ("target_quantity", "target_basis", "known_completed_quantity", "remaining_quantity",
                "quantity_complete", "unknown_record_count", "records_complete", "data_quality")},
            "machine_ref": machine["ref"], "machine_label": machine["label"],
            "operator_ref": operator["ref"], "operator_label": operator["label"],
            **{key: deviation[key] for key in ("due", "complete", "unclosed", "late_open", "finish_late",
                                               "finish_deviation_minutes", "elapsed_since_planned_minutes")},
            "data_gaps": gaps, "data_gaps_text": messages_text(gaps) if report_count else "",
            "production_report_count": report_count}


def _resource_selected(scope, operation, projection):
    # 外协本来就不占本厂设备和人员：既不算「未填写」，旧记录里误填的设备人员也不算，与资源工时汇总同一口径。
    if operation["operation_source"] == "external":
        return False
    ref = None if scope.resource_ref == "unassigned" else scope.resource_ref
    field = scope.resource_type + "_ref"
    if operation[field] == ref:
        return True
    actual_field = "actual_" + field
    return any(report[actual_field] == ref for report in projection["reports"])


def _selected(scope, operation, projection, *, needle):
    if needle not in (operation["batch_label"] + " " + operation["operation_label"]).casefold():
        return False
    if scope.focus == "unreported":
        selected = operation["execution_state"] == "unreported"
    elif scope.focus == "data_gaps":
        selected = operation["data_quality"] != "complete"
    else:
        selected = scope.focus == "all" or bool(operation[scope.focus])
    return selected and (not scope.resource_ref or _resource_selected(scope, operation, projection))


def display_operation(operation, reports, directory):
    """工序行自己展示的工时合计与实际设备、人员，按这道工序的有效报工 ``reports`` 算。"""
    operation.update(hour_fields(reports))
    for kind in ("machine", "operator"):
        refs = list(dict.fromkeys(report["actual_" + kind + "_ref"] for report in reports
                                  if report["actual_" + kind + "_ref"] is not None))
        resolved = [actual_resource(directory, kind, ref) for ref in refs]
        actual = resolved[0] if len(resolved) == 1 else actual_resource(directory, kind, None)
        operation.update({"actual_" + kind + "_ref": actual["ref"], "actual_" + kind + "_refs": refs,
            "actual_" + kind + "_label": " / ".join(item["label"] for item in resolved) or actual["label"]})


def project_cohort(facts, as_of: datetime):
    """筛选命中的工序，各带自己的台账投影（有效报工在 ``projection["reports"]``）。工序行的工时合计与实际资源、
    逐次报工展示行都由调用方按专题要用的列另行装配。"""
    needle = facts["scope"].query.strip().casefold()
    projections = facts["ledger"]["projections"]
    cohort = []
    for row in facts["rows"]:
        projection = projections[row["operation_ref"]]
        operation = project_operation(row, projection, facts, as_of)
        if _selected(facts["scope"], operation, projection, needle=needle):
            cohort.append((operation, projection))
    return cohort


def cohort_reports(cohort):
    """筛中工序的全部有效报工：摘要按它数逐次报工、合计工时。"""
    return [report for _, projection in cohort for report in projection["reports"]]


def cohort_records(cohort, directory):
    """筛中工序的逐次报工展示行（带批次、工序名和实际设备人员名）：报工专题的行，也是设备、人员工时的汇总来源。"""
    return [record for operation, projection in cohort for record in project_records(projection, operation, directory)]


def project_export_rows(operations, plan_rows):
    """正式执行复盘 XLSX 的整行标签：只给导出命中的工序，按它们的计划行现算。"""
    by_operation = {row["operation_ref"]: row for row in plan_rows}
    return [export_labels(planned_review_labels(by_operation[operation["operation_ref"]]), operation)
            for operation in operations]


def project_detail(facts, as_of: datetime):
    """``facts`` 只按这道工序读：至多一行计划和它的一份台账投影。"""
    needle = facts["scope"].query.strip().casefold()
    if facts["rows"]:
        (row,) = facts["rows"]
        projection = facts["ledger"]["projections"][row["operation_ref"]]
        operation = project_operation(row, projection, facts, as_of)
        if _selected(facts["scope"], operation, projection, needle=needle):
            directory = resource_directory(facts)
            display_operation(operation, projection["reports"], directory)
            return {"operation": operation, "records": project_records(projection, operation, directory)}
    raise WorkbenchCommandRejected("entity_not_found", "这道工序不在当前筛选结果里，详情没有打开。请调整筛选条件后重新点这一行。", 404)
