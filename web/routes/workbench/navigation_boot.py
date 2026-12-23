"""Strict URL navigation input only; no routing, database lookup or default identity."""

from __future__ import annotations

import re
from typing import Any, Dict, NoReturn, Optional

from core.errors import AppError
from core.models.enums import RUN_RESOURCE_VIEW_VALUES
from core.models.workbench_batch_query import batch_scope
from core.models.workbench_calendar import calendar_date
from core.models.workbench_calibration import (
    TABLE_COLUMNS as CALIBRATION_COLUMNS,
)
from core.models.workbench_calibration import (
    CalibrationQuery,
)
from core.models.workbench_dashboard import DashboardQuery
from core.models.workbench_decision_history import admit_history_query
from core.models.workbench_master_overview import (
    DOMAINS as MASTER_DOMAINS,
)
from core.models.workbench_master_overview import (
    MasterOverviewScope,
)
from core.models.workbench_material_query import MaterialPageRequest
from core.models.workbench_plan_scope import PlanReadScope, plan_reference, request_window
from core.models.workbench_preflight import (
    INPUT_FIELDS,
    OPTIONAL_FIELDS,
    admit_preflight_input,
    default_preflight_date_window,
)
from core.models.workbench_process_table_query import process_table_request
from core.models.workbench_report import REPORT_SCOPE_KEYS, ReportPage, ReportScope
from core.models.workbench_resource_query import ResourcePageRequest
from core.models.workbench_run_candidate import RunCandidateReadScope
from core.models.workbench_run_history import RunHistoryScope
from core.models.workbench_system import (
    QUERY_FIELDS as SYSTEM_QUERY_FIELDS,
)
from core.models.workbench_system import (
    query_input as system_query_input,
)
from core.models.workbench_trial import create_input, is_search_text, reference
from core.services.workbench.execution.actual_gantt_scope import (
    COHORT_KEYS as ACTUAL_GANTT_COHORT_KEYS,
)
from core.services.workbench.execution.actual_gantt_scope import (
    ActualGanttScope,
)
from core.services.workbench.execution.field_workspace_scope import (
    normalize_scope as normalize_field_scope,
)
from core.services.workbench.execution.field_workspace_scope import (
    page_input as field_page_input,
)
from core.services.workbench.report.columns import REPORT_TOPICS
from core.shared.key_sets import keys_conform
from core.shared.strict_json import canonical_json, load_strict_json
from core.shared.strict_parse import is_exact_finite_number

from .navigation_metadata import NAVIGATION_RULES

_TOKEN_32 = re.compile(r"[0-9a-f]{32}")

_RESOURCE_KINDS = frozenset(("material", "op_type", "machine", "operator", "supplier", "part", "calendar"))
_MASTER_DOMAIN_IDS = frozenset(key for key, _ in MASTER_DOMAINS)
_URL_CANDIDATE_FIELDS = (
    "run_ref",
    "candidate_ref",
    "reference_candidate_ref",
    "comparison_mode",
    "range_start",
    "range_end",
    "batch_ref",
    "operation_ref",
    "selected_row_ref",
    "selected_segment_index",
    "candidate_tab",
    "comparison_tab",
    "reference_view",
    "plan_ref",
    "resource_view",
    "resource_kind",
    "resource_ref",
    "selected_batch_ref",
)
_URL_PLAN_FIELDS = (
    "plan_ref",
    "range_start",
    "range_end",
    "selected_task_ref",
    "selected_segment_index",
    "gantt_mode",
    "resource_kind",
    "resource_ref",
)


class WorkbenchNavigationInvalid(ValueError):
    """Invalid explicit navigation must not become another object or a wider scope."""


def _invalid(message: str) -> NoReturn:
    raise WorkbenchNavigationInvalid(message)


_INCOMPLETE = "页面地址里的定位内容不完整或有不支持的项，页面没有打开，也没有丢掉任何条件。请从侧栏重新进入。"


def _object(value, allowed, required=()):
    if not keys_conform(value, required, allowed):
        _invalid(_INCOMPLETE)


_UNREADABLE = (
    "页面地址里的定位或范围不对，页面没有打开；系统没有恢复上次选择，也没有换记录或放宽范围。请从侧栏重新进入。"
)


def _unreadable() -> NoReturn:
    _invalid(_UNREADABLE)


def _duplicate_key() -> NoReturn:
    _invalid("页面地址里的定位内容有重复项，页面没有打开；系统没有替你挑一个继续。请从侧栏重新进入。")


def _nonfinite_number() -> NoReturn:
    _invalid("页面地址里的数字不是有效数字，页面没有打开。请从侧栏重新进入。")


# 恢复维护页里「查看这条结果」「导出维护诊断」用的查询条件；维护结束、软件重启后这些链接会落到普通入口。
MAINTENANCE_QUERY_KEYS = frozenset(("reference", "kind", "download"))


