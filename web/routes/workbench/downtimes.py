"""Single-machine downtime read and idempotent write routes."""

from flask import current_app, g, request

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_downtime import normalize_downtime
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.resource.downtimes import WorkbenchDowntimeService
from web.api_responses import json_response, query_success

from .api_responses import api_endpoint
from .read_context import current_snapshot_time, unbound_snapshot
from .request_json import command_body
from .resource_action_context import BODY, PAGE_STALE_MESSAGE
from .write_context import admit_write_context, issue_write_context

ACTIONS = ["machine.downtime_" + action for action in ("create", "update", "cancel")]


@api_endpoint
def machine_downtimes(ref):
    if request.args:
        raise WorkbenchCommandRejected("invalid_input", "停机记录不接受额外查询条件，请重新打开设备详情。", 400)
    as_of = current_snapshot_time()
    service = WorkbenchDowntimeService(g.db, current_app.logger)
    with TransactionManager(g.db).transaction():
        state = service.snapshot(ref)
        data = {"entity_ref": ref, **service.public(state), "write_context": issue_write_context(ref, ACTIONS, state)}
    # 停机记录只读这一次、不续读；保存时由写令牌核对它没变。
    return query_success(data, unbound_snapshot(as_of))


@api_endpoint
def machine_downtime_command(ref, action):
    body = command_body(BODY, stale=PAGE_STALE_MESSAGE)
    payload = normalize_downtime(action, body["input"])
    service = WorkbenchDowntimeService(g.db, current_app.logger)
    name = "machine.downtime_" + action

    def guard(ticket):
        state = service.snapshot(ref)
        row = service.require_target(action, payload, state)
        ticket.confirm(state)
        return state, row

    return json_response(
        WorkbenchCommandService(g.db, current_app.logger).execute(
            request_key=body["request_key"],
            action=name,
            context_ref=ref,
            normalized_input=payload,
            admit_ticket=lambda: admit_write_context(body["write_token"], ref, name),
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
