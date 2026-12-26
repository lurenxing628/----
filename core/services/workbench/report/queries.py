"""Five report topics and review share one cohort and snapshot timestamp."""

from __future__ import annotations

from datetime import datetime
from typing import AbstractSet, Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from core.models.workbench_execution import ProductionReport

from .columns import REPORT_TOPICS
from .compact_facts import ReportAnalyticsRecord
from .exports import ensure_export_size
from .review_projection import (
    ScopedOperation,
    cohort_records,
    cohort_reports,
    display_operation,
    project_cohort,
    project_detail,
    project_resource_rows,
    project_resource_topic,
)
from .review_records import project_record_row
from .review_summary import charts, insights, insights_from_summary, summary

PROVENANCE = "各工序最新一次计划安排与报工记录（逐次报工与更正）"
GAPS = [
    "计划开工、计划完工和完工偏差按每道工序最新一次计划安排对照；重排和批次结案不会抹掉原计划。",
    "执行状态与累计数量按报工记录统计。",
    "晚完工指实际完工比计划晚超过 10 分钟。工时缺项在明细中标注为待补。",
    "报工时间按现场记录。",
]
_RESOURCE_KIND_BY_SOURCE = {"machines": "machine", "people": "operator"}


def _operations(facts, cohort, topic: str):
    """筛中的工序行。工序完成情况专题的列与排序要三种工时、正式执行复盘的整行标签要实际设备人员，只这个专题按
    当前生效的有效报工装配；数据完整性专题只用计数与缺口，其余专题只拿工序做摘要、图表和数据缺口。"""
    if topic == "delivery":
        directory = facts["resource_directory"]
        for entry in cohort:
            display_operation(entry.operation, entry.reports, directory, all_reports=entry.projection.reports)
    return [entry.operation for entry in cohort]


def _scope_gaps(operations):
    return GAPS + list(dict.fromkeys(gap for operation in operations for gap in operation["data_gaps"]))


def _scope_labels(facts, operations):
    """筛选范围里选中的批次、资源在页面已选条件摘要里显示的字：批次号取命中工序，资源名称取这次读出的资源目录，
    未分配写“未填写”；没选的不出现。命中为空时这份导出随后被拒、不写筛选范围，就不解析。"""
    scope, labels = facts["scope"], {}
    if not operations:
        return labels
    directory = facts["resource_directory"]
    if scope.batch_ref is not None:
        labels["batch_ref"] = operations[0]["batch_label"]
    if scope.resource_ref is not None:
        labels["resource_ref"] = (
            "未填写"
            if scope.resource_ref == "unassigned"
            else directory[scope.resource_type][scope.resource_ref]["label"]
        )
    for field_name, kind, ref in (
        ("actual_machine_ref", "machine", scope.actual_machine_ref),
        ("actual_operator_ref", "operator", scope.actual_operator_ref),
    ):
        if ref is not None:
            labels[field_name] = "未填写" if ref == "unassigned" else directory[kind][ref]["label"]
    return labels


RecordHydrator = Callable[[AbstractSet[str]], Mapping[str, ProductionReport]]


def _operation_sort_getter(cohort: Sequence[ScopedOperation], page) -> Optional[Callable[[Dict[str, Any], str], Any]]:
    if page.sort != "finish_deviation_minutes":
        return None
    raw_finish_by_op = {entry.operation["operation_ref"]: entry.finish_deviation_us for entry in cohort}

    def getter(row: Dict[str, Any], _field: str) -> Any:
        return raw_finish_by_op[row["operation_ref"]]

    return getter


def _record_sort_value(item: Tuple[ScopedOperation, ReportAnalyticsRecord, int], field: str) -> Any:
    entry, report, _ = item
    if field == "event_time":
        return report.event_time_us
    if field == "batch_label":
        return entry.operation["batch_label"]
    if field == "completed_quantity":
        return report.completed_quantity
    if field == "effective_processing_hours":
        return report.effective_processing_hours
    raise KeyError(field)


def _page_compact_records(
    cohort: Sequence[ScopedOperation], page
) -> Tuple[List[Tuple[ScopedOperation, Any, int]], Dict[str, Any]]:
    """在轻量紧凑报工条目上完成页码校验、稳定排序与当前页切片，不页前全量物化公开行。"""
    items = [
        (entry, report, projection_index) for entry in cohort for projection_index, report in enumerate(entry.reports)
    ]
    return page.apply(items, key_getter=_record_sort_value)