def _query_value(view, args):
    if set(args) & MAINTENANCE_QUERY_KEYS and not (set(args) - MAINTENANCE_QUERY_KEYS - {"view"}):
        _invalid(
            "维护已结束，这个查询入口只在维护期间有效，页面没有打开；业务数据没有变化。请从侧栏进入「系统管理」查看维护记录。"
        )
    if set(args) - {"nav", "view"}:
        _invalid("页面地址里有不支持的条件，页面没有打开。请从侧栏重新进入。")
    for key in args:
        values = args.getlist(key)
        if len(values) != 1 or type(values[0]) is not str:
            _invalid("页面地址里的条件有重复项或格式不对，页面没有打开。请从侧栏重新进入。")
    if "view" in args and args["view"] != view:
        _invalid("页面地址里的定位内容不属于当前页面，页面没有打开。请从侧栏重新进入。")
    if "nav" not in args:
        return None
    if not args["nav"]:
        _invalid("页面地址里没有定位内容，页面没有打开；系统没有恢复上次选择，也没有改查默认记录。请从侧栏重新进入。")
    return args["nav"]


def _nonempty_text(value, maximum: int = 512) -> None:
    if type(value) is not str or not value or len(value) > maximum or "\x00" in value:
        _unreadable()


def _unique_references(values) -> None:
    if type(values) is not list or len(set(reference(item) for item in values)) != len(values):
        _unreadable()


def _candidate_restore_context(context):
    if "selected_segment_index" in context and not (
        type(context["selected_segment_index"]) is int and context["selected_segment_index"] >= 0
    ):
        _invalid("实占段定位无效，请从来源页面重新选择。")
    if "run_ref" in context and "candidate_ref" in context:
        reference(context["run_ref"])
    for key in (
        "reference_candidate_ref",
        "selected_candidate_ref",
        "operation_ref",
        "selected_row_ref",
        "plan_ref",
        "resource_ref",
        "selected_batch_ref",
    ):
        if key in context:
            reference(context[key])
    if "batch_ref" in context and context["batch_ref"] is None:
        _unreadable()
    if context.get("comparison_mode", "candidates") not in ("candidates", "admission_official"):
        _invalid("方案比较方式无效，请从本次排产重新选择。")
    if context.get("comparison_mode") == "admission_official" and "reference_candidate_ref" in context:
        _invalid("正式基准使用受理时保存的计划身份，请从方案对比重新选择。")
    # Exactly the panels RunDecisionComparison writes back: its primary and secondary tabs plus changeovers.
    if "comparison_tab" in context and context["comparison_tab"] not in (
        "delivery",
        "differences",
        "resources",
        "process",
        "preparation",
        "metrics",
        "completion",
        "changeovers",
    ):
        _invalid("方案影响页签无效，请从本次排产重新选择。")
    if "resource_view" in context and context["resource_view"] not in RUN_RESOURCE_VIEW_VALUES:
        _invalid("资源安排视角无效，请从方案对比重新选择。")
    if "resource_kind" in context and context["resource_kind"] not in ("machine", "operator"):
        _invalid("资源类别无效，请从方案对比重新选择。")
    if "reference_view" in context and (
        type(context["reference_view"]) is not bool
        or context.get("reference_view")
        and context.get("comparison_mode") != "admission_official"
    ):
        _invalid("受理时正式基准定位无效，请从方案对比重新打开。")
    if context.get("reference_view") and not {"run_ref", "candidate_ref", "plan_ref"} <= set(context):
        _invalid("受理时正式基准定位缺少具体来源，请从方案对比重新打开。")
    if "plan_ref" in context and not context.get("reference_view"):
        _invalid("正式计划身份需要对应受理时基准，请从方案对比重新打开。")
    if "candidate_tab" in context and context["candidate_tab"] not in ("tasks", "unplanned", "delivery", "history"):
        _invalid("候选明细页签无效，请从本次排产重新选择。")
    if "query" in context and not is_search_text(context["query"]):
        _unreadable()
    for key in ("detail_queries", "detail_query"):
        if key in context and type(context[key]) is not dict:
            _unreadable()
    if "drill_range_adjusted" in context and type(context["drill_range_adjusted"]) is not bool:
        _unreadable()
    _explicit_times(context)
    RunCandidateReadScope(
        context.get("candidate_ref", context.get("run_ref")),
        context.get("range_start"),
        context.get("range_end"),
        context.get("batch_ref"),
        context.get("sort", "sequence"),
        context.get("order", "asc"),
    )


