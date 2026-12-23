"""Route checks retain the current workflow's unknown and merged-group rules."""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.models.duration import us_to_days, us_to_hours
from core.models.enums import MERGE_MODE_LABELS, SOURCE_TYPE_LABELS
from core.services.process.template_source import SOURCE_MESSAGES
from core.services.process.workflow_state import project_part_workflow

from .overview_graph import text

if TYPE_CHECKING:
    from .overview_graph import MasterOverviewGraph

PARSED_TEXT = {"yes": "已解析", "no": "未解析"}
SOURCE_TITLES = {
    "source_missing": ("operation.source", "归属未明确"),
    "type_source_mismatch": ("operation.category", "归属与工种类别不一致"),
    "supplier_invalid": ("operation.supplier", "工序供应商状态或能力待核对"),
    "group_members_invalid": ("group.members", "外协组成员无效"),
    "group_supplier_mismatch": ("group.supplier", "合并外协组供应商不一致"),
    "group_supplier_invalid": ("group.supplier_invalid", "合并外协组供应商状态或能力待核对"),
    "internal_external_binding": ("operation.internal_external", "自制工序保留外协绑定"),
}


def add_process(graph: MasterOverviewGraph):
    facts = graph.facts
    grouped = facts.grouped("PartOperations", "part_no")
    sources = facts.template_source_facts
    for row in facts.rows("Parts"):
        key = row["part_no"]
        part = graph.add("part", key, key, row["part_name"])
        graph.field(part, "图号", key, "Parts.part_no")
        graph.field(part, "名称", row["part_name"], "Parts.part_name")
        if not isinstance(row["part_name"], str) or not row["part_name"].strip():
            graph.issue(part, "part_name.missing", "零件基本信息不完整", "这个零件的名称未填写，请补充。")
        graph.field(part, "备注", row["remark"], "Parts.remark", required=False)
        operations = grouped.get(key, [])
        active = [op for op in operations if op["status"] == "active"]
        graph.field(part, "有效模板工序数", len(active), "PartOperations.status=active")
        if not active:
            graph.issue(
                part,
                "part.route_missing",
                "零件无有效模板工序",
                "请为该零件录入并保存工艺路线。",
                stage="route",
                action="录入或核对路线",
            )
        if operations or isinstance(row["route_raw"], str) and row["route_raw"].strip():
            name = row["part_name"] if isinstance(row["part_name"], str) and row["part_name"].strip() else key
            route = graph.add("route", key, key, name + " · 工艺路线")
            graph.link(part, route, "工艺路线", "Parts -> PartOperations", "所属零件")
            _route(graph, route, row, operations, active, sources)


def _route(graph: MasterOverviewGraph, route, row, operations, active, sources):
    graph.field(route, "原始路线", row["route_raw"], "Parts.route_raw", required=False)
    graph.field(route, "路线解析标记", PARSED_TEXT[row["route_parsed"]], "Parts.route_parsed")
    graph.field(route, "有效工序数", len(active), "PartOperations.status=active")
    graph.field(route, "保留历史工序数", len(operations) - len(active), "PartOperations.status", required=False)
    workflow = project_part_workflow(row)
    _workflow_confirmation(graph, route, workflow)
    for op in active:
        op_ref = graph.facts.ref("template_operation", op["id"])
        _operation(graph, route, op, op_ref, sources)


def _workflow_confirmation(graph: MasterOverviewGraph, route, workflow):
    labels = {"route": "路线", "source": "归属", "hours": "工时"}
    for stage, label in labels.items():
        ready = workflow[stage]["state"] == "confirmed"
        graph.field(route, label + "状态", "已齐" if ready else "待补", "Parts." + stage + "_confirmed_at", valid=ready)
    if not workflow["ready"]:
        stage = workflow["stage"]
        message, action = {
            "route": ("请保存工艺路线，完成后再补齐工序归属和工时定额。", "保存工艺路线"),
            "source": ("请补齐并保存工序归属，完成后再填写工时定额。", "补齐工序归属"),
            "hours": ("请填写并保存工时定额。", "填写工时定额"),
        }[stage]
        graph.issue(route, "workflow.pending", "工艺资料尚未齐全", message, stage=stage, action=action)


def _operation(graph: MasterOverviewGraph, route, op, ref, sources):
    prefix = "工序 " + text(op["seq"]) + " " + text(op["op_type_name"])
    source = op["source"]
    # 校验与展示共用外协诊断已索引好的同一份原组。
    group = sources.group_of(op)

    def issue(rule, title, evidence, stage="source"):
        graph.issue(route, rule, title, prefix + "；" + evidence, stage=stage, operation_ref=ref)

    # 归属为空表示还没确认（工种未登记时路线确认写空），显示为未填写。
    graph.field(route, prefix + "归属", None if source is None else SOURCE_TYPE_LABELS[source], "PartOperations.source")
    graph.related(
        route,
        "opType",
        op["op_type_id"],
        "工序使用工种",
        "PartOperations.op_type_id",
        "使用它的路线",
        required=True,
        operation_ref=ref,
        stage="source",
    )
    kind = graph.facts.index("OpTypes", "op_type_id").get(op["op_type_id"])
    errors = sources.issues(
        op, type_name=kind["name"] if kind else None, category=kind["category"] if kind else None, group=group
    )
    for code in errors:
        # Required relation reads above/below already display missing types and suppliers.
        if code not in ("type_missing", "supplier_missing"):
            rule, title = SOURCE_TITLES[code]
            issue(rule, title, SOURCE_MESSAGES[code])
    if source == "internal":
        for key, column, label in (("setup_hours", "setup_us", "换型工时"), ("unit_hours", "unit_us", "单件工时")):
            value = op[column]
            valid = value is not None
            graph.field(
                route,
                prefix + label + "（小时）",
                None if value is None else us_to_hours(value),
                "PartOperations." + column,
                valid=valid,
            )
            if not valid:
                issue(
                    "operation." + key,
                    label + "未填写",
                    label + "填的是" + text(value) + "，要填 0 或大于 0 的数字。",
                    "hours",
                )
    if source == "external":
        _external(graph, route, op, ref, group, prefix, issue)


def _external(graph: MasterOverviewGraph, route, op, ref, group, prefix, issue):
    cycle = None if op["ext_us"] is None else us_to_days(op["ext_us"])
    graph.related(
        route,
        "supplier",
        op["supplier_id"],
        "工序供应商",
        "PartOperations.supplier_id",
        "使用它的路线",
        required=True,
        operation_ref=ref,
        stage="source",
    )
    if group is not None:
        graph.field(
            route, prefix + "外协组周期算法", MERGE_MODE_LABELS[group["merge_mode"]], "ExternalGroups.merge_mode"
        )
        graph.related(
            route, "supplier", group["supplier_id"], "外协组供应商", "ExternalGroups.supplier_id", "使用它的路线"
        )
        if group["merge_mode"] == "merged":
            # ExternalGroups 的 CHECK 保证 merge_mode='merged' 时 total_us 非空且合法。
            graph.field(route, prefix + "整组周期（天）", us_to_days(group["total_us"]), "ExternalGroups.total_us")
            graph.field(route, prefix + "保留的逐序周期（天）", cycle, "PartOperations.ext_us", required=False)
            return
    graph.field(route, prefix + "逐序周期（天）", cycle, "PartOperations.ext_us")
    if cycle is None:
        issue("operation.days", "外协周期待维护", "逐序周期未填写，请填写大于 0 的周期。", "hours")