def report_workspace(
    facts,
    as_of: datetime,
    topic: str,
    page,
    *,
    include_analytics: bool = True,
    hydrate_records: Optional[RecordHydrator] = None,
):
    """基于 ``project_report_facts`` 产出的时间无关只读事实 ``facts``，按本次 ``as_of``、``topic`` 与 ``page``
    在内存中完成过滤、稳定排序与当前页切片并组装分页信封，绝不原地修改 ``facts``。报工记录专题在轻量紧凑条目上
    切片后，若传入 ``hydrate_records`` 回调，由该回调按当前页主键窄查补齐宽展示字段；正式执行复盘目录只消费
    工序页、摘要与缺口，传 ``include_analytics=False`` 跳过不消费的整窗选项、趋势图与资源副表。"""
    spec = REPORT_TOPICS[topic]
    cohort = project_cohort(facts, as_of)
    operations = _operations(facts, cohort, topic)
    if include_analytics:
        directory = facts["resource_directory"]
        focus = facts["scope"].focus
        resources = {}
        active_resource_projection = None
        for source, kind in _RESOURCE_KIND_BY_SOURCE.items():
            if spec.row_source == source:
                active_resource_projection = project_resource_topic(cohort, directory, kind, focus=focus)
                resources[source] = active_resource_projection.rows
            else:
                resources[source] = project_resource_rows(cohort, directory, kind, focus=focus)
        if spec.row_source == "records":
            page_entries, pagination = _page_compact_records(cohort, page)
            if page_entries:
                assert hydrate_records is not None
                page_report_refs = {report.report_ref for _, report, _ in page_entries}
                hydrated = hydrate_records(page_report_refs)
                visible = [
                    project_record_row(
                        entry.operation,
                        directory,
                        hydrated[report.report_ref],
                        entry.report_gaps,
                        projection_index,
                    )
                    for entry, report, projection_index in page_entries
                ]
            else:
                visible = []
            summary_data = summary(cohort, cohort_reports(cohort))
            chart_insights = insights_from_summary(summary_data)
        elif active_resource_projection is not None:
            visible, pagination = page.apply(active_resource_projection.rows)
            summary_data = summary(active_resource_projection.entries, active_resource_projection.reports)
            chart_insights = insights(cohort, cohort_reports(cohort))
        else:
            visible, pagination = page.apply(operations, key_getter=_operation_sort_getter(cohort, page))
            summary_data = summary(cohort, cohort_reports(cohort))
            chart_insights = insights_from_summary(summary_data)
    else:
        visible, pagination = page.apply(operations, key_getter=_operation_sort_getter(cohort, page))
        summary_data = summary(cohort, cohort_reports(cohort))
    result = {
        "plan": dict(facts["plan"]),
        "scope": facts["scope"].scope(),
        "topic": topic,
        "provenance": PROVENANCE,
        "time_scope": {"selection": "plan_finish_date", "boundary": "inclusive_dates", "time_basis": "factory_local"},
        "rows": visible,
        "page": pagination,
        "data_gaps": _scope_gaps(operations),
        "summary": summary_data,
        "capabilities": {
            "state": "partial" if any(row["data_quality"] != "complete" for row in operations) else "complete",
        },
    }
    if include_analytics:
        choices = facts["choices"]
        result["charts"] = charts(cohort, as_of, chart_insights)
        result["resources"] = resources
        result["choices"] = {
            kind: [
                {key: value for key, value in row.items() if key != "business_code"}
                for row in sorted(values.values(), key=lambda row: row["label"])
            ]
            for kind, values in choices.items()
        }
    return result


def report_export_cohort(facts, as_of: datetime, topic: str, page, *, include_summary: bool):
    """读事务外：复用页码校验与全量排序产出导出集合与导出元数据（不切片可见页、不组装分页信封）。
    只装配这个专题导出列要用的内容：以工序为行的专题不构造逐次报工展示行，资源 CSV 导出不构造冗余的工序/报工汇总集合。"""
    spec = REPORT_TOPICS[topic]
    cohort = project_cohort(facts, as_of)
    operations = _operations(facts, cohort, topic)
    records = None
    resource_projection = None
    key_getter = None
    if spec.row_source == "operations":
        rows = operations
        key_getter = _operation_sort_getter(cohort, page)
    elif spec.row_source == "records":
        records = cohort_records(cohort, facts["resource_directory"])
        rows = records
    elif include_summary:
        resource_projection = project_resource_topic(
            cohort,
            facts["resource_directory"],
            _RESOURCE_KIND_BY_SOURCE[spec.row_source],
            focus=facts["scope"].focus,
        )
        rows = resource_projection.rows
    else:
        rows = project_resource_rows(
            cohort,
            facts["resource_directory"],
            _RESOURCE_KIND_BY_SOURCE[spec.row_source],
            focus=facts["scope"].focus,
        )
    prechecked = facts["export_row_count"]
    row_count = prechecked if prechecked is not None else ensure_export_size(len(rows))
    ordered = page.order(rows, key_getter=key_getter)
    export_meta = {
        "plan": dict(facts["plan"]),
        "scope": facts["scope"].scope(),
        "topic": topic,
        "provenance": PROVENANCE,
        "data_gaps": _scope_gaps(operations),
        "scope_labels": _scope_labels(facts, operations),
    }
    if topic == "records":
        directory = facts["resource_directory"]
        export_meta["resource_codes"] = {
            kind: {ref: entry["business_code"] for ref, entry in directory[kind].items()}
            for kind in ("machine", "operator")
        }
    if include_summary:
        # 资源工时专题消费同源资源轴覆盖的自制工序与入选桶报工；其余专题取筛选工序的有效报工。
        if resource_projection is not None:
            summary_entries, summary_reports = resource_projection.entries, resource_projection.reports
        else:
            summary_entries = cohort
            summary_reports = cohort_reports(cohort)
        export_meta["summary"] = summary(summary_entries, summary_reports)
    return export_meta, ordered, row_count


def report_detail(facts, as_of: datetime):
    """``facts`` 是按一道工序投影出的只读事实（``WorkbenchReportFacts.read`` 传了 ``operation_ref``）。"""
    return {"plan": dict(facts["plan"]), "detail": project_detail(facts, as_of)}