def _plan_restore_context(context):
    if not context:
        return
    _plan_pin(context)
    if "follow_latest" in context and context["follow_latest"] is not True:
        _unreadable()
    if "selected_segment_index" in context and not (
        type(context["selected_segment_index"]) is int and context["selected_segment_index"] >= 0
    ):
        _invalid("实占段定位无效，请从来源页面重新选择。")
    for key in ("selected_task_ref", "selected_batch_ref", "resource_ref"):
        if key in context:
            reference(context[key])
    if "selected_task_side" in context and context["selected_task_side"] not in ("current", "before"):
        _unreadable()
    if "gantt_mode" in context and context["gantt_mode"] not in ("machine", "operator", "batch"):
        _invalid("甘特分组无效，请从计划甘特重新选择。")
    if "resource_kind" in context and context["resource_kind"] not in ("machine", "operator"):
        _invalid("资源类别无效，请从计划负荷重新选择。")
    if "query" in context and not is_search_text(context["query"]):
        _unreadable()
    if "projection_tab" in context and context["projection_tab"] not in ("risk", "load", "calendar"):
        _unreadable()
    if "projection_page" in context and not (
        type(context["projection_page"]) is int and context["projection_page"] >= 0
    ):
        _unreadable()
    _explicit_times(context)
    if "plan_ref" in context:
        PlanReadScope(**{key: context[key] for key in ("plan_ref", "range_start", "range_end") if key in context})
    elif "range_start" in context or "range_end" in context:
        request_window(context.get("range_start"), context.get("range_end"))


def _explicit_times(scope):
    """地址里的时间范围要么省略，要么写明起止，写成 null 不算省略；起止本身由紧挨着的范围准入解析一次。"""
    if any(key in scope and scope[key] is None for key in ("range_start", "range_end")):
        _unreadable()


def _calendar_context(context):
    _object(context, ("source", "kind", "month", "date"), ("source", "kind", "month"))
    month = context["month"]
    if type(month) is not str or re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", month) is None:
        _invalid("页面地址里的月份不对，页面没有打开。请从侧栏进入「基础资料 → 工作日历」重新选择月份。")
    calendar_date(month + "-01")
    if "date" in context and calendar_date(context["date"])[:7] != month:
        _invalid("页面地址里的日期不在这个月里，页面没有打开。请从侧栏进入「基础资料 → 工作日历」重新选择日期。")


def _part_read_view(view):
    _object(view, ("scope", "selected_refs", "entity_ref"), ("scope", "selected_refs", "entity_ref"))
    scope = view["scope"]
    if type(scope) is not dict:
        _unreadable()
    if "snapshot_ref" in scope:
        _nonempty_text(scope["snapshot_ref"])
    if "stage" in scope and scope["stage"] is None:
        _unreadable()
    process_table_request({key: val for key, val in scope.items() if key != "snapshot_ref"})
    _unique_references(view["selected_refs"])
    if view["entity_ref"] is not None:
        reference(view["entity_ref"])


def _resource_read_view(view, kind: str, category: Optional[str]):
    _object(
        view, ("scope", "selected_refs", "sort_active", "detail"), ("scope", "selected_refs", "sort_active", "detail")
    )
    if type(view["sort_active"]) is not bool:
        _unreadable()
    scope = view["scope"]
    _object(
        scope,
        ("query", "status", "page", "size", "sort", "direction", "category", "column_filters", "snapshot_ref"),
        ("query", "page", "size", "sort", "direction"),
    )
    if "snapshot_ref" in scope:
        _nonempty_text(scope["snapshot_ref"])
    if kind == "op_type":
        if scope.get("category") != category or "status" in scope:
            _unreadable()
        status = None
    else:
        if "category" in scope or "status" not in scope or type(scope["status"]) is not str:
            _unreadable()
        status = None if scope["status"] == "" else scope["status"]
    page_args = {
        "query": scope["query"],
        "status": status,
        "number": scope["page"],
        "size": scope["size"],
        "sort": scope["sort"],
        "direction": scope["direction"],
        "column_filters": scope.get("column_filters", {}),
    }
    if type(scope["size"]) is not int or not 1 <= scope["size"] <= 100:
        _unreadable()
    if kind == "material":
        MaterialPageRequest(**page_args)
    else:
        ResourcePageRequest(kind=kind, category=category, **page_args)
    _unique_references(view["selected_refs"])
    detail = view["detail"]
    if detail is not None:
        _object(detail, ("kind", "entity_ref", "category"), ("kind", "entity_ref"))
        if detail["kind"] not in ("material", "op_type", "machine", "operator", "supplier"):
            _unreadable()
        reference(detail["entity_ref"])
        if detail["kind"] == "op_type":
            if detail.get("category") not in ("internal", "external"):
                _unreadable()
        elif "category" in detail:
            _unreadable()


def _resource_restore_context(context):
    if not context:
        return
    if context.get("source") != "production":
        _invalid("页面地址没有指明要看生产资料，页面没有打开。请从侧栏进入「基础资料」重新选择。")
    if set(context) == {"source"}:
        return
    kind = context.get("kind")
    if type(kind) is not str or kind not in _RESOURCE_KINDS:
        _invalid("页面地址里的资料类别不支持，页面没有打开。请从侧栏进入「基础资料」重新选择。")
    if kind == "calendar":
        _calendar_context(context)
        return
    if kind == "op_type" and context.get("category") not in ("internal", "external"):
        _invalid("看工种要先指明自制还是外协，页面没有打开。请从侧栏进入「基础资料」重新选择。")
    if "read_view" in context:
        if kind == "part":
            _part_read_view(context["read_view"])
        else:
            _resource_read_view(context["read_view"], kind, context.get("category"))
        return
    if "entity_ref" not in context:
        if any(key in context for key in ("stage", "template_operation_ref", "template_external_group_ref")):
            _invalid(_INCOMPLETE)
        return
    reference(context["entity_ref"])
    _part_context(context, kind)


