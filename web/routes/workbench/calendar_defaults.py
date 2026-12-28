"""Read and update default work periods without changing per-date overrides."""

from flask import current_app, g, request

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.source_revisions import read_source_revisions
from core.services.workbench.resource.calendar_defaults import WorkbenchCalendarDefaultsService
from web.api_responses import json_response, query_success

from .api_responses import api_endpoint
from .request_json import command_body
from .request_params import current_snapshot_time
from .resource_action_context import BODY, PAGE_STALE_MESSAGE, extract_expected_revision

ACTION = "calendar.defaults"


@api_endpoint
def calendar_defaults_read():
    if request.args:
        raise WorkbenchCommandRejected("invalid_input", "默认工作时间读取条件不正确。", 400)
    as_of = current_snapshot_time()
    with TransactionManager(g.db).transaction():
        state = WorkbenchCalendarDefaultsService(g.db).snapshot()
        default_revision = read_source_revisions(g.db, ("workbench_calendar_defaults",))["workbench_calendar_defaults"]
    return query_success(
        {
            "periods": state.facts.period_dicts(),
            "hours": state.facts.hours,
            "default_revision": default_revision,
            "capabilities": {ACTION: True},
            "blocked_reasons": [],
        },
        as_of,
    )


@api_endpoint
def calendar_defaults_write():
    body = command_body(BODY)
    expected_default_revision, clean_input = extract_expected_revision(
        body["input"],
        "expected_default_revision",
        message="默认工作时间缺少有效的版本信息，还没有保存。请刷新页面后重新填写。",
    )
    service = WorkbenchCalendarDefaultsService(g.db)
    admitted = service.normalize(clean_input)

    def guard():
        current_default_revision = read_source_revisions(g.db, ("workbench_calendar_defaults",))[
            "workbench_calendar_defaults"
        ]
        if current_default_revision != expected_default_revision:
            raise WorkbenchCommandRejected("stale_write", PAGE_STALE_MESSAGE)
        return service.snapshot()

    result = WorkbenchCommandService(g.db, current_app.logger).execute(
        action=ACTION,
        guard=guard,
        mutate=lambda state: service.apply_checked(admitted, state),
    )
    return json_response(result)


def register_calendar_defaults_routes(bp):
    bp.add_url_rule("/api/workbench/v1/calendar/defaults", view_func=calendar_defaults_read, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/calendar/defaults", view_func=calendar_defaults_write, methods=["POST"])
