"""人机授权路由：人员详情的可操作设备与设备详情的可操作人员，均走单步稀疏变动对确认。"""

from flask import current_app, g, request

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.resource import machine_operator_permissions as machine_side
from core.services.workbench.resource import operator_machine_permissions as operator_side
from core.shared.key_sets import keys_conform
from web.api_responses import json_response, query_success

from .api_responses import api_endpoint
from .request_json import command_body
from .request_params import current_snapshot_time
from .resource_action_context import BODY

_SIDES = {
    "operator": {
        "service": operator_side.WorkbenchOperatorMachinePermissions,
        "operation": operator_side.OPERATION,
    },
    "machine": {
        "service": machine_side.WorkbenchMachineOperatorPermissions,
        "operation": machine_side.OPERATION,
    },
}


def _no_arguments():
    if request.args:
        raise WorkbenchCommandRejected("invalid_input", "授权资料不接受额外查询条件，请重新打开详情。", 400)


@api_endpoint
def operator_machine_choices(ref):
    """人员详情矩阵的候选设备：只读、返回全部设备及工种资格。"""
    _no_arguments()
    as_of = current_snapshot_time()
    service = operator_side.WorkbenchOperatorMachinePermissions(g.db, current_app.logger)
    with service.reader.read_snapshot():
        data = service.machine_choices(ref)
    return query_success(data, as_of)


@api_endpoint
def machine_operator_permissions(ref):
    """设备详情授权区：列出已有授权人员与可新增的启用合格人员。"""
    _no_arguments()
    as_of = current_snapshot_time()
    service = machine_side.WorkbenchMachineOperatorPermissions(g.db, current_app.logger)
    with service.reader.read_snapshot():
        operators = service.snapshot(ref)
        data = {
            "entity_ref": ref,
            "operators": operators,
            "capabilities": {machine_side.OPERATION: True},
            "blocked_reasons": [],
        }
    return query_success(data, as_of)


def _confirm(side, ref):
    config = _SIDES[side]
    body = command_body(BODY)
    if not keys_conform(body["input"], ("changes",)):
        raise WorkbenchCommandRejected("invalid_input", "提交的授权变更格式不正确，数据没有改动。请刷新后重试。", 400)
    service = config["service"](g.db, current_app.logger)
    changes = service.normalize_changes(body["input"]["changes"])
    outcome = WorkbenchCommandService(g.db, current_app.logger).execute(
        action=config["operation"],
        guard=lambda: changes,
        mutate=lambda normalized_changes: service.apply_changes(ref, normalized_changes),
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
    bp.add_url_rule(operator + "/confirm", view_func=operator_machine_confirm, methods=["POST"])
    machine = "/api/workbench/v1/entities/machine/<ref>/operator-permissions"
    bp.add_url_rule(machine, view_func=machine_operator_permissions, methods=["GET"])
    bp.add_url_rule(machine + "/confirm", view_func=machine_operator_confirm, methods=["POST"])