def _part_context(context, kind):
    if kind != "part":
        return
    if "stage" in context and context["stage"] not in ("route", "source", "hours"):
        _invalid("页面地址里的工艺阶段不对，页面没有打开。请从侧栏进入「基础资料」重新选择。")
    for key in ("template_operation_ref", "template_external_group_ref"):
        if key in context:
            reference(context[key])


def _batch_restore_context(context):
    if not context:
        return
    if "entity_ref" in context:
        reference(context["entity_ref"])
    if "batch_ref" in context:
        reference(context["batch_ref"])
        if "entity_ref" in context and context["batch_ref"] != context["entity_ref"]:
            _unreadable()
    if "read_view" in context:
        view = context["read_view"]
        _object(view, ("scope", "selected_refs", "entity_ref", "sort_state"))
        raw_scope = view.get("scope", {})
        if type(raw_scope) is not dict or "active_for_start_date" in raw_scope:
            _unreadable()
        scope = batch_scope(raw_scope)
        if "selected_refs" in view:
            _unique_references(view["selected_refs"])
        if "entity_ref" in view and view["entity_ref"] is not None:
            reference(view["entity_ref"])
        if "sort_state" in view and view["sort_state"] is not None:
            sort_state = view["sort_state"]
            _object(sort_state, ("key", "direction"), ("key", "direction"))
            if sort_state["key"] != scope["sort"] or sort_state["direction"] != scope["direction"]:
                _unreadable()
        return
    if "create_part_ref" in context:
        reference(context["create_part_ref"])
    scope = {"focus": context["focus"]} if "focus" in context else {}
    if "batchIds" in context:
        scope["batch_ids"] = context["batchIds"]
    batch_scope(scope)


def _outsourcing_restore_context(context):
    for key in ("outsourcing_ref", "batch_ref", "operation_ref"):
        if key in context:
            reference(context[key])


_REPORT_NAV_SCOPE_KEYS = tuple(key for key in REPORT_SCOPE_KEYS if key != "plan_ref") + ("kind",)


def _report_restore_context(context):
    if not context:
        return
    if "scope" in context:
        scope = context["scope"]
        # 报表与执行复盘只读当前正式计划：导航范围不收计划版本，带 plan_ref 的地址或恢复状态明确拒绝，不悄悄丢掉。
        _object(scope, _REPORT_NAV_SCOPE_KEYS)
        if "kind" in scope and scope["kind"] != "execution_analysis":
            _invalid(
                "页面地址里的报表范围不对，页面没有打开；系统没有替你换统计范围。请从侧栏进入「报表中心」重新选择。"
            )
        ReportScope(**{key: value for key, value in scope.items() if key != "kind"})
    topic = context.get("topic", "delivery")
    if topic not in REPORT_TOPICS:
        _invalid("页面地址里的报表专题不支持，页面没有打开。请从侧栏进入「报表中心」重新选择。")
    if "table" in context:
        table = context["table"]
        _object(table, ("topic", "page", "size", "sort", "direction"))
        if table.get("topic", topic) != topic:
            _unreadable()
        sorts = tuple(REPORT_TOPICS[topic].sorts)
        ReportPage(
            table.get("page", 1),
            table.get("size", 20),
            table.get("sort", sorts[0]),
            table.get("direction", "asc"),
            sorts,
        )
    if "selected" in context and context["selected"] is not None:
        reference(context["selected"])
    if "selectedReport" in context and context["selectedReport"] is not None:
        if context["selected"] is None:
            _unreadable()
        reference(context["selectedReport"])
    for key in ("chartsOpen", "catalogOpen"):
        if key in context and type(context[key]) is not bool:
            _invalid("页面地址里报表列表的展开状态填写不对，页面没有打开。请从侧栏进入「报表中心」重新进入。")
    if "resourceView" in context:
        rv = context["resourceView"]
        _object(rv, ("kind", "page"))
        if (
            rv.get("kind", "machine") not in ("machine", "operator")
            or type(rv.get("page", 1)) is not int
            or rv.get("page", 1) < 1
        ):
            _unreadable()
    if "detailView" in context:
        dv = context["detailView"]
        _object(dv, ("page", "size"))
        if (
            type(dv.get("page", 1)) is not int
            or dv.get("page", 1) < 1
            or type(dv.get("size", 10)) is not int
            or dv.get("size", 10) not in (10, 20, 50)
        ):
            _unreadable()


