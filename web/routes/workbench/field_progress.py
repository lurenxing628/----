"""在制工序现场进度命令路由：预计完工、暂停让机与取消暂停。"""

from __future__ import annotations

from typing import Any, Dict

from flask import current_app, g

from core.models.workbench_command import validate_request_key
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.shared.key_sets import keys_conform
from web.api_responses import json_response
from web.routes.workbench.api_responses import api_endpoint
from web.runtime_host import wall_clock

from .request_json import BodyTexts, read_json_body, rejecter

_UNREADABLE = "提交的内容格式不正确，现场进度还没有保存。请刷新页面后重新填写。"
_COMMAND = BodyTexts(
    transport=_UNREADABLE,
    malformed=_UNREADABLE,
    incomplete="提交的内容不完整或有多余项，现场进度还没有保存。请刷新页面后重新填写。",
)


def _progress_command_body() -> Dict[str, Any]:
    body = read_json_body(_COMMAND)
    if not keys_conform(body, ("request_key", "input")) or type(body["input"]) is not dict:
        rejecter(_COMMAND.incomplete)()
    validate_request_key(body["request_key"])
    return body


@api_endpoint
def field_operation_finish_estimate(operation_ref: str):
    body = _progress_command_body()
    service = WorkbenchExecutionProgressService(g.db, clock=wall_clock(current_app))
    return json_response(
        service.set_finish_estimate(operation_ref, body["input"], request_key=body["request_key"])
    )


@api_endpoint
def field_operation_pause(operation_ref: str):
    body = _progress_command_body()
    service = WorkbenchExecutionProgressService(g.db, clock=wall_clock(current_app))
    return json_response(
        service.register_pause(operation_ref, body["input"], request_key=body["request_key"])
    )


@api_endpoint
def field_operation_pause_cancel(operation_ref: str):
    body = _progress_command_body()
    service = WorkbenchExecutionProgressService(g.db, clock=wall_clock(current_app))
    return json_response(
        service.cancel_pause(operation_ref, body["input"], request_key=body["request_key"])
    )


def register_field_progress_routes(bp) -> None:
    root = "/api/workbench/v1/execution/operations/<operation_ref>"
    for path, view in (
        ("/finish-estimate", field_operation_finish_estimate),
        ("/pause", field_operation_pause),
        ("/pause/cancel", field_operation_pause_cancel),
    ):
        bp.add_url_rule(root + path, view_func=view, methods=["POST"])
