"""Existing report calculations and exporters, preserving their distinct scopes."""

from __future__ import annotations

from datetime import datetime
from types import MappingProxyType
from typing import Any, Dict, Mapping, Optional

from core.infrastructure.wire_codec import (
    DLV_OVERDUE_ACTUAL,
    DLV_OVERDUE_PLANNED,
)
from core.models.report_export import ReportExport
from core.models.resource_identity import resource_display_label
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_plan_scope import PlanReadScope
from core.models.workbench_resource_file import DISPLAY_NAMES
from core.models.workbench_terms import DELAY_DIAGNOSIS_EXPORT_HEADERS
from core.services.report.date_range_limits import ensure_report_date_range_within_limit
from core.services.report.exporters.xlsx import export_report_table_xlsx
from core.services.report.report_engine import ReportEngine, downtime_report, utilization_report
from core.services.workbench.facts.delivery_projection import project_overdue_entries
from core.services.workbench.facts.export_cells import delay_diagnosis_cells
from core.services.workbench.facts.live_delivery_diagnosis import build_live_overdue_diagnosis
from core.services.workbench.facts.source_revisions import (
    DOWNTIME_CATALOG_SOURCE_KEYS,
    OVERDUE_CATALOG_SOURCE_KEYS,
    UTILIZATION_CATALOG_SOURCE_KEYS,
)
from core.services.workbench.plan.delivery import OfficialDeliveryCache, admit_plan_delivery
from core.shared.strict_json import clone_json

from .columns import export_title
from .exports import ensure_export_size, iter_export_values, metadata
from .facts import require_current_official

CATALOG_COLUMNS = {
    "overdue": [
        ("batch_label", "批次"),
        ("part_name", "零件"),
        ("bucket_label", "风险类别"),
        ("due_date", "交期"),
        ("finish_time", "完工时间"),
        ("delay_hours", "超期（小时）"),
        ("delay_summary", DELAY_DIAGNOSIS_EXPORT_HEADERS[0]),
        ("delay_explanation", DELAY_DIAGNOSIS_EXPORT_HEADERS[1]),
        ("delay_gap_text", DELAY_DIAGNOSIS_EXPORT_HEADERS[2]),
        ("delay_suggestion", DELAY_DIAGNOSIS_EXPORT_HEADERS[3]),
    ],
    "utilization": [
        ("resource_label", "资源"),
        ("resource_kind_label", "类型"),
        ("hours", "班表内占用（小时）"),
        ("task_count", "计划任务数"),
        ("capacity_hours", "可用工时（小时）"),
        ("utilization_percent", "班表占用率（%）"),
        ("summed_load_hours", "累计负荷（小时）"),
        ("overlap_hours", "重叠负荷（小时）"),
        ("outside_calendar_hours", "班表外占用（小时）"),
        ("availability_note", "计算说明"),
    ],
    "downtime": [
        ("resource_label", "设备"),
        ("downtime_hours", "停机工时（小时）"),
        ("downtime_count", "停机次数"),
        ("schedule_overlap_hours", "计划重叠（小时）"),
        ("schedule_overlap_count", "计划重叠次数"),
    ],
}
CATALOG_CONTEXT = {
    "overdue": (
        "当前正式计划、批次交期与报工记录",
        "按正式计划评估交付风险：已整批有效完工的批次按实际完工时间评估，晚于交期的列为「实际超期」；"
        "其余工序都已排齐的批次按计划完工时间评估，晚于交期的列为「预计超期」；未排齐（含待料）且已过交期的批次单列。",
    ),
    "utilization": (
        "当前正式计划与逐资源工作日历",
        "占用率按班表内有效占用 ÷ 可用工时计算；设备扣除停机按单台计，人员使用个人日历并按同时看机上限折算机位容量。超出上限的重叠负荷与班表外占用单列，班表效率不改变时间轴占用。",
    ),
    "downtime": ("当前正式计划与有效停机记录", "按已登记的停机记录统计。"),
}

# 各报表的读快照只绑它实际读到的来源：超期读批次交期与报工台账，班表占用率与停机影响不读批次与报工，
# 现场报工和改批次不让它们过期；只有班表占用率读逐资源日历与人员，停机影响只读停机设备的名称与计划区间。
CATALOG_SOURCE_KEYS = {
    "overdue": OVERDUE_CATALOG_SOURCE_KEYS,
    "utilization": UTILIZATION_CATALOG_SOURCE_KEYS,
    "downtime": DOWNTIME_CATALOG_SOURCE_KEYS,
}