def _trial_task_origin(context):
    _object(context, ("base", "scope", "draft_ref", "task_origin"), ("task_origin",))
    origin = context["task_origin"]
    keys = ("plan_ref", "operation_ref", "task_ref")
    _object(origin, keys, keys)
    for key in keys:
        reference(origin[key])
    target = {key: value for key, value in context.items() if key != "task_origin"}
    if set(target) == {"draft_ref"}:
        reference(target["draft_ref"])
        return
    create_input(target)
    if target["base"] != {"plan_ref": origin["plan_ref"]}:
        _invalid(
            "要定位的工序必须属于同一份计划，不能换成候选方案或别的计划，页面没有打开。请从侧栏进入「试调排产方案」重新选择。"
        )


def _trial_restore_context(context):
    if not context:
        return
    body = {key: value for key, value in context.items() if key != "kind"}
    expected_kind = (
        "draft" if "draft_ref" in body else "scenario" if "scenario_ref" in body else "base" if "base" in body else None
    )
    if "kind" in context and (expected_kind is None or context["kind"] != expected_kind):
        _unreadable()
    if "task_origin" in body:
        _trial_task_origin(body)
    elif set(body) in ({"draft_ref"}, {"scenario_ref"}):
        reference(next(iter(body.values())))
    else:
        create_input(body)


def _preflight_restore_context(context):
    if not context:
        return
    start_date, end_date = default_preflight_date_window()
    candidate: Dict[str, Any] = {
        "batch_refs": [],
        "start_date": start_date,
        "end_date": end_date,
        "ready_check": True,
        "material_strategy": "strict",
        "missing_resource_policy": "auto_assign",
        "completed_policy": "preserve_actuals",
    }
    for key in INPUT_FIELDS + tuple(OPTIONAL_FIELDS):
        if key in context:
            candidate[key] = context[key]
    if "scope" in context:
        scope = context["scope"]
        _object(scope, ("source", "batch_refs"), ("source", "batch_refs"))
        if scope["source"] != "production":
            _unreadable()
        candidate["batch_refs"] = scope["batch_refs"]
    if "entity_ref" in context:
        reference(context["entity_ref"])
        candidate["batch_refs"] = [context["entity_ref"]]
    admit_preflight_input(candidate)


def _decision_history_state(state):
    _object(state, ("query", "selected_entry_ref", "reference_entry_ref", "metric_key", "detail_queries"), ("query",))
    query, _ = admit_history_query(state["query"], strict_json=True)
    expected_reference = "run:" + query["reference_run_ref"] if query["reference_run_ref"] is not None else None
    if (
        "selected_entry_ref" in state
        and state["selected_entry_ref"] != query["selected_entry_ref"]
        or "reference_entry_ref" in state
        and state["reference_entry_ref"] != expected_reference
    ):
        _invalid("历史选择与查询条件不一致，请从历史走势重新选择。")
    if state.get("metric_key") is not None and state["metric_key"] not in query["metric_keys"]:
        _invalid("历史图指标不属于当前指标选择，请从历史走势重新选择。")
    if "detail_queries" in state and type(state["detail_queries"]) is not dict:
        _invalid("历史明细条件无效，请从历史走势重新打开。")


def _run_history_query(query):
    _object(query, ("page", "size", "state", "accepted_from", "accepted_to", "sort", "order", "snapshot_ref"))
    for key in ("accepted_from", "accepted_to", "snapshot_ref"):
        if key in query and query[key] is None:
            _unreadable()
    if "snapshot_ref" in query and (
        type(query["snapshot_ref"]) is not str or _TOKEN_32.fullmatch(query["snapshot_ref"]) is None
    ):
        _unreadable()
    RunHistoryScope(**{key: value for key, value in query.items() if key != "snapshot_ref"})


def _history_restore_context(context):
    if "history_topic" in context and context["history_topic"] not in ("run_catalog", "decision_history"):
        _invalid("历史入口类型无效，请从排产记录重新打开。")
    if context.get("history_topic") == "decision_history" or "decision_history_context" in context:
        if context.get("history_topic") != "decision_history" or "decision_history_context" not in context:
            _invalid("历史入口类型无效，请从排产记录重新打开。")
        _decision_history_state(context["decision_history_context"])
    if "history_query" in context:
        _run_history_query(context["history_query"])


def _dashboard_restore_context(context):
    if not context:
        return
    if "scope" in context:
        scope = context["scope"]
        _object(scope, ("category", "status", "query", "sort", "direction", "page", "size", "source", "snapshot_ref"))
        if "snapshot_ref" in scope:
            _nonempty_text(scope["snapshot_ref"])
        DashboardQuery(
            **{("number" if key == "page" else key): val for key, val in scope.items() if key != "snapshot_ref"}
        )
    if "tab" in context and context["tab"] not in ("items", "records", "analysis", "compare"):
        _unreadable()
    for key in ("item_ref", "analysis_batch_ref"):
        if key in context and context[key] is not None:
            reference(context[key])
    if "history_page" in context and (
        type(context["history_page"]) is not int or not 1 <= context["history_page"] <= 100000
    ):
        _unreadable()
    if "comparison" in context:
        comp = context["comparison"]
        _object(comp, ("run_ref", "candidate_ref", "batch_ref", "range_start", "range_end"))
        for key in ("run_ref", "candidate_ref", "batch_ref"):
            if key in comp:
                reference(comp[key])
        _explicit_times(comp)
        if "range_start" in comp or "range_end" in comp:
            request_window(comp.get("range_start"), comp.get("range_end"))


