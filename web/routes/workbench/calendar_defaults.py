"""Read and update default work periods without changing per-date overrides."""

from flask import current_app, g, request

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.resource.calendar_defaults import WorkbenchCalendarDefaultsService
from web.api_responses import json_response, query_success

from .api_responses import api_endpoint
from .read_context import current_snapshot_time, unbound_snapshot
from .request_json import command_body
from .resource_action_context import BODY, PAGE_STALE_MESSAGE
from .write_context import admit_write_context, issue_write_context

SUBJECT, ACTION = "calendar-defaults", "calendar.defaults"


@api_endpoint
def calendar_defaults_read():
    if request.args:
        raise WorkbenchCommandRejected("invalid_input", "默认工作时间读取条件不正确。", 400)
    as_of = current_snapshot_time()
    with TransactionManager(g.db).transaction():
        state = WorkbenchCalendarDefaultsService(g.db).snapshot()
        context = issue_write_context(SUBJECT, [ACTION], state.write_binding)
    # 默认工作时间只读这一次、不续读；保存时由写令牌核对它没变。
    return query_success(
        {"periods": state.facts.period_dicts(), "hours": state.facts.hours, "write_context": context},
        unbound_snapshot(as_of),
    )


@api_endpoint
def calendar_defaults_write():
    body = command_body(BODY, stale=PAGE_STALE_MESSAGE)
    service = WorkbenchCalendarDefaultsService(g.db)
    admitted = service.normalize(body["input"])

    def guard(ticket):
        state = service.snapshot()
        ticket.confirm(state.write_binding)
        return state

    result = WorkbenchCommandService(g.db, current_app.logger).execute(
        request_key=body["request_key"],
        action=ACTION,
        context_ref=SUBJECT,
        normalized_input=admitted.command_input,
        admit_ticket=lambda: admit_write_context(body["write_token"], SUBJECT, ACTION),
        guard=guard,
        mutate=lambda state: service.apply_checked(admitted, state),
    )
    return json_response(result)


def register_calendar_defaults_routes(bp):
    bp.add_url_rule("/api/workbench/v1/calendar/defaults", view_func=calendar_defaults_read, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/calendar/defaults", view_func=calendar_defaults_write, methods=["POST"])