# 利用率按设备、人员两类出行，停机影响只统计设备。
RESOURCE_COLLECTIONS = {
    "utilization": (("machine", "machines"), ("operator", "operators")),
    "downtime": (("machine", "machines"),),
}


def catalog_facts(
    reader,
    plan_context,
    scope,
    *,
    revisions,
    delivery_cache: Optional[OfficialDeliveryCache] = None,
):
    """读事务内：定范围、核当前正式计划，再只读有界的原始事实和这些批次、资源的身份。

    超期分组、利用率的日历投影和停机的区间统计都是纯内存计算，留给读事务外的 ``catalog_workspace``。"""
    plan, resolution = reader.selected_plan_metadata(plan_context, scope.plan_ref)
    # 只有手填的统计起止日受 62 天限制；没填就按整份正式计划的起止日统计（已覆盖冻结实占段跨度）。
    typed_days = scope.window_days
    if scope.kind == "overdue" or typed_days is not None:
        scope = scope.with_resolved(plan_ref=plan["plan_ref"])
    else:
        scope = scope.with_resolved(
            plan_ref=plan["plan_ref"], window_days=plan_context.selected_window_days(plan["plan_ref"])
        )
    # 先核对是不是当前正式计划、手填范围是否超过 62 天，都在读明细之前。
    require_current_official(plan)
    if typed_days is not None:
        ensure_report_date_range_within_limit(*typed_days)
    engine = reader.engine
    pre_resolved: Dict[str, Dict[str, str]] = {}
    if scope.kind == "overdue":
        raw = engine.plan_query_repo.list_overdue_base_rows(version=resolution.version)
        # 保留原底稿 SQL 不做多表 JOIN 膨胀，同读快照按版本准入匹配正式版依据（优先命中版本级共享交付字节）。
        plan_delivery = admit_plan_delivery(
            plan_context,
            resolution,
            PlanReadScope(plan["plan_ref"]),
            scoped_rows=None,
            delivery_cache=delivery_cache,
        )
        return {
            "scope": scope,
            "plan": plan,
            "raw": raw,
            "revisions": dict(revisions),
            "plan_delivery": plan_delivery,
        }
    if scope.kind == "utilization":
        raw = engine.utilization_facts(resolution, *scope.window_days)
        pre_resolved = raw["resolved_identities"]
        keys = {kind: set(values) for kind, values in raw["resource_ids"].items()}
    else:
        raw = engine.downtime_facts(resolution, *scope.window_days)
        keys = {"machine": raw["machine_ids"]}
    identities = {}
    for kind, values in keys.items():
        known = dict(pre_resolved.get(kind, {}))
        remaining = values - known.keys()
        if remaining:
            mapping = plan_context.active_map(kind, remaining)
            if set(mapping) != remaining:
                raise WorkbenchCommandRejected(
                    "identity_missing", "这张报表里有批次或资源的编号读不到，请到资料总览核对后再打开。"
                )
            known.update((key, value.ref) for key, value in mapping.items())
        identities[kind] = known
    return {
        "scope": scope,
        "plan": plan,
        "raw": raw,
        "identities": identities,
        "revisions": dict(revisions),
    }


def _identity(facts, kind, key):
    return facts["identities"][kind][key]


def _overdue_row_diagnosis(
    row: Mapping[str, Any],
    *,
    bucket: int,
    delay_us: int,
    batch_ref: str,
    plan_ref: str,
    official_item: Optional[Mapping[str, Any]],
) -> Optional[Dict[str, Any]]:
    in_official_plan = official_item is not None
    nav_ctx: Dict[str, Any] = {
        "batch_ref": batch_ref,
        "in_official_plan": in_official_plan,
    }
    if in_official_plan:
        nav_ctx["plan_ref"] = plan_ref
    kind = (
        "actual_overdue"
        if bucket == DLV_OVERDUE_ACTUAL
        else "planned_overdue"
        if bucket == DLV_OVERDUE_PLANNED
        else "unscheduled_overdue"
    )
    return build_live_overdue_diagnosis(
        kind,
        batch_ref=batch_ref,
        due_date=row["due_date"],
        finish_text=row["finish_time"],
        as_of_text=row["as_of_time"],
        delay_us=delay_us,
        official_item=official_item,
        carrier="report_overdue",
        nav_context=nav_ctx,
    )