def _basedata_restore_context(context):
    if not context:
        return
    if "domain" in context:
        if context["domain"] not in _MASTER_DOMAIN_IDS:
            _unreadable()
        reference(context["entity_ref"])
        return
    view = context["read_view"]
    _object(
        view,
        ("scope", "page", "selected", "section", "detail_page"),
        ("scope", "page", "selected", "section", "detail_page"),
    )
    scope = view["scope"]
    _object(scope, ("view", "domain", "status", "query", "sort", "direction", "size", "column_filters"))
    MasterOverviewScope(**scope)
    if (
        type(view["page"]) is not int
        or view["page"] < 1
        or type(view["detail_page"]) is not int
        or view["detail_page"] < 1
        or view["section"] not in ("issues", "relations", "fields")
    ):
        _unreadable()
    selected = view["selected"]
    if selected is not None:
        _object(selected, ("domain", "entity_ref", "issue_ref"), ("domain", "entity_ref"))
        if selected["domain"] not in _MASTER_DOMAIN_IDS:
            _unreadable()
        reference(selected["entity_ref"])
        if "issue_ref" in selected:
            _nonempty_text(selected["issue_ref"])


def _plan_pin(context):
    """plan_pinned 表示用户在页内主动固定了 plan_ref 这一版，只能是 true、跟着具体的 plan_ref。"""
    if "plan_pinned" in context and (context["plan_pinned"] is not True or context["plan_ref"] is None):
        _unreadable()


def _field_restore_context(context):
    if not context:
        return
    _plan_pin(context)
    if "plan_ref" in context and context["plan_ref"] is not None:
        plan_reference(context["plan_ref"])
    for key in ("task_ref", "operation_ref", "report_ref"):
        if key in context and context[key] is not None:
            reference(context[key])
    if "scope" in context:
        scope = context["scope"]
        if type(scope) is not dict:
            _unreadable()
        if "kind" in scope and scope["kind"] != "field":
            _unreadable()
        if "snapshot_ref" in scope and scope["snapshot_ref"] is not None:
            _nonempty_text(scope["snapshot_ref"])
        body = {key: val for key, val in scope.items() if key != "kind"}
        normalize_field_scope(body)
        if "page" in body or "size" in body:
            field_page_input(body)
    if "table" in context:
        table = context["table"]
        _object(table, ("page", "size"))
        field_page_input(table)


_ACTUAL_GANTT_POSITION_KEYS = ("top", "windowSpan", "centerAt")
_ACTUAL_GANTT_VIEW_REQUIRED_KEYS = ("mode", "query", "late", "collapsed", "onlySelected", "details", "chain")
_ACTUAL_GANTT_VIEW_KEYS = _ACTUAL_GANTT_VIEW_REQUIRED_KEYS + ("feedback",)
_FOLLOW_LATEST_PLACEHOLDER_REF = "0" * 48


def _actual_gantt_view(av):
    _object(av, ("view", "zoom", "position"), ("view", "zoom", "position"))
    if not is_exact_finite_number(av["zoom"]) or not 1 <= av["zoom"] <= 1024:
        _unreadable()
    pos = av["position"]
    _object(pos, _ACTUAL_GANTT_POSITION_KEYS, _ACTUAL_GANTT_POSITION_KEYS)
    if (
        not is_exact_finite_number(pos["top"])
        or pos["top"] < 0
        or not is_exact_finite_number(pos["windowSpan"])
        or pos["windowSpan"] <= 0
        or not is_exact_finite_number(pos["centerAt"])
    ):
        _unreadable()
    view = av["view"]
    _object(view, _ACTUAL_GANTT_VIEW_KEYS, _ACTUAL_GANTT_VIEW_REQUIRED_KEYS)
    if (
        view["mode"] not in ("machine", "operator", "batch")
        or view["late"] not in ("all", "finishLate", "unclosed", "forecastLate")
        or ("feedback" in view and view["feedback"] not in ("all", "reported", "unreported"))
        or type(view["query"]) is not str
        or len(view["query"]) > 200
        or any(type(view[key]) is not bool for key in ("onlySelected", "details", "chain"))
        or type(view["collapsed"]) is not dict
        or any(type(val) is not bool for val in view["collapsed"].values())
    ):
        _unreadable()


