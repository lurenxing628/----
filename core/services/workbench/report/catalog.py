"""Existing report calculations and exporters, preserving their distinct scopes."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Mapping, Optional

from core.infrastructure.wire_codec import (
    DLV_OVERDUE_ACTUAL,
    DLV_OVERDUE_INVALID_DUE,
    DLV_OVERDUE_PLANNED,
)
from core.models.enums import DueState
from core.models.resource_identity import resource_display_label
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_plan_scope import PlanReadScope
from core.models.workbench_resource_file import DISPLAY_NAMES
from core.models.workbench_terms import DELAY_DIAGNOSIS_EXPORT_HEADERS
from core.services.report.date_range_limits import ensure_report_date_range_within_limit
from core.services.report.exporters.xlsx import (
    export_downtime_impact_xlsx,
    export_overdue_xlsx,
    export_utilization_xlsx,
)
from core.services.report.report_engine import METRIC_VERSION, downtime_report, utilization_report
from core.services.workbench.facts.delay_diagnosis_copy import (
    attach_check_targets,
    build_actual_overdue_diagnosis,
    build_due_changed_planned_overdue_diagnosis,
    build_non_kernel_diagnosis,
    build_unscheduled_overdue_diagnosis,
)
from core.services.workbench.facts.delivery_projection import project_overdue_entries
from core.services.workbench.facts.export_cells import delay_diagnosis_cells
from core.services.workbench.facts.source_revisions import (
    DOWNTIME_CATALOG_SOURCE_KEYS,
    OVERDUE_CATALOG_SOURCE_KEYS,
    UTILIZATION_CATALOG_SOURCE_KEYS,
)
from core.services.workbench.plan.delivery import OfficialDeliveryCache, admit_plan_delivery
from core.shared.strict_json import clone_json

from .columns import export_title
from .exports import ensure_export_size, metadata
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
        "其余工序都已排齐的批次按计划完工时间评估，晚于交期的列为「预计超期」；未排齐（含待料）和交期异常批次单列。",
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
    bind_snapshot,
    precheck_snapshot,
    revisions,
    delivery_cache: Optional[OfficialDeliveryCache] = None,
):
    """读事务内：定范围、续绑快照，再只读有界的原始事实和这些批次、资源的身份。

    超期分组、利用率的日历投影和停机的区间统计都是纯内存计算，留给读事务外的 ``catalog_workspace``。"""
    plan, resolution = reader.selected_plan_metadata(plan_context, scope.plan_ref)
    # 只有手填的统计起止日受 62 天限制；没填就按整份正式计划的起止日统计（利用率按计划基准起止日）。
    typed_days = scope.window_days
    # 指纹只绑计划编号与这类报表实际读取的来源修订。
    fingerprint = {"plan_ref": plan["plan_ref"], "revisions": revisions}
    if scope.kind == "overdue" or typed_days is not None:
        scope = scope.with_resolved(plan_ref=plan["plan_ref"])
    elif scope.kind == "utilization":
        precheck_snapshot(
            {"kind": scope.kind, "source": scope.source, "plan_ref": plan["plan_ref"], "query": scope.query},
            fingerprint,
        )
        basis_days = reader.engine.planned_basis_repo.get_date_span(resolution.version)
        scope = scope.with_resolved(plan_ref=plan["plan_ref"], window_days=basis_days)
    else:
        scope = scope.with_resolved(
            plan_ref=plan["plan_ref"], window_days=plan_context.selected_window_days(plan["plan_ref"])
        )
    bind_snapshot(scope, fingerprint)
    # 续绑核对在前：旧票换了计划版本或改了范围一律先报数据已更新；再核对是不是当前正式计划，
    # 手填范围超过 62 天再拒绝，都在读明细之前。
    require_current_official(plan)
    if typed_days is not None:
        ensure_report_date_range_within_limit(*typed_days)
    engine = reader.engine
    if scope.kind == "overdue":
        raw = engine.plan_query_repo.list_overdue_base_rows(version=resolution.version)
        keys = {"batch": {row["batch_id"] for row in raw}}
        # 保留原底稿 SQL 不做多表 JOIN 膨胀，同读快照按版本准入匹配正式版依据（优先命中版本级共享交付字节）。
        plan_delivery = admit_plan_delivery(
            plan_context,
            resolution,
            PlanReadScope(plan["plan_ref"]),
            scoped_rows=None,
            delivery_cache=delivery_cache,
        )
    elif scope.kind == "utilization":
        if scope.window_days is None:
            raw = None
            keys = {}
        else:
            raw = engine.utilization_facts(resolution, *scope.window_days)
            keys = {kind: set(values) for kind, values in raw["resource_ids"].items()}
    else:
        raw = engine.downtime_facts(resolution, *scope.window_days)
        keys = {"machine": raw["machine_ids"]}
    identities = {}
    for kind, values in keys.items():
        mapping = plan_context.active_map(kind, values)
        if set(mapping) != values:
            raise WorkbenchCommandRejected(
                "identity_missing", "这张报表里有批次或资源的编号读不到，请到资料总览核对后再打开。"
            )
        identities[kind] = {key: value.ref for key, value in mapping.items()}
    if scope.kind == "overdue":
        return {
            "scope": scope,
            "plan": plan,
            "raw": raw,
            "identities": identities,
            "fingerprint": fingerprint,
            "plan_delivery": plan_delivery,
        }
    return {
        "scope": scope,
        "plan": plan,
        "raw": raw,
        "identities": identities,
        "fingerprint": fingerprint,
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
    in_active_chassis: bool,
    official_item: Optional[Mapping[str, Any]],
) -> Optional[Dict[str, Any]]:
    in_official_plan = in_active_chassis and official_item is not None
    nav_ctx: Dict[str, Any] = {
        "batch_ref": batch_ref,
        "in_official_plan": in_official_plan,
    }
    if in_official_plan:
        nav_ctx["plan_ref"] = plan_ref
    if bucket == DLV_OVERDUE_ACTUAL:
        if not in_official_plan:
            actual_basis = "closed_out"
        elif official_item is not None and official_item["delivery_source"] == "completed_actual":
            actual_basis = "fixed"
        else:
            actual_basis = "live"
        stored = build_actual_overdue_diagnosis(
            basis="report_live",
            delay_us=delay_us,
            finish_text=row["finish_time"],
            actual_basis=actual_basis,
            batch_ref=batch_ref,
        )
        return attach_check_targets(stored, carrier="report_overdue", nav_context=nav_ctx)
    if bucket == DLV_OVERDUE_INVALID_DUE:
        stored = build_non_kernel_diagnosis(
            {
                "batch_ref": batch_ref,
                "risk": "unknown",
                "due_state": DueState.INVALID.value,
                "completion_state": "unknown",
                "delivery_source": "planned",
                "issues": ("due_date_invalid",),
            },
            basis="report_live",
        )
        return attach_check_targets(stored, carrier="report_overdue", nav_context=nav_ctx)
    if bucket == DLV_OVERDUE_PLANNED:
        if in_official_plan and official_item is not None:
            official_diag = official_item["delay_diagnosis"]
            planned_finish = official_item["planned_finish"]
            official_finish = planned_finish.replace("T", " ") if planned_finish is not None else None
            if (
                official_diag is not None
                and official_diag["kind"] == "planned_overdue"
                and official_item["due_date"] == row["due_date"]
                and official_finish == row["finish_time"]
            ):
                return official_diag
        stored = build_due_changed_planned_overdue_diagnosis(
            delay_us=delay_us,
            finish_time=row["finish_time"],
            due_date=row["due_date"],
            batch_ref=batch_ref,
        )
        return attach_check_targets(stored, carrier="report_overdue", nav_context=nav_ctx)
    # DLV_OVERDUE_UNSCHEDULED：严禁复用 planned_overdue / actual_overdue 明细，仅在正式版明确持未排/待料明细时复用。
    official_diag = official_item["delay_diagnosis"] if in_official_plan and official_item is not None else None
    has_official_breakdown = (
        official_diag is not None
        and official_diag["kind"] in ("incomplete", "unscheduled_overdue")
        and bool(official_diag["confirmed_items"])
    )
    stored = build_unscheduled_overdue_diagnosis(
        basis="report_live",
        delay_us=delay_us,
        as_of_text=row["as_of_time"],
        batch_ref=batch_ref,
        missing_operation_breakdown=not has_official_breakdown,
    )
    if has_official_breakdown and official_diag is not None:
        return {
            "kind": stored["kind"],
            "basis": stored["basis"],
            "summary": stored["summary"],
            "explanation": official_diag["explanation"],
            "gap_text": stored["gap_text"],
            "suggestion": official_diag["suggestion"],
            "confirmed_items": official_diag["confirmed_items"],
            "possible_clues": [],
            "ledger_items": [],
            "data_gaps": [],
            "check_targets": official_diag["check_targets"],
        }
    return attach_check_targets(stored, carrier="report_overdue", nav_context=nav_ctx)


def _overdue_rows(facts, *, as_of: datetime, include_sources: bool):
    rows, source_by_key = [], {}
    plan_ref = facts["plan"]["plan_ref"]
    official_by_batch_ref = facts["official_by_batch_ref"]
    in_active_by_batch_id = {raw_row["batch_id"]: raw_row["in_active_chassis"] for raw_row in facts["raw"]}
    for row, bucket, delay_us in project_overdue_entries(facts["raw"], as_of=as_of):
        batch_ref = _identity(facts, "batch", row["batch_id"])
        in_active_chassis = in_active_by_batch_id[row["batch_id"]]
        diag = _overdue_row_diagnosis(
            row,
            bucket=bucket,
            delay_us=delay_us,
            batch_ref=batch_ref,
            plan_ref=plan_ref,
            in_active_chassis=in_active_chassis,
            official_item=official_by_batch_ref.get(batch_ref) if in_active_chassis else None,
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
        if include_sources:
            source_by_key[batch_ref] = row_with_diag
    return rows, source_by_key


def _resource_rows(facts, report):
    scope = facts["scope"]
    rows, source_by_key = [], {}
    for kind, collection in RESOURCE_COLLECTIONS[scope.kind]:
        for row in report[collection]:
            resource_ref = _identity(facts, kind, row[kind + "_id"])
            public = {
                "resource_ref": resource_ref,
                "resource_label": resource_display_label(row[kind + "_id"], row[kind + "_name"]),
                "resource_kind": kind,
                "resource_kind_label": DISPLAY_NAMES[kind],
            }
            public.update((key, row[key]) for key, _ in CATALOG_COLUMNS[scope.kind] if key not in public)
            rows.append(public)
            source_by_key[resource_ref] = row
    return rows, source_by_key


def _project_resource_catalog(facts):
    scope = facts["scope"]
    provenance, gap = CATALOG_CONTEXT[scope.kind]
    metric_scope, data_gaps = {}, [gap]
    if scope.kind == "utilization" and facts["raw"] is None:
        report = {
            "metric_version": METRIC_VERSION,
            "metric_source": "planned",
            "machines": [],
            "operators": [],
            "report_degraded": False,
        }
    else:
        report = (utilization_report if scope.kind == "utilization" else downtime_report)(facts["raw"])
    rows, source_by_key = _resource_rows(facts, report)
    if scope.kind == "utilization":
        metric_scope = {"metric_source": report["metric_source"], "metric_version": report["metric_version"]}
        if report["report_degraded"]:
            data_gaps.append("有一部分原始数据不可用，没有参与本表计算，请核对原始记录。")
    return rows, source_by_key, metric_scope, provenance, data_gaps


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
            "identities": facts["identities"],
            "fingerprint": facts["fingerprint"],
            "official_by_batch_ref": official_by_batch_ref,
        }
    rows, source_by_key, metric_scope, provenance, data_gaps = _project_resource_catalog(facts)
    return {
        "scope": scope,
        "plan": facts["plan"],
        "fingerprint": facts["fingerprint"],
        "projected": (tuple(rows), source_by_key, metric_scope, provenance, tuple(data_gaps)),
    }


def _catalog_filtered_rows(facts, *, as_of: datetime, include_sources: bool):
    scope = facts["scope"]
    if scope.kind == "overdue":
        provenance, gap = CATALOG_CONTEXT["overdue"]
        metric_scope, data_gaps = {}, [gap]
        rows, source_by_key = _overdue_rows(facts, as_of=as_of, include_sources=include_sources)
    else:
        base_rows, source_by_key, metric_scope, provenance, base_gaps = facts["projected"]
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
    return rows, source_by_key, metric_scope, provenance, data_gaps


def catalog_workspace(facts, page, *, as_of: datetime):
    """读事务外：先在内存里算出报表（超期分组、利用率日历投影、停机区间统计），再筛选、排序并切出可见页。"""
    scope = facts["scope"]
    rows, _, metric_scope, provenance, data_gaps = _catalog_filtered_rows(facts, as_of=as_of, include_sources=False)
    visible, pagination = page.apply(rows)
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


def catalog_export_cohort(facts, page, *, as_of: datetime, include_sources: bool):
    """读事务外：复用页码校验与全量排序生成目录导出全集及同序源行，不切片可见页、不组装分页信封。"""
    scope = facts["scope"]
    rows, source_by_key, metric_scope, provenance, data_gaps = _catalog_filtered_rows(
        facts, as_of=as_of, include_sources=include_sources
    )
    decision = ensure_export_size(len(rows)) if rows else None
    ordered = page.order(rows)
    key_field = "batch_ref" if scope.kind == "overdue" else "resource_ref"
    selected = [source_by_key[row[key_field]] for row in ordered] if include_sources else []
    export_meta = {
        "plan": dict(facts["plan"]),
        "scope": {**scope.scope(), **metric_scope},
        "topic": scope.kind,
        "columns": [{"key": key, "label": label} for key, label in CATALOG_COLUMNS[scope.kind]],
        "provenance": provenance,
        "data_gaps": data_gaps,
    }
    return export_meta, ordered, selected, decision


def export_catalog_xlsx(reader, data, ordered, selected, snapshot, decision):
    if not selected:
        raise WorkbenchCommandRejected("empty_export", "当前筛选范围里没有可导出的结果，请放宽筛选条件后重试。", 422)
    kind = data["topic"]

    def render(write_only=False):
        options = {"summary_rows": metadata(data, snapshot), "write_only": write_only}
        if kind == "overdue":
            return export_overdue_xlsx(selected, **options)
        if kind == "downtime":
            return export_downtime_impact_xlsx(selected, **options)
        # 设备、人员分两张表：按公开行的资源类型一遍分好。
        by_kind = {"machine": [], "operator": []}
        for public, row in zip(ordered, selected):
            by_kind[public["resource_kind"]].append(row)
        return export_utilization_xlsx(by_kind["machine"], by_kind["operator"], **options)

    return reader.engine._build_xlsx_export(
        filename=export_title(kind) + ".xlsx", decision=decision, build_direct=render, build_stream=lambda: render(True)
    )