def _overdue_rows(facts, *, as_of: datetime):
    rows = []
    exact_sort_keys: Dict[str, Mapping[str, Any]] = {}
    plan_ref = facts["plan"]["plan_ref"]
    official_by_batch_ref = facts["official_by_batch_ref"]
    for row, raw_row, bucket, delay_us in project_overdue_entries(facts["raw"], as_of=as_of):
        batch_ref = raw_row["batch_ref"]
        diag = _overdue_row_diagnosis(
            row,
            bucket=bucket,
            delay_us=delay_us,
            batch_ref=batch_ref,
            plan_ref=plan_ref,
            official_item=official_by_batch_ref.get(batch_ref) if raw_row["in_active_chassis"] else None,
        )
        d_summary, d_explanation, d_gap, d_suggestion = delay_diagnosis_cells(diag)
        row_with_diag = {
            **row,
            "delay_summary": d_summary,
            "delay_explanation": d_explanation,
            "delay_gap_text": d_gap,
            "delay_suggestion": d_suggestion,
        }
        public: Dict[str, Any] = {"batch_ref": batch_ref, "batch_label": row["batch_id"]}
        public.update((key, row_with_diag[key]) for key, _ in CATALOG_COLUMNS["overdue"] if key not in public)
        public["delay_diagnosis"] = diag
        rows.append(public)
        exact_sort_keys[batch_ref] = MappingProxyType({"delay_hours": delay_us})
    return rows, MappingProxyType(exact_sort_keys)


def _resource_rows(facts, report):
    scope = facts["scope"]
    rows = []
    exact_sort_keys: Dict[Any, Mapping[str, Any]] = {}
    report_exact = report["exact_sort_keys"]
    for kind, collection in RESOURCE_COLLECTIONS[scope.kind]:
        for row in report[collection]:
            resource_id = row[kind + "_id"]
            resource_ref = _identity(facts, kind, resource_id)
            public = {
                "resource_ref": resource_ref,
                "resource_label": resource_display_label(resource_id, row[kind + "_name"]),
                "resource_kind": kind,
                "resource_kind_label": DISPLAY_NAMES[kind],
            }
            public.update((key, row[key]) for key, _ in CATALOG_COLUMNS[scope.kind] if key not in public)
            rows.append(public)
            exact_sort_keys[(kind, resource_ref)] = report_exact[(kind, resource_id)]
    return rows, MappingProxyType(exact_sort_keys)


def _project_resource_catalog(facts):
    scope = facts["scope"]
    provenance, gap = CATALOG_CONTEXT[scope.kind]
    metric_scope, data_gaps = {}, [gap]
    report = (utilization_report if scope.kind == "utilization" else downtime_report)(facts["raw"])
    rows, exact_sort_keys = _resource_rows(facts, report)
    if scope.kind == "utilization":
        metric_scope = {"metric_source": report["metric_source"], "metric_version": report["metric_version"]}
        if report["report_degraded"]:
            data_gaps.append("有一部分原始数据不可用，没有参与本表计算，请核对原始记录。")
    return rows, exact_sort_keys, metric_scope, provenance, data_gaps


def project_catalog_facts(facts):
    """读事务外、读额度内：对时间无关的利用率/停机报表与超期清单匹配正式版依据一次性完成内核投影并定型，
    供跨查询/翻页/导出缓存共享。超期清单的 ``as_of`` 分组留到槽外按本次请求时刻投影。"""
    scope = facts["scope"]
    if scope.kind == "overdue":
        official_by_batch_ref = {
            item["batch_ref"]: item for item in facts["plan_delivery"].project(carrier="report_overdue").items
        }
        return {
            "scope": scope,
            "plan": facts["plan"],
            "raw": facts["raw"],
            "revisions": MappingProxyType(facts["revisions"]),
            "official_by_batch_ref": official_by_batch_ref,
        }
    rows, exact_sort_keys, metric_scope, provenance, data_gaps = _project_resource_catalog(facts)
    return {
        "scope": scope,
        "plan": facts["plan"],
        "revisions": MappingProxyType(facts["revisions"]),
        "projected": (tuple(rows), exact_sort_keys, metric_scope, provenance, tuple(data_gaps)),
    }