def _fieldgantt_restore_context(context):
    if not context:
        return
    for key in ("task_ref", "operation_ref"):
        if key in context and context[key] is not None:
            reference(context[key])
    if "report_ref" in context:
        reference(context["report_ref"])
        if not context.get("task_ref"):
            _unreadable()
    if "scope" in context:
        raw = context["scope"]
        _object(raw, ACTUAL_GANTT_COHORT_KEYS + ("query", "focus", "as_of", "snapshot_ref", "kind", "baseline_ref"))
        if "kind" in raw and raw["kind"] != "actual_gantt":
            _unreadable()
        if "snapshot_ref" in raw and raw["snapshot_ref"] is not None:
            _nonempty_text(raw["snapshot_ref"])
        if "query" in raw and (type(raw["query"]) is not str or len(raw["query"]) > 200):
            _unreadable()
        if (
            context.get("plan_ref") is not None
            and raw.get("plan_ref") is not None
            and raw["plan_ref"] != context["plan_ref"]
        ):
            _unreadable()
        effective_plan_ref = raw["plan_ref"] if raw.get("plan_ref") is not None else context.get("plan_ref")
        if raw.get("baseline_ref") is not None and raw["baseline_ref"] != effective_plan_ref:
            _unreadable()
        cohort = {
            key: raw[key]
            for key in ACTUAL_GANTT_COHORT_KEYS
            if key in raw and (key != "plan_ref" or raw[key] is not None)
        }
        if effective_plan_ref is None:
            if cohort.get("task_ref") is not None or (
                "actual_view" not in context and context.get("task_ref") is not None
            ):
                _unreadable()
            # 跟随最新正式计划态没有固定 plan_ref，仍复用 ActualGanttScope.parse 对全部独立筛选字段做同口径校验。
            cohort["plan_ref"] = _FOLLOW_LATEST_PLACEHOLDER_REF
        else:
            cohort["plan_ref"] = effective_plan_ref
        ActualGanttScope.parse(cohort)
    else:
        effective_plan_ref = context.get("plan_ref")
        if effective_plan_ref is not None:
            reference(effective_plan_ref)
        elif "actual_view" not in context and context.get("task_ref") is not None:
            _unreadable()
    if "actual_view" in context:
        _actual_gantt_view(context["actual_view"])


def _calib_restore_context(context):
    if not context:
        return
    for key in ("selected", "sample_ref"):
        if key in context and context[key] is not None:
            reference(context[key])
    scope = context.get("scope", {})
    table = context.get("table", {})
    _object(scope, ("query", "source", "part_ref", "status", "deviation", "column_filters"))
    _object(table, ("page", "size", "sort", "direction"))
    merged = {**scope, **{("number" if key == "page" else key): val for key, val in table.items()}}
    CalibrationQuery(**merged)
    if "table_widths" in context:
        widths = context["table_widths"]
        _object(widths, CALIBRATION_COLUMNS)
        if any(not is_exact_finite_number(val) or not 56 <= val <= 16384 for val in widths.values()):
            _unreadable()


def _system_restore_context(context):
    if not context:
        return
    if context.get("tab", "overview") not in ("overview", "backups", "logs", "config"):
        _unreadable()
    size = context.get("page_size", 10)
    if type(size) is not int or size not in (10, 25, 50):
        _unreadable()
    if "records" in context:
        records = context["records"]
        _object(records, ("backups", "logs"))
        filter_keys = SYSTEM_QUERY_FIELDS - {"page", "page_size", "snapshot_ref"}
        for kind, entry in records.items():
            _object(entry, ("filters", "page", "selection"))
            filters = entry.get("filters", {})
            _object(filters, filter_keys)
            if any(type(val) is not str or "\x00" in val for val in filters.values()):
                _unreadable()
            page = entry.get("page", 1)
            if type(page) is not int or not 1 <= page <= 100000:
                _unreadable()
            system_query_input({**filters, "page": str(page), "page_size": str(size)}, kind)
            selection = entry.get("selection")
            if selection is not None:
                _object(selection, ("key", "record_kind"), ("key",))
                _nonempty_text(selection["key"])
                if kind == "logs":
                    if "record_kind" in selection:
                        _unreadable()
                elif selection.get("record_kind") not in (
                    "backup_file",
                    "restore_event",
                    "backup_create_event",
                    "backup_delete_event",
                    "cleanup_event",
                ):
                    _unreadable()


def _matches(when, context):
    if when is None:
        return True
    if "has" in when:
        return any(key in context for key in when["has"])
    return all(
        context.get(key) in expected if type(expected) is list else context.get(key) == expected
        for key, expected in when["is"].items()
    )


def _restore_domain(view, variant_name, context):
    if view in ("analysis", "gantt", "delay"):
        if variant_name == "candidate":
            _candidate_restore_context(context)
        elif variant_name == "history":
            _history_restore_context(context)
        else:
            _plan_restore_context(context)
    elif view == "run":
        if variant_name == "candidate":
            _candidate_restore_context(context)
        else:
            _preflight_restore_context(context)
    elif view == "process":
        _resource_restore_context(context)
    elif view == "batches":
        _batch_restore_context(context)
    elif view in ("reports", "review"):
        _report_restore_context(context)
    elif view == "trial":
        _trial_restore_context(context)
    elif view == "dashboard":
        _dashboard_restore_context(context)
    elif view == "basedata":
        _basedata_restore_context(context)
    elif view == "field":
        _field_restore_context(context)
    elif view == "fieldgantt":
        _fieldgantt_restore_context(context)
    elif view == "outsourcing":
        _outsourcing_restore_context(context)
    elif view == "calib":
        _calib_restore_context(context)
    elif view == "system":
        _system_restore_context(context)


