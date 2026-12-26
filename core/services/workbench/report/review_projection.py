"""One ledger projection, one plan-finish cohort, no second completion reducer."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_execution_input import processing_hours_apply
from core.services.execution.quality import classify_quality
from core.services.report.plan_labels import operation_label, planned_review_labels
from core.services.workbench.facts.execution_projection import EXECUTION_STATE_TEXT
from core.services.workbench.facts.execution_values import execution_deviation_with_raw
from core.services.workbench.facts.export_cells import messages_text
from core.shared.local_datetime import datetime_to_us, us_to_iso

from .compact_facts import ReportFactRecord, ReportGap, ReportPlanRow, ReportProjection
from .review_export_labels import export_labels
from .review_records import NOT_APPLICABLE_RESOURCE, actual_resource, project_records
from .review_summary import hour_fields


class ScopedCompleteness(NamedTuple):
    """一道工序在当前生效报工集 R(o, S) 下的完整性投影。"""

    records_complete: bool
    data_quality: str
    data_gaps: List[str]
    data_gaps_text: str


class ScopedOperation(NamedTuple):
    """一道筛中工序的整道投影、分离后的缺口索引、原始微秒偏差与当前实际资源钻取下生效的报工子集。"""

    operation: Dict[str, Any]
    projection: ReportProjection
    reports: Sequence[ReportFactRecord]
    operation_gaps: Tuple[ReportGap, ...]
    report_gaps: Dict[str, List[ReportGap]]
    finish_deviation_us: Optional[int]
    elapsed_since_planned_us: Optional[int]


def resource(facts, kind, key):
    if key is None:
        return {"ref": None, "label": "未填写"}
    return facts["resources"][kind][key]


def _partition_gaps(projection: ReportProjection) -> Tuple[Tuple[ReportGap, ...], Dict[str, List[ReportGap]]]:
    """一次分离整道工序级缺口与按 report_ref 索引的报工级缺口。"""
    operation_gaps: List[ReportGap] = []
    report_gaps: Dict[str, List[ReportGap]] = {}
    for gap in projection.data_gaps:
        if gap.report_ref is None:
            operation_gaps.append(gap)
        else:
            report_gaps.setdefault(gap.report_ref, []).append(gap)
    return tuple(operation_gaps), report_gaps


def scoped_completeness(
    operation_gaps: Sequence[ReportGap],
    report_gaps: Dict[str, List[ReportGap]],
    reports: Sequence[ReportFactRecord],
) -> ScopedCompleteness:
    """按当前生效报工集 R(o, S) 计算完整性：生效缺口 = 工序级缺口 ∪ R(o, S) 内报工级缺口；
    ``records_complete`` 按当前子集非空且各条均无报工级缺口判定；``data_gaps_text`` 在有报工时写缺口或“无”，
    无报工时留空。"""
    scoped_gaps: List[ReportGap] = list(operation_gaps)
    has_incomplete_report = False
    for report in reports:
        gaps = report_gaps.get(report.report_ref)
        if gaps:
            has_incomplete_report = True
            scoped_gaps.extend(gaps)
    gap_messages = [gap.message for gap in scoped_gaps]
    records_complete = bool(reports) and not has_incomplete_report
    quality = classify_quality(
        [{"code": gap.code} for gap in scoped_gaps] if scoped_gaps else (),
        has_records=bool(reports),
    )
    return ScopedCompleteness(
        records_complete=records_complete,
        data_quality=quality,
        data_gaps=gap_messages,
        data_gaps_text=messages_text(gap_messages) if reports else "",
    )


def focus_matches(focus: str, operation, data_quality: str) -> bool:
    if focus == "unreported":
        return operation["execution_state"] == "unreported"
    if focus == "data_gaps":
        return data_quality != "complete"
    return focus == "all" or bool(operation[focus])


def _build_operation(
    row: ReportPlanRow,
    projection: ReportProjection,
    batch,
    op_label,
    machine,
    operator,
    as_of_us: int,
    as_of_iso: str,
    *,
    reports: Sequence[ReportFactRecord],
    completeness: ScopedCompleteness,
):
    """``row`` 是对照工序的计划基准行：计划起止、计划资源与完工偏差按它算；``task_ref`` / ``task_plan_ref`` 是
    跳转身份（工序仍在当前正式计划里就是当前计划的任务，批次整批结案退出后是它最后排入的那份计划的任务）。
    整道完工状态、累计合格数与剩余量沿用整道投影；报工计数、``records_complete``、``data_quality``、``data_gaps``
    与 ``data_gaps_text`` 一次性按当前生效报工集 ``reports`` 交付。"""
    status = projection.execution_state
    deviation, finish_us, elapsed_us = execution_deviation_with_raw(
        row.end_us,
        projection.confirmed_finish_us,
        status,
        as_of_us,
        as_of_iso,
    )
    actual_start = None if projection.first_actual_start_us is None else us_to_iso(projection.first_actual_start_us)
    confirmed_finish = None if projection.confirmed_finish_us is None else us_to_iso(projection.confirmed_finish_us)
    operation = {
        "operation_ref": projection.operation_ref,
        "task_ref": row.task_ref,
        "task_plan_ref": row.task_plan_ref,
        "batch_ref": batch["ref"],
        "batch_label": batch["label"],
        "operation_label": op_label,
        "operation_source": row.source,
        "processing_hours_applicable": processing_hours_apply(row.source),
        # 外协供应商的永久编号与名称都取这一版计划基准行冻结的值（没记供应商时都是 None）：排产后供应商改名，
        # 这里仍是冻结的旧名。
        "supplier_ref": row.supplier_ref,
        "supplier_label": row.supplier_label,
        "planned_start": us_to_iso(row.start_us),
        "planned_end": us_to_iso(row.end_us),
        "actual_start": actual_start,
        "confirmed_finish": confirmed_finish,
        "completion_basis": projection.completion_basis,
        "execution_state": status,
        "execution_label": EXECUTION_STATE_TEXT[status],
        "target_quantity": projection.target_quantity,
        "target_basis": projection.target_basis,
        "known_completed_quantity": projection.known_completed_quantity,
        "remaining_quantity": projection.remaining_quantity,
        "quantity_complete": projection.quantity_complete,
        "unknown_record_count": projection.unknown_record_count,
        "records_complete": completeness.records_complete,
        "data_quality": completeness.data_quality,
        "machine_ref": machine["ref"],
        "machine_label": machine["label"],
        "operator_ref": operator["ref"],
        "operator_label": operator["label"],
        **{
            key: deviation[key]
            for key in (
                "due",
                "complete",
                "unclosed",
                "late_open",
                "finish_late",
                "finish_deviation_minutes",
                "elapsed_since_planned_minutes",
            )
        },
        "data_gaps": completeness.data_gaps,
        "data_gaps_text": completeness.data_gaps_text,
        "production_report_count": len(reports),
    }
    return operation, finish_us, elapsed_us


def _resource_selected(
    scope,
    source: str,
    planned_machine_ref,
    planned_operator_ref,
    all_reports: Sequence[ReportFactRecord],
):
    # 外协本来就不占本厂设备和人员：既不算「未填写」，旧记录里误填的设备人员也不算，与资源工时汇总同一口径。
    if source == "external":
        return False
    ref = None if scope.resource_ref == "unassigned" else scope.resource_ref
    if scope.resource_type == "machine":
        if planned_machine_ref == ref:
            return True
        return any(report.actual_machine_ref == ref for report in all_reports)
    if planned_operator_ref == ref:
        return True
    return any(report.actual_operator_ref == ref for report in all_reports)


def _scope_operation(
    scope,
    row: ReportPlanRow,
    projection: ReportProjection,
    facts,
    as_of_us: int,
    as_of_iso: str,
    *,
    needle,
) -> Optional[ScopedOperation]:
    """一次完成搜索、关联资源、正交 actual_machine_ref × actual_operator_ref 交集裁剪、
    生效缺口与完整性计算及 focus 判定，确保列表、详情、柱图与导出共享同一报工集与完整性投影。"""
    batch = resource(facts, "batch", row.batch_id)
    op_label = operation_label(row)
    if needle not in (batch["label"] + " " + op_label).casefold():
        return None
    all_reports = projection.reports
    if scope.actual_machine_ref is None and scope.actual_operator_ref is None:
        matched: Sequence[ReportFactRecord] = all_reports
    else:
        if row.source == "external":
            return None
        matched = all_reports
        if scope.actual_machine_ref is not None:
            machine_target = None if scope.actual_machine_ref == "unassigned" else scope.actual_machine_ref
            matched = [report for report in matched if report.actual_machine_ref == machine_target]
        if scope.actual_operator_ref is not None:
            operator_target = None if scope.actual_operator_ref == "unassigned" else scope.actual_operator_ref
            matched = [report for report in matched if report.actual_operator_ref == operator_target]
        if not matched:
            return None
    if row.source == "external":
        machine = operator = NOT_APPLICABLE_RESOURCE
    else:
        machine = resource(facts, "machine", row.machine_id)
        operator = resource(facts, "operator", row.operator_id)
    if scope.resource_ref and not _resource_selected(scope, row.source, machine["ref"], operator["ref"], all_reports):
        return None
    operation_gaps, report_gaps = _partition_gaps(projection)
    completeness = scoped_completeness(operation_gaps, report_gaps, matched)
    operation, finish_us, elapsed_us = _build_operation(
        row,
        projection,
        batch,
        op_label,
        machine,
        operator,
        as_of_us,
        as_of_iso,
        reports=matched,
        completeness=completeness,
    )
    if not focus_matches(scope.focus, operation, completeness.data_quality):
        return None
    return ScopedOperation(operation, projection, matched, operation_gaps, report_gaps, finish_us, elapsed_us)


def display_operation(
    operation,
    reports: Sequence[ReportFactRecord],
    directory,
    *,
    all_reports: Sequence[ReportFactRecord],
):
    """工序行自己展示的工时合计与实际设备、人员。自制工序按这道工序当前生效的有效报工 ``reports`` 算：实际设备、
    人员按报工去重保序。外协工序不计有效工时，工时合计为空、没有待补；它也不占本厂设备和人员，实际设备、人员与
    计划资源、逐次报工行同一个“不适用”（没有编号），不按报工算，也不写成“未填写”。钻取裁剪后若生效报工少于整道
    报工（必为自制子集），附带整道工时上下文。"""
    operation.update(hour_fields(reports if operation["processing_hours_applicable"] else ()))
    if len(reports) < len(all_reports):
        operation["operation_hours_context"] = {
            "report_count": len(all_reports),
            **hour_fields(all_reports),
        }
    external = operation["operation_source"] == "external"
    for kind in ("machine", "operator"):
        if external:
            refs, resolved, actual = [], [], NOT_APPLICABLE_RESOURCE
        else:
            raw_refs = (
                (report.actual_machine_ref for report in reports)
                if kind == "machine"
                else (report.actual_operator_ref for report in reports)
            )
            refs = list(dict.fromkeys(ref for ref in raw_refs if ref is not None))
            resolved = [actual_resource(directory, kind, ref) for ref in refs]
            actual = resolved[0] if len(resolved) == 1 else actual_resource(directory, kind, None)
        operation.update(
            {
                "actual_" + kind + "_ref": actual["ref"],
                "actual_" + kind + "_refs": refs,
                "actual_" + kind + "_label": "、".join(item["label"] for item in resolved) or actual["label"],
            }
        )


def project_cohort(facts, as_of: datetime) -> List[ScopedOperation]:
    """筛选命中的工序，各带自己的整道台账投影、分离缺口索引与当前钻取生效的报工子集。工序行的工时合计与实际资源、
    逐次报工展示行都由调用方按专题要用的列另行装配。"""
    needle = facts["scope"].query.strip().casefold()
    as_of_us, as_of_iso = datetime_to_us(as_of), as_of.isoformat()
    cohort = []
    for row, projection in zip(facts["rows"], facts["projections"]):
        entry = _scope_operation(facts["scope"], row, projection, facts, as_of_us, as_of_iso, needle=needle)
        if entry is not None:
            cohort.append(entry)
    return cohort


def cohort_reports(cohort):
    """筛中工序当前生效的全部有效报工：摘要按它数逐次报工、合计工时。"""
    return [report for entry in cohort for report in entry.reports]


def cohort_records(cohort, directory):
    """筛中工序的逐次报工展示行（带批次、工序名和实际设备人员名）：报工专题的行。"""
    return [
        record
        for entry in cohort
        for record in project_records(entry.operation, directory, entry.reports, entry.report_gaps)
    ]


class ResourceProjection(NamedTuple):
    """一个实际资源轴（设备或人员）分桶后的明细行、覆盖的自制工序条目集（去重保序）与全部入选桶报工。"""

    rows: List[Dict[str, Any]]
    entries: List[ScopedOperation]
    reports: List[ReportFactRecord]


def _iter_resource_buckets(cohort: Sequence[ScopedOperation], kind: str, *, focus: str):
    """按点击每根实际资源柱后的目标范围同一条规则分桶：外协不占本厂设备和人员；
    对每道自制工序，仅当该资源桶的生效报工子集 R(o, S_k) 在当前 focus 下仍入选时才产出。"""
    use_machine = kind == "machine"
    for entry in cohort:
        operation = entry.operation
        if operation["operation_source"] == "external":
            continue
        by_key: Dict[Optional[str], List[ReportFactRecord]] = {}
        for report in entry.reports:
            key = report.actual_machine_ref if use_machine else report.actual_operator_ref
            by_key.setdefault(key, []).append(report)
        for key, bucket_reports in by_key.items():
            completeness = scoped_completeness(entry.operation_gaps, entry.report_gaps, bucket_reports)
            if focus_matches(focus, operation, completeness.data_quality):
                yield entry, key, bucket_reports


def _accumulate_resource_bucket(buckets, directory, kind: str, key, operation, bucket_reports):
    bucket = buckets.get(key)
    if bucket is None:
        res = actual_resource(directory, kind, key)
        bucket = {
            "resource_ref": res["ref"],
            "resource_label": res["label"],
            "operations": 0,
            "batches": set(),
            "reports": [],
        }
        buckets[key] = bucket
    bucket["operations"] += 1
    bucket["batches"].add(operation["batch_ref"])
    bucket["reports"].extend(bucket_reports)


def _finalize_resource_rows(buckets) -> List[Dict[str, Any]]:
    return [
        {
            "resource_ref": bucket["resource_ref"],
            "resource_label": bucket["resource_label"],
            "operations": bucket["operations"],
            "batches": len(bucket["batches"]),
            "production_reports": len(bucket["reports"]),
            **hour_fields(bucket["reports"]),
        }
        for bucket in buckets.values()
    ]


def project_resource_rows(
    cohort: Sequence[ScopedOperation], directory, kind: str, *, focus: str
) -> List[Dict[str, Any]]:
    """仅需资源桶明细行（柱图副轴与资源 CSV 导出）时调用，不构造多余的工序/报工汇总集合。"""
    buckets: Dict[Optional[str], Dict[str, Any]] = {}
    for entry, key, bucket_reports in _iter_resource_buckets(cohort, kind, focus=focus):
        _accumulate_resource_bucket(buckets, directory, kind, key, entry.operation, bucket_reports)
    return _finalize_resource_rows(buckets)


def project_resource_topic(
    cohort: Sequence[ScopedOperation], directory, kind: str, *, focus: str
) -> ResourceProjection:
    """资源专题当前轴与 XLSX 导出调用：一次交出桶行与同源覆盖的自制工序条目集、入选桶报工集，
    确保柱图、资源专题页头/表格与 XLSX 摘要和明细逐项相等。"""
    buckets: Dict[Optional[str], Dict[str, Any]] = {}
    included_entries: Dict[str, ScopedOperation] = {}
    included_reports: List[ReportFactRecord] = []
    for entry, key, bucket_reports in _iter_resource_buckets(cohort, kind, focus=focus):
        _accumulate_resource_bucket(buckets, directory, kind, key, entry.operation, bucket_reports)
        included_entries.setdefault(entry.operation["operation_ref"], entry)
        included_reports.extend(bucket_reports)
    return ResourceProjection(
        rows=_finalize_resource_rows(buckets),
        entries=list(included_entries.values()),
        reports=included_reports,
    )


def project_export_rows(operations, plan_rows: Sequence[ReportPlanRow]):
    """正式执行复盘 XLSX 的整行标签：只给导出命中的工序，按它们的计划行现算。"""
    by_operation = {row.operation_ref: row for row in plan_rows}
    for operation in operations:
        yield export_labels(planned_review_labels(by_operation[operation["operation_ref"]]), operation)


def project_detail(facts, as_of: datetime):
    """``facts`` 只按这道工序读：至多一行计划和它的一份台账投影。"""
    needle = facts["scope"].query.strip().casefold()
    if facts["rows"]:
        (row,) = facts["rows"]
        (projection,) = facts["projections"]
        as_of_us, as_of_iso = datetime_to_us(as_of), as_of.isoformat()
        entry = _scope_operation(facts["scope"], row, projection, facts, as_of_us, as_of_iso, needle=needle)
        if entry is not None:
            directory = facts["resource_directory"]
            display_operation(entry.operation, entry.reports, directory, all_reports=projection.reports)
            return {
                "operation": entry.operation,
                "records": project_records(entry.operation, directory, entry.reports, entry.report_gaps),
            }
    raise WorkbenchCommandRejected(
        "entity_not_found", "这道工序不在当前筛选结果里，请刷新列表或调整筛选条件后重新选择。", 404
    )