def _catalog_sort_getter(kind: str, exact_sort_keys: Mapping[Any, Mapping[str, Any]]):
    if kind == "overdue":

        def overdue_key(row: Mapping[str, Any], field: str) -> Any:
            row_keys = exact_sort_keys[row["batch_ref"]]
            return row_keys[field] if field in row_keys else row[field]

        return overdue_key

    def resource_key(row: Mapping[str, Any], field: str) -> Any:
        row_keys = exact_sort_keys[(row["resource_kind"], row["resource_ref"])]
        return row_keys[field] if field in row_keys else row[field]

    return resource_key


def _catalog_filtered_rows(facts, *, as_of: datetime):
    scope = facts["scope"]
    if scope.kind == "overdue":
        provenance, gap = CATALOG_CONTEXT["overdue"]
        metric_scope, data_gaps = {}, [gap]
        rows, exact_sort_keys = _overdue_rows(facts, as_of=as_of)
    else:
        base_rows, exact_sort_keys, metric_scope, provenance, base_gaps = facts["projected"]
        rows = base_rows
        data_gaps = list(base_gaps)
    query = scope.query.strip().casefold()
    columns = [key for key, _ in CATALOG_COLUMNS[scope.kind]]
    if query:
        # 数值列的 0 / 0.0 是合法值，也要能被搜到；只有缺值才算空。
        rows = [
            row
            for row in rows
            if query
            in " ".join("" if value is None else str(value) for value in (row[key] for key in columns)).casefold()
        ]
    return rows, _catalog_sort_getter(scope.kind, exact_sort_keys), metric_scope, provenance, data_gaps


def catalog_workspace(facts, page, *, as_of: datetime):
    """读事务外：先在内存里算出报表（超期分组、利用率日历投影、停机区间统计），再筛选、排序并切出可见页。"""
    scope = facts["scope"]
    rows, key_getter, metric_scope, provenance, data_gaps = _catalog_filtered_rows(facts, as_of=as_of)
    visible, pagination = page.apply(rows, key_getter=key_getter)
    return {
        "plan": dict(facts["plan"]),
        "scope": {**scope.scope(), **metric_scope},
        "topic": scope.kind,
        "rows": clone_json(visible),
        "columns": [{"key": key, "label": label} for key, label in CATALOG_COLUMNS[scope.kind]],
        "summary": {"rows": len(rows)},
        "page": pagination,
        "provenance": provenance,
        "data_gaps": data_gaps,
    }


def catalog_export_cohort(facts, page, *, as_of: datetime):
    """读事务外：复用页码校验与全量排序生成目录导出全集，页面、CSV 与 XLSX 共用同一套公开业务行与排序。"""
    scope = facts["scope"]
    rows, key_getter, metric_scope, provenance, data_gaps = _catalog_filtered_rows(facts, as_of=as_of)
    row_count = ensure_export_size(len(rows))
    ordered = page.order(rows, key_getter=key_getter)
    export_meta = {
        "plan": dict(facts["plan"]),
        "scope": {**scope.scope(), **metric_scope},
        "topic": scope.kind,
        "columns": [{"key": key, "label": label} for key, label in CATALOG_COLUMNS[scope.kind]],
        "provenance": provenance,
        "data_gaps": data_gaps,
    }
    return export_meta, ordered, row_count


def export_catalog_xlsx(data, ordered, as_of: str, row_count: int) -> ReportExport:
    if not ordered:
        raise WorkbenchCommandRejected("empty_export", "当前筛选范围里没有可导出的结果，请放宽筛选条件后重试。", 422)
    kind = data["topic"]
    columns = data["columns"]
    title = export_title(kind)
    stream = export_report_table_xlsx(
        title,
        [column["label"] for column in columns],
        iter_export_values(kind, columns, ordered, resource_codes={}),
        summary_rows=metadata(data, as_of),
    )
    return ReportExport(
        filename=title + ".xlsx",
        content_type=ReportEngine.XLSX_CONTENT_TYPE,
        data=stream,
        estimated_rows=row_count,
    )
