"""Live typed resource APIs; callers never supply arbitrary table/field names."""

import re
from dataclasses import replace

from flask import current_app, g, request

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_resource_query import ResourcePageRequest, resource_kind
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.resource.projection import resource_action_policy
from core.services.workbench.resource.queries import WorkbenchResourceQueryService
from core.services.workbench.resource.scope import project_resource_summary
from core.services.workbench.resource.suppliers import WorkbenchSupplierService
from core.shared.refs import is_ref
from web.api_responses import json_response, query_success
from web.runtime_host import wall_clock

from .api_responses import api_endpoint
from .downtimes import register_downtime_routes
from .request_json import single_value_arguments
from .request_params import current_snapshot_time
from .resource_action_context import extract_expected_revision
from .write_context import policy_capabilities, subject_command_body


def _query(kind):
    allowed = {"query", "status", "category", "page", "size", "sort", "direction"}
    single_value_arguments(
        allowed, message="列表的筛选条件有重复或不支持的项，当前筛选没有变化。请刷新页面后重新选择。"
    )
    values = {}
    for key, default in (("page", "1"), ("size", "20")):
        text = request.args.get(key, default)
        if re.fullmatch(r"[1-9][0-9]{0,6}", text) is None:
            raise WorkbenchCommandRejected(
                "invalid_input", "页码或每页条数填写不对，列表没有变化。请回到第 1 页重新查询。", 400
            )
        values[key] = int(text)
    return ResourcePageRequest(
        kind=kind,
        query=request.args.get("query", ""),
        status=request.args.get("status") or None,
        category=request.args.get("category") or None,
        number=values["page"],
        size=values["size"],
        sort=request.args.get("sort", "business_code"),
        direction=request.args.get("direction", "asc"),
    )


def _action_policies(reader, records):
    """每条记录的操作能力。供应商交给供应商领域，删除另按命令终态判断；其余资料只看引用。"""
    if isinstance(reader.domain, WorkbenchSupplierService):
        return reader.domain.action_policies(records)
    return [resource_action_policy(reader.kind, record.state) for record in records]


def resource_rows(reader, records):
    """List rows with entity revision and pure action capabilities."""
    return [
        {**record.entity, "revision": record.identity.revision, **policy_capabilities(policy)}
        for record, policy in zip(records, _action_policies(reader, records))
    ]


def resource_entity(reader, record):
    [policy] = _action_policies(reader, [record])
    return {**record.entity, "revision": record.identity.revision, **policy_capabilities(policy)}


@api_endpoint
def resource_list(kind):
    reader = WorkbenchResourceQueryService(g.db, resource_kind(kind), current_app.logger)
    query = _query(kind)
    as_of = current_snapshot_time()
    with reader.read_snapshot() as scope:
        records, page = scope.page(query)
        if query.number > page["pages"]:
            records, page = scope.page(replace(query, number=page["pages"]))
        metrics = page.pop("metrics")
        data = {
            "entities": resource_rows(reader, records),
            "page": page,
            "metrics": metrics,
            "capabilities": {kind + ".create": True},
            "blocked_reasons": [],
        }
    return query_success(data, as_of)


def _choice_query(kind):
    allowed = {"query", "category", "page", "size", "selected_refs"}
    single_value_arguments(allowed, message="候选项的筛选条件有重复或不支持的项，请刷新页面后重试。")
    values = {}
    for key, default in (("page", "1"), ("size", "50")):
        text = request.args.get(key, default)
        if re.fullmatch(r"[1-9][0-9]{0,6}", text) is None:
            raise WorkbenchCommandRejected("invalid_input", "页码或每页条数填写不对，请回到第 1 页重新查询。", 400)
        values[key] = int(text)
    raw_selected = request.args.get("selected_refs", "")
    selected_refs = ()
    if raw_selected:
        parts = raw_selected.split(",")
        if len(parts) > 500 or any(not is_ref(part) for part in parts):
            raise WorkbenchCommandRejected("invalid_input", "已选关联记录标识不正确，请刷新页面后重试。", 400)
        selected_refs = tuple(dict.fromkeys(parts))
    query = ResourcePageRequest(
        kind=kind,
        query=request.args.get("query", ""),
        category=request.args.get("category") or None,
        number=values["page"],
        size=values["size"],
    )
    return query, selected_refs


