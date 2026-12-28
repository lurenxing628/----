"""Single-machine downtime read and revision-checked write routes."""

from flask import current_app, g, request

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_downtime import normalize_downtime
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.resource.downtimes import WorkbenchDowntimeService
from web.api_responses import json_response, query_success

from .api_responses import api_endpoint
from .request_json import command_body
from .request_params import current_snapshot_time
from .resource_action_context import BODY, PAGE_STALE_MESSAGE

ACTIONS = ["machine.downtime_" + action for action in ("create", "update", "cancel")]


def _extract_expected_downtime_revision(raw_input):
    if type(raw_input) is not dict or "expected_downtime_revision" not in raw_input:
        raise WorkbenchCommandRejected("invalid_input", "停机资料缺少版本信息，请刷新后重新填写。", 400)
    revision = raw_input["expected_downtime_revision"]
    if type(revision) is not int or revision <= 0:
        raise WorkbenchCommandRejected("invalid_input", "停机资料版本格式不正确，请刷新后重新填写。", 400)
    return revision, {key: value for key, value in raw_input.items() if key != "expected_downtime_revision"}


@api_endpoint
def machine_downtimes(ref):
    if request.args:
        raise WorkbenchCommandRejected("invalid_input", "停机记录不接受额外查询条件，请重新打开设备详情。", 400)
    as_of = current_snapshot_time()
    service = WorkbenchDowntimeService(g.db, current_app.logger)
    with TransactionManager(g.db).transaction():
        state = service.snapshot(ref)
        public = service.public(state)
    rows = [{**row, "revision": raw["revision"]} for row, raw in zip(public["rows"], state["rows"])]
    data = {
        "entity_ref": ref,
        "rows": rows,
        "reasons": public["reasons"],
        "capabilities": {action: True for action in ACTIONS},
        "blocked_reasons": [],
    }
    return query_success(data, as_of)


@api_endpoint
def machine_downtime_command(ref, action):
    body = command_body(BODY)
    if action == "create":
        expected_revision = None
        payload = normalize_downtime(action, body["input"])
    else:
        expected_revision, clean_input = _extract_expected_downtime_revision(body["input"])
        payload = normalize_downtime(action, clean_input)
    service = WorkbenchDowntimeService(g.db, current_app.logger)
    name = "machine.downtime_" + action

    def guard():
        state = service.snapshot(ref)
        row = service.require_target(action, payload, state)
        if row is not None and row["revision"] != expected_revision:
            raise WorkbenchCommandRejected("stale_write", PAGE_STALE_MESSAGE)
        return state, row

    return json_response(
        WorkbenchCommandService(g.db, current_app.logger).execute(
            action=name,
            guard=guard,
            mutate=lambda checked: service.apply_normalized(ref, action, payload, checked[0], checked[1]),
        )
    )


def register_downtime_routes(bp):
    base = "/api/workbench/v1/entities/machine/<ref>/downtimes"
    bp.add_url_rule(base, view_func=machine_downtimes, methods=["GET"])
    for action in ("create", "update", "cancel"):
        bp.add_url_rule(
            base + "/" + action,
            endpoint="machine_downtime_" + action,
            view_func=machine_downtime_command,
            defaults={"action": action},
            methods=["POST"],
        )
