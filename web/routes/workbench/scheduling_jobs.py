"""Explicit registration only. The host must connect and enable its worker dispatcher."""

from flask import current_app, g, request

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_job import validate_run_ref
from core.services.workbench.run.jobs import WorkbenchRunService, admit_input_ref
from core.shared.key_sets import keys_conform
from web.api_responses import json_response, query_success
from web.runtime_host import run_dispatcher, wall_clock

from .api_responses import api_endpoint
from .preflight import admit_preflight_input_token, evaluate_preflight_input, load_preflight_input
from .request_json import BodyTexts, command_body, read_json_body, rejecter
from .request_params import current_snapshot_time

_ENSURE_REQUEST_DB_EXTENSION = "aps.ensure_request_db"


def _service():
    dispatcher = run_dispatcher(current_app)
    enabled = current_app.config.get("WORKBENCH_RUN_JOBS_ENABLED") is True and dispatcher is not None
    return WorkbenchRunService(
        g.db,
        integration_enabled=enabled,
        input_loader=load_preflight_input,
        input_resolver=evaluate_preflight_input,
        input_admitter=admit_preflight_input_token,
        clock=wall_clock(current_app),
        input_consumed=dispatcher.is_input_consumed if dispatcher is not None else None,
    )


_BODY = BodyTexts(
    transport="提交的内容不完整，这次排产没有开始。请刷新页面后重新点「确认开始排产」。",
    malformed="提交的内容格式不正确，这次排产没有开始。请刷新页面后重新点「确认开始排产」。",
    incomplete="提交的内容不完整或有多余项，这次排产没有开始。请刷新页面后重新点「确认开始排产」。",
)


def _query(data, as_of):
    # Run lookups read live state; no read snapshot backs them.
    return query_success(data, as_of)


@api_endpoint
def preview_scheduling_run():
    value = read_json_body(_BODY)
    if not keys_conform(value, ("input_ref",)):
        rejecter(_BODY.incomplete)()
    admitted_input = admit_preflight_input_token(admit_input_ref(value["input_ref"]))
    now = current_snapshot_time()
    current_app.extensions[_ENSURE_REQUEST_DB_EXTENSION]()
    return _query(_service().preview(admitted_input, now=now), now)


@api_endpoint
def accept_scheduling_run():
    # 排产受理的业务输入是排产检查交回的 input_ref，不是普通命令的 input。
    value = command_body(_BODY, payload="input_ref")
    dispatcher = run_dispatcher(current_app)
    result = _service().accept(value["input_ref"], value["request_key"], runtime=dispatcher)
    response = json_response(result)
    response.status_code = 202
    return response


@api_endpoint
def get_scheduling_run(run_ref):
    if request.args:
        raise WorkbenchCommandRejected("invalid_input", "查询这次排产不需要其他条件。请直接点「刷新」。", 400)
    validate_run_ref(run_ref)
    as_of = current_snapshot_time()
    dispatcher = run_dispatcher(current_app)
    memory_status = dispatcher.get_memory_run_status(run_ref) if dispatcher is not None else None
    if memory_status is not None:
        return _query(memory_status, as_of)
    current_app.extensions[_ENSURE_REQUEST_DB_EXTENSION]()
    return _query(_service().get(run_ref), as_of)


def register_scheduling_job_routes(bp):
    bp.add_url_rule("/api/workbench/v1/scheduling/runs/preview", view_func=preview_scheduling_run, methods=["POST"])
    bp.add_url_rule("/api/workbench/v1/scheduling/runs", view_func=accept_scheduling_run, methods=["POST"])
    bp.add_url_rule("/api/workbench/v1/scheduling/runs/<run_ref>", view_func=get_scheduling_run, methods=["GET"])