def _select_restore_variant(view, context) -> Optional[str]:
    # 每页最后一个变体不带 when，总能选中。
    variant = next(row for row in NAVIGATION_RULES[view]["restore"] if _matches(row["when"], context))
    if not keys_conform(context, variant["required"], variant["fields"]):
        _invalid(_INCOMPLETE)
    keys = set(context)
    if any(key in keys and not set(others) <= keys for key, others in variant["requires"].items()) or any(
        key in keys and keys & set(others) for key, others in variant["excludes"].items()
    ):
        _invalid(_INCOMPLETE)
    return variant["name"]


def _restore_return_to(context) -> None:
    if "return_to" not in context:
        return
    target = context["return_to"]
    if not keys_conform(target, ("view",), ("context",)) or target["view"] not in NAVIGATION_RULES:
        _invalid(_INCOMPLETE)
    if "context" in target:
        if type(target["context"]) is not dict:
            _invalid(_INCOMPLETE)
        _restore(target["view"], target["context"])


def _restore(view, context) -> None:
    """Admit a restorable page state by NAVIGATION_RULES and its domain contract, including nested return_to."""
    variant_name = _select_restore_variant(view, context)
    body = {key: value for key, value in context.items() if key != "return_to"}
    _restore_domain(view, variant_name, body)
    _restore_return_to(context)


def _context(view, context):
    if type(context) is not dict:
        _invalid("页面地址里的定位内容格式不对，页面没有打开。请从侧栏重新进入。")
    if not context:
        return
    if not NAVIGATION_RULES[view]["url"]:
        _invalid("这个页面还不支持用网址定位，页面没有打开，也没有丢掉传入的条件。请从侧栏重新进入。")
    # 地址打开的状态之后会被页面记住：先按可恢复状态匹配变体与键关系并收窄顶层地址仅允许直达定位的子集，再执行领域准入与 return_to 递归链。
    variant_name = _select_restore_variant(view, context)
    body = {key: value for key, value in context.items() if key != "return_to"}
    if body:
        if view in ("analysis", "gantt", "delay"):
            if variant_name == "history":
                _object(
                    body,
                    ("source", "history_topic", "decision_history_context", "history_query"),
                    ("source", "history_topic", "decision_history_context"),
                )
            elif variant_name == "candidate":
                _object(body, _URL_CANDIDATE_FIELDS)
            else:
                # 正式批次冷链接只开放给计划甘特（按批次定位条形）；analysis、delay 的批次选中只经站内跳转和页面记忆恢复。
                allowed = _URL_PLAN_FIELDS + ("selected_batch_ref",) if view == "gantt" else _URL_PLAN_FIELDS
                _object(body, allowed, ("plan_ref",))
        elif view == "process":
            if "read_view" in body:
                _invalid(_INCOMPLETE)
        elif view == "batches":
            _object(body, ("entity_ref", "focus", "batchIds"))
        elif view in ("reports", "review"):
            # 报表与复盘的冷链接跟随最新正式计划，scope 不收 plan_ref（_report_restore_context）。
            _object(body, ("scope", "topic", "catalogOpen") if view == "reports" else ("scope",))
        elif view == "run":
            _object(body, ("run_ref",), ("run_ref",))
        elif view == "trial":
            if "kind" in body:
                _invalid(_INCOMPLETE)
        _restore_domain(view, variant_name, body)
    _restore_return_to(context)


def read_navigation(view: str, args: Any) -> Optional[Dict[str, Any]]:
    """Read request.args without flattening; absent nav is not an explicit target.

    Existing domain readers remain responsible for ref existence and binding.
    This function must never query, repair, or substitute a missing identity.
    """
    try:
        raw = _query_value(view, args)
        if raw is None:
            return None
        value = load_strict_json(
            raw, on_malformed=_unreadable, on_duplicate=_duplicate_key, on_nonfinite=_nonfinite_number
        )
        _object(value, ("version", "view", "context"), ("version", "view", "context"))
        if type(value["version"]) is not int or value["version"] != 1:
            _invalid("页面地址里的定位版本不支持，页面没有打开。请从侧栏重新进入。")
        if type(view) is not str or view not in NAVIGATION_RULES or value["view"] != view:
            _invalid("页面地址里的定位目标不属于当前页面，页面没有打开。请从侧栏重新进入。")
        _context(view, value["context"])
        canonical_json(value).encode("utf-8")
        return value
    except WorkbenchNavigationInvalid:
        raise
    except (ValueError, TypeError, AppError, RecursionError) as exc:
        raise WorkbenchNavigationInvalid(_UNREADABLE) from exc
