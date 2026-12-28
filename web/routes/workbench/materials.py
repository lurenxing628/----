"""First entity API; other resource pages remain unconnected until their contracts land."""

from __future__ import annotations

import re
from dataclasses import replace

from flask import current_app, g, request

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_material_query import MaterialPageRequest
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.material.queries import WorkbenchMaterialQueryService
from core.services.workbench.material.service import WorkbenchMaterialService, material_action_policy
from web.api_responses import json_response, query_success

from .api_responses import api_endpoint
from .request_json import single_value_arguments
from .request_params import current_snapshot_time
from .resource_action_context import extract_expected_revision
from .write_context import policy_capabilities, subject_command_body


def _services():
    logger = current_app.logger
    return WorkbenchMaterialQueryService(g.db, logger), WorkbenchMaterialService(g.db, logger)


def _page_request():
    allowed = {"query", "status", "page", "size", "sort", "direction"}
    single_value_arguments(
        allowed, message="物料列表的筛选条件有重复或不支持的项，当前筛选没有变化。请刷新页面后重新选择。"
    )
    values = {}
    for key, default in (("page", "1"), ("size", "20")):
        text = request.args.get(key, default)
        if re.fullmatch(r"[1-9][0-9]{0,6}", text) is None:
            raise WorkbenchCommandRejected(
                "invalid_input", "页码或每页条数填写不对，列表没有变化。请回到第 1 页重新查询。", 400
            )
        values[key] = int(text)
    return MaterialPageRequest(
        query=request.args.get("query", ""),
        status=request.args.get("status") or None,
        number=values["page"],
        size=values["size"],
        sort=request.args.get("sort", "business_code"),
        direction=request.args.get("direction", "asc"),
    )


def _policy(record):
    return material_action_policy(record.entity["relationships"]["batch_requirement_count"])


def material_row(record):
    """A list row with entity revision and pure action capabilities."""
    return {**record.entity, "revision": record.identity.revision, **policy_capabilities(_policy(record))}


def material_entity(record):
    return {**record.entity, "revision": record.identity.revision, **policy_capabilities(_policy(record))}


@api_endpoint
def material_list():
    scope = _page_request()
    as_of = current_snapshot_time()
    reader = WorkbenchMaterialQueryService(g.db, current_app.logger)
    with reader.read_snapshot() as fact_scope:
        records, page = fact_scope.page(scope)
        if scope.number > page["pages"]:
            records, page = fact_scope.page(replace(scope, number=page["pages"]))
        data = {
            "entities": [material_row(record) for record in records],
            "page": page,
            "metrics": fact_scope.metrics(scope),
            "capabilities": {"material.create": True},
            "blocked_reasons": [],
        }
    return query_success(data, as_of)


@api_endpoint
def material_detail(ref):
    single_value_arguments(set(), message="详情的查询条件不对，详情没有打开。请刷新页面后重新点开这一行。")
    as_of = current_snapshot_time()
    reader = WorkbenchMaterialQueryService(g.db, current_app.logger)
    with reader.read_snapshot() as scope:
        entity = material_entity(scope.detail(ref))
    return query_success(entity, as_of)


@api_endpoint
def material_command(action, ref=None):
    body = subject_command_body("物料")
    reader, domain = _services()
    if action == "create":
        expected_revision = None
        normalized = domain.normalize_input(action, body["input"])
    else:
        expected_revision, clean_input = extract_expected_revision(
            body["input"], message="物料资料缺少有效的版本信息，还没有保存。请刷新页面后重新填写。"
        )
        normalized = domain.normalize_input(action, clean_input)
    command = "material." + action

    def guard():
        record = None if action == "create" else reader.detail(ref)
        if record is not None and record.identity.revision != expected_revision:
            raise WorkbenchCommandRejected("stale_write", "物料资料已经变化，还没有保存。请刷新页面后重新核对。")
        return domain.prepare_checked(action, normalized, None if record is None else record.state)

    outcome = WorkbenchCommandService(g.db, current_app.logger).execute(
        action=command,
        guard=guard,
        mutate=domain.apply_prepared,
    )
    return json_response(outcome)


def register_material_routes(bp):
    bp.add_url_rule("/api/workbench/v1/entities/material", view_func=material_list, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/entities/material/<ref>", view_func=material_detail, methods=["GET"])
    bp.add_url_rule(
        "/api/workbench/v1/entities/material/create",
        endpoint="material_create",
        view_func=material_command,
        defaults={"action": "create"},
        methods=["POST"],
    )
    for action in ("update", "delete"):
        bp.add_url_rule(
            "/api/workbench/v1/entities/material/<ref>/" + action,
            endpoint="material_" + action,
            view_func=material_command,
            defaults={"action": action},
            methods=["POST"],
        )
