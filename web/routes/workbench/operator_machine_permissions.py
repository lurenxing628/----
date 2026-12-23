"""人机授权路由：人员详情的可操作设备与设备详情的可操作人员，各自先预检整份清单再确认。"""

from flask import current_app, g, request

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.resource import machine_operator_permissions as machine_side
from core.services.workbench.resource import operator_machine_permissions as operator_side
from web.api_responses import json_response, query_success

from .api_responses import api_endpoint
from .read_context import current_snapshot_time, unbound_snapshot
from .request_json import preview_confirm_body
from .resource_action_context import BODY, EXPIRED_MESSAGE, STALE_REF_MESSAGE, json_body, read_endpoint
from .write_context import (
    admit_action_preview,
    admit_write_context,
    issue_write_context,
    preview_write_context,
    retain_action_preview,
)

SCOPE = "workbench-operator-machine-permissions-v1"
_SIDES = {
    "operator": {
        "service": operator_side.WorkbenchOperatorMachinePermissions,
        "operation": operator_side.OPERATION,
        "subject": "operator_ref",
        "mismatch": "预检与所选人员不一致，请重新预检。",
        "selection": "请选择刚才预检的设备关联。",
    },
    "machine": {
        "service": machine_side.WorkbenchMachineOperatorPermissions,
        "operation": machine_side.OPERATION,
        "subject": "machine_ref",
        "mismatch": "预检与所选设备不一致，请重新预检。",
        "selection": "请选择刚才预检的人员关联。",
    },
}


def _no_arguments():
    if request.args:
        raise WorkbenchCommandRejected("invalid_input", "授权资料不接受额外查询条件，请重新打开详情。", 400)


@api_endpoint
def operator_machine_choices(ref):
    """人员详情矩阵的候选设备：只读、不签票，保存仍用人员详情票。"""
    _no_arguments()
    as_of = current_snapshot_time()
    service = operator_side.WorkbenchOperatorMachinePermissions(g.db, current_app.logger)
    with service.reader.read_snapshot(capture_fingerprint=False):
        data = service.machine_choices(ref)
    return query_success(data, unbound_snapshot(as_of))


@api_endpoint
def machine_operator_permissions(ref):
    """设备详情授权区：列出的人员与写票绑定的当前授权出自同一次读取，保存的整份清单不会漏掉没看到的授权。"""
    _no_arguments()
    as_of = current_snapshot_time()
    service = machine_side.WorkbenchMachineOperatorPermissions(g.db, current_app.logger)
    with service.reader.read_snapshot(capture_fingerprint=False):
        current, operators = service.snapshot(ref)
        data = {
            "entity_ref": ref,
            "operators": operators,
            "write_context": issue_write_context(ref, [machine_side.OPERATION], current),
        }
    return query_success(data, unbound_snapshot(as_of))


@read_endpoint
def operator_machine_preview(ref):
    body = json_body({"machine_permissions", "write_token"})
    ticket = admit_write_context(body["write_token"], ref, "operator.update")
    return _preview("operator", ref, ticket, body["machine_permissions"], "expected_operator")


@read_endpoint
def machine_operator_preview(ref):
    body = json_body({"operator_refs", "write_token"})
    ticket = admit_write_context(body["write_token"], ref, machine_side.OPERATION)
    return _preview("machine", ref, ticket, body["operator_refs"], "expected_machine")


def _preview(side, ref, ticket, selection, expected):
    """预检不签读票：先纯内存归一校验再开读快照查闭包，写票核对预检里签入的写入主体事实；确认时整份重算比对。"""
    config = _SIDES[side]
    as_of = current_snapshot_time()
    preview = config["service"](g.db, current_app.logger).preview(ref, selection)
    value = preview.as_dict()
    ticket.confirm(value["request"][expected])
    preview_ref, expiry = retain_action_preview(SCOPE, preview)
    data = {
        config["subject"]: ref,
        "preview_ref": preview_ref,
        "expires_at": expiry,
        "rows": value["rows"],
        "summary": value["summary"],
        "write_context": preview_write_context(preview_ref, expiry, [config["operation"]]),
    }
    return query_success(data, unbound_snapshot(as_of))


def _admit_preview(side, ref, preview_ref, write_token):
    config = _SIDES[side]
    ticket = admit_action_preview(
        SCOPE,
        preview_ref,
        config["operation"],
        write_token,
        expired_message=EXPIRED_MESSAGE,
        mismatch_message=config["mismatch"],
    )
    # 地址里的人员或设备就是这次写入的主体；别人的预检不能在这里确认。
    if ticket.value.as_dict()["request"][config["subject"]] != ref:
        raise WorkbenchCommandRejected("stale_write", config["mismatch"])
    return ticket


def _confirm(side, ref):
    config = _SIDES[side]
    body = preview_confirm_body(BODY, stale_ref=STALE_REF_MESSAGE, mismatch=config["selection"])
    preview_ref = body["input"]["preview_ref"]
    outcome = WorkbenchCommandService(g.db, current_app.logger).execute(
        request_key=body["request_key"],
        action=config["operation"],
        context_ref=ref,
        normalized_input={"preview_ref": preview_ref},
        admit_ticket=lambda: _admit_preview(side, ref, preview_ref, body["write_token"]),
        guard=lambda ticket: ticket.confirm_live(),
        mutate=lambda preview: config["service"](g.db, current_app.logger).confirm(preview),
    )
    return json_response(outcome)


@api_endpoint
def operator_machine_confirm(ref):
    return _confirm("operator", ref)


@api_endpoint
def machine_operator_confirm(ref):
    return _confirm("machine", ref)


def register_operator_machine_routes(bp):
    operator = "/api/workbench/v1/entities/operator/<ref>/machine-permissions"
    bp.add_url_rule(operator + "/choices", view_func=operator_machine_choices, methods=["GET"])
    bp.add_url_rule(operator + "/preview", view_func=operator_machine_preview, methods=["POST"])
    bp.add_url_rule(operator + "/confirm", view_func=operator_machine_confirm, methods=["POST"])
    machine = "/api/workbench/v1/entities/machine/<ref>/operator-permissions"
    bp.add_url_rule(machine, view_func=machine_operator_permissions, methods=["GET"])
    bp.add_url_rule(machine + "/preview", view_func=machine_operator_preview, methods=["POST"])
    bp.add_url_rule(machine + "/confirm", view_func=machine_operator_confirm, methods=["POST"])
