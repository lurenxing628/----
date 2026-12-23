"""Live typed resource APIs; callers never supply arbitrary table/field names."""

import re

from flask import current_app, g, request

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_resource_query import ResourcePageRequest, resource_kind
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.resource.projection import resource_action_policy
from core.services.workbench.resource.queries import WorkbenchResourceQueryService
from core.services.workbench.resource.scope import project_resource_summary
from core.services.workbench.resource.suppliers import WorkbenchSupplierService
from web.api_responses import json_response, query_success
from web.runtime_host import wall_clock

from .api_responses import api_endpoint
from .downtimes import register_downtime_routes
from .read_context import (
    bind_read_snapshot,
    current_snapshot_time,
    read_snapshot_time,
    rebind_read_snapshot,
    unbound_snapshot,
)
from .request_json import single_value_arguments
from .write_context import (
    admit_write_context,
    entity_with_context,
    issue_write_context,
    policy_write_context,
    subject_command_body,
)


def _query(kind):
    allowed = {"query", "status", "category", "page", "size", "sort", "direction", "snapshot_ref"}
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
    """List rows: action availability only; editing reads the detail for its write token."""
    return [
        {**record.entity, "write_context": policy_write_context(policy)}
        for record, policy in zip(records, _action_policies(reader, records))
    ]


def resource_entity(reader, record):
    [policy] = _action_policies(reader, [record])
    return entity_with_context(record, policy, record.state)


@api_endpoint
def resource_list(kind):
    reader = WorkbenchResourceQueryService(g.db, resource_kind(kind), current_app.logger)
    query = _query(kind)
    token = request.args.get("snapshot_ref")
    as_of, binding = read_snapshot_time(token)
    with reader.read_snapshot() as scope:
        snapshot = bind_read_snapshot(query.scope(), scope.state_fingerprint(), token, as_of=as_of, binding=binding)
        records, page = scope.page(query)
        metrics = page.pop("metrics")
        data = {
            "entities": resource_rows(reader, records),
            "page": page,
            "metrics": metrics,
            "create_context": issue_write_context(
                kind + ":create", [kind + ".create"], reader.create_relations_snapshot()
            ),
        }
    return query_success(data, snapshot)


@api_endpoint
def resource_detail(kind, ref):
    single_value_arguments({"snapshot_ref"}, message="详情的查询条件不对，详情没有打开。请刷新页面后重新点开这一行。")
    reader = WorkbenchResourceQueryService(g.db, resource_kind(kind), current_app.logger)
    token = request.args.get("snapshot_ref")
    as_of, binding = read_snapshot_time(token)
    snap_scope = {"kind": kind, "entity_ref": ref}
    with reader.read_snapshot(capture_fingerprint=(token is not None)) as scope:
        snapshot = (
            rebind_read_snapshot(snap_scope, scope.state_fingerprint(), token, binding=binding)
            if token is not None
            else None
        )
        entity = resource_entity(reader, scope.detail(ref))
        if snapshot is None:
            snapshot = bind_read_snapshot(snap_scope, scope.state_fingerprint(), as_of=as_of)
    return query_success(entity, snapshot)


@api_endpoint
def resource_command(kind, action, ref=None):
    body = subject_command_body("资料")
    reader = WorkbenchResourceQueryService(g.db, resource_kind(kind), current_app.logger)
    normalized = reader.domain.normalize_input(action, body["input"])
    subject = kind + ":create" if ref is None else ref
    command = kind + "." + action

    def guard(ticket):
        preparation = reader.preparation_for(action, normalized, ref=ref)
        if action == "create":
            state = reader.create_relations_snapshot()
            checked = None
        else:
            identity = preparation.identity(kind, ref)
            state = checked = preparation.state(kind, identity.entity_key)
        ticket.confirm(state)
        return reader.domain.prepare(action, normalized, checked, preparation)

    outcome = WorkbenchCommandService(g.db, current_app.logger).execute(
        request_key=body["request_key"],
        action=command,
        context_ref=subject,
        normalized_input=normalized,
        admit_ticket=lambda: admit_write_context(body["write_token"], subject, command),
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
    with reader.read_snapshot(capture_fingerprint=False) as scope:
        facts = scope.summary_facts(as_of)
    # 读快照只读原始事实；日历周汇总与就绪度在读快照外算。汇总只做展示、不续读也不据此保存。
    return query_success(project_resource_summary(facts), unbound_snapshot(as_of))


def register_resource_routes(bp):
    register_downtime_routes(bp)
    bp.add_url_rule("/api/workbench/v1/entities/<kind>", view_func=resource_list, methods=["GET"])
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