@api_endpoint
def resource_choices(kind):
    kind = resource_kind(kind)
    reader = WorkbenchResourceQueryService(g.db, kind, current_app.logger)
    query, selected_refs = _choice_query(kind)
    as_of = current_snapshot_time()
    with reader.read_snapshot() as scope:
        data = scope.choices(query, selected_refs=selected_refs)
    return query_success(data, as_of)


@api_endpoint
def resource_detail(kind, ref):
    single_value_arguments(set(), message="详情的查询条件不对，详情没有打开。请刷新页面后重新点开这一行。")
    reader = WorkbenchResourceQueryService(g.db, resource_kind(kind), current_app.logger)
    as_of = current_snapshot_time()
    with reader.read_snapshot() as scope:
        entity = resource_entity(reader, scope.detail(ref))
    return query_success(entity, as_of)


@api_endpoint
def resource_command(kind, action, ref=None):
    body = subject_command_body("资料")
    reader = WorkbenchResourceQueryService(g.db, resource_kind(kind), current_app.logger)
    if action == "create":
        expected_revision = None
        normalized = reader.domain.normalize_input(action, body["input"])
    else:
        expected_revision, clean_input = extract_expected_revision(
            body["input"], message="资料缺少有效的版本信息，还没有保存。请刷新页面后重新填写。"
        )
        normalized = reader.domain.normalize_input(action, clean_input)
    command = kind + "." + action

    def guard():
        preparation = reader.preparation_for(action, normalized, ref=ref)
        if action == "create":
            checked = None
        else:
            identity = preparation.identity(kind, ref)
            if identity.revision != expected_revision:
                raise WorkbenchCommandRejected("stale_write", "资料已经变化，还没有保存。请刷新页面后重新核对。")
            checked = preparation.state(kind, identity.entity_key)
        return reader.domain.prepare(action, normalized, checked, preparation)

    outcome = WorkbenchCommandService(g.db, current_app.logger).execute(
        action=command,
        guard=guard,
        mutate=lambda change: reader.domain.apply_prepared(change, now=wall_clock(current_app)()),
    )
    return json_response(outcome)


@api_endpoint
def resource_summary():
    if request.args:
        raise WorkbenchCommandRejected("invalid_input", "这个汇总不需要其他条件。请刷新页面后重试。", 400)
    reader = WorkbenchResourceQueryService(g.db, "op_type", current_app.logger)
    as_of = current_snapshot_time()
    with reader.read_snapshot() as scope:
        facts = scope.summary_facts(as_of)
    # 读快照只读原始事实；日历周汇总与就绪度在读快照外算。汇总只做展示、不续读也不据此保存。
    return query_success(project_resource_summary(facts), as_of)


def register_resource_routes(bp):
    register_downtime_routes(bp)
    bp.add_url_rule("/api/workbench/v1/entities/<kind>", view_func=resource_list, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/entities/<kind>/choices", view_func=resource_choices, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/entities/<kind>/<ref>", view_func=resource_detail, methods=["GET"])
    bp.add_url_rule(
        "/api/workbench/v1/entities/<kind>/create",
        endpoint="resource_create",
        view_func=resource_command,
        defaults={"action": "create"},
        methods=["POST"],
    )
    for action in ("update", "delete"):
        bp.add_url_rule(
            "/api/workbench/v1/entities/<kind>/<ref>/" + action,
            endpoint="resource_" + action,
            view_func=resource_command,
            defaults={"action": action},
            methods=["POST"],
        )
    bp.add_url_rule("/api/workbench/v1/resources/summary", view_func=resource_summary, methods=["GET"])
