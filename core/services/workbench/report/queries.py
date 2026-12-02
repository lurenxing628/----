"""Five report topics and review share one cohort and snapshot timestamp."""

from __future__ import annotations

from datetime import datetime

from .columns import REPORT_TOPICS
from .exports import ensure_export_size
from .facts import project_report_facts
from .review_projection import cohort_records, cohort_reports, display_operation, project_cohort, project_detail
from .review_records import resource_directory
from .review_summary import charts, resource_rows, summary

PROVENANCE = "各工序最新一次计划安排与报工记录（逐次报工与更正）"
GAPS = ["计划开工、计划完工和完工偏差按每道工序最新一次计划安排对照；重排和批次结案不会抹掉原计划。",
        "执行状态与累计数量按报工记录统计。",
        "晚完成指实际完工比计划晚超过 10 分钟。工时缺项在明细中标注为待补。",
        "报工使用工厂当地时间。"]
_RESOURCE_KIND_BY_SOURCE = {"machines": "machine", "people": "operator"}


def _operations(facts, cohort, topic: str):
    """筛中的工序行。工序完成情况专题的列与排序要三种工时、正式执行复盘的整行标签要实际设备人员，只这个专题按
    有效报工装配；数据完整性专题只用计数与缺口，其余专题只拿工序做摘要、图表和数据缺口。"""
    if topic == "delivery":
        directory = resource_directory(facts)
        for operation, projection in cohort:
            display_operation(operation, projection["reports"], directory)
    return [operation for operation, _ in cohort]


def _scope_gaps(operations):
    return GAPS + list(dict.fromkeys(gap for operation in operations for gap in operation["data_gaps"]))


def _scope_labels(facts, operations):
    """筛选范围里选中的批次、资源在页面已选条件摘要里显示的字：批次号取命中工序，资源名称取这次读出的资源目录，
    未分配写“未填写”；没选的不出现。命中为空时这份导出随后被拒、不写筛选范围，就不解析。"""
    scope, labels = facts["scope"], {}
    if not operations:
        return labels
    if scope.batch_ref is not None:
        labels["batch_ref"] = operations[0]["batch_label"]
    if scope.resource_ref is not None:
        labels["resource_ref"] = ("未填写" if scope.resource_ref == "unassigned"
                                  else resource_directory(facts)[scope.resource_type][scope.resource_ref]["label"])
    return labels


def report_workspace(read, as_of: datetime, topic: str, page):
    """读事务外：``read`` 是 ``WorkbenchReportFacts.read`` 在读事务里装好的事实，这里投影并组装工作区可见页与分页信封。"""
    spec = REPORT_TOPICS[topic]
    facts = project_report_facts(read)
    cohort = project_cohort(facts, as_of)
    operations = _operations(facts, cohort, topic)
    # 工作区每个专题都带设备、人员工时，逐次报工展示行总要装配；每笔有效报工恰产一行、工时原样，摘要也直接按它算。
    records = cohort_records(cohort, resource_directory(facts))
    resources = {source: resource_rows(records, kind) for source, kind in _RESOURCE_KIND_BY_SOURCE.items()}
    visible, pagination = page.apply({"operations": operations, "records": records, **resources}[spec.row_source])
    choices = facts["choices"]
    return {
        "plan": facts["plan"],
        "scope": facts["scope"].scope(),
        "topic": topic,
        "provenance": PROVENANCE,
        "time_scope": {"selection": "plan_finish_date", "boundary": "inclusive_dates", "time_basis": "factory_local"},
        "rows": visible,
        "page": pagination,
        "data_gaps": _scope_gaps(operations),
        "summary": summary(operations, records),
        "charts": charts(operations, as_of),
        "resources": resources,
        "capabilities": {
            "state": "partial" if any(row["data_quality"] != "complete" for row in operations) else "complete",
        },
        "choices": {kind: sorted(values.values(), key=lambda row: row["label"]) for kind, values in choices.items()},
    }


def report_export_cohort(read, as_of: datetime, topic: str, page, *, include_summary: bool):
    """读事务外：复用页码校验与全量排序产出导出集合与导出元数据（不切片可见页、不组装分页信封）。
    只装配这个专题导出列要用的内容：以工序为行的专题不构造逐次报工展示行。"""
    spec = REPORT_TOPICS[topic]
    facts = project_report_facts(read)
    cohort = project_cohort(facts, as_of)
    operations = _operations(facts, cohort, topic)
    records = None
    if spec.row_source == "operations":
        rows = operations
    else:
        records = cohort_records(cohort, resource_directory(facts))
        rows = records if spec.row_source == "records" else resource_rows(records, _RESOURCE_KIND_BY_SOURCE[spec.row_source])
    prechecked = facts["export_decision"]
    decision = prechecked if prechecked is not None else (ensure_export_size(len(rows)) if rows else None)
    ordered = page.order(rows)
    export_meta = {
        "plan": facts["plan"],
        "scope": facts["scope"].scope(),
        "topic": topic,
        "provenance": PROVENANCE,
        "data_gaps": _scope_gaps(operations),
        "scope_labels": _scope_labels(facts, operations),
    }
    if include_summary:
        # 有逐次报工展示行的专题直接用它算摘要；以工序为行的专题没有构造展示行，直接取这些工序的有效报工。
        export_meta["summary"] = summary(operations, cohort_reports(cohort) if records is None else records)
    return export_meta, ordered, decision


def report_detail(read, as_of: datetime):
    """``read`` 是按一道工序读出的事实（``WorkbenchReportFacts.read`` 传了 ``operation_ref``），在读事务外投影。"""
    facts = project_report_facts(read)
    return {"plan": facts["plan"], "detail": project_detail(facts, as_of)}
