"""Real WorkCalendar HTTP adapter; registration is explicitly owned by the host.

GET /api/workbench/v1/calendar/month?year=2026&month=9[&snapshot_ref=...]
POST /calendar/upsert|delete: {request_key,write_token,input:{date,fields?}}
POST /calendar/range/preview: {input:{start_date,end_date,scope,operation,fields},replace_preview_ref?}
POST /calendar/range/release: {input:{preview_ref}}
POST /calendar/range/confirm: {request_key,write_token,input:{preview_ref}}

Month is one-based. Dates are factory-local ISO date keys, never UTC instants.
This prototype edits the global calendar only (LEG-056/057); no owner identifiers
or personal-calendar writes are accepted. Existing personal/shift rules survive.
Short-lived contexts are not entity identities. Absent dates have entity/ref=null;
the first actual save allocates a permanent reference through existing triggers.
Reads close their read transaction before projecting; writes run ``execute_prefetched``: facts are read in a short
read transaction, the write is prepared outside any transaction and only written under the write lock.
"""

from flask import current_app, g, request

from core.errors import BusinessError, ValidationError
from core.infrastructure.transaction import TransactionManager
from core.models.workbench_calendar import calendar_command_json, calendar_month_query
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.source_revisions import CALENDAR_SOURCE_KEYS, read_source_revisions
from core.services.workbench.resource.calendars import WorkbenchCalendarService
from core.shared.key_sets import keys_conform
from web.api_responses import json_response, query_success

from .api_responses import api_endpoint
from .calendar_defaults import register_calendar_defaults_routes
from .calendars_preview import confirm_preview_live, release_preview, resolve_preview, retain_preview
from .calendars_projection import calendar_day, calendar_preview, calendar_snapshot
from .read_context import bind_read_snapshot, current_snapshot_time, read_snapshot_time, unbound_snapshot
from .request_json import BodyTexts, read_json_body, rejecter, single_value_arguments
from .write_context import (
    admit_write_context,
    issue_write_context,
    preview_write_context,
    subject_command_body,
    validate_preview_confirmation,
)


def _service():
    return WorkbenchCalendarService(g.db, current_app.logger)


def _month_input():
    return calendar_month_query(
        single_value_arguments(
            {"year", "month", "snapshot_ref"},
            message="工作日历的查询条件有重复或不支持的项，当前月份没有变化。请刷新页面后重新选择月份。",
        )
    )


def _day_subject(day):
    # A default date is an edit address, not a fabricated permanent entity ref.
    return "calendar:" + day


@api_endpoint
def calendar_month():
    values, token = _month_input(), request.args.get("snapshot_ref")
    as_of, read_binding = read_snapshot_time(token)
    domain = _service()
    with TransactionManager(g.db).transaction():
        revisions = read_source_revisions(g.db, CALENDAR_SOURCE_KEYS)
        snapshot = bind_read_snapshot(
            {"kind": "calendar", **values}, revisions, token, as_of=as_of, binding=read_binding
        )
        reading = domain.month_reading(**values)
    month = domain.month(reading, as_of=as_of)
    days = []
    for day in month["days"]:
        state = calendar_snapshot(day)
        public = {**calendar_day(state), **{key: day[key] for key in ("day", "weekday", "is_weekend", "is_today")}}
        public["write_context"] = issue_write_context(
            _day_subject(day["date"]), ["calendar.upsert", "calendar.delete"], state
        )
        days.append(public)
    data = {
        key: month[key]
        for key in ("year", "month", "as_of", "time_basis", "previous_month", "next_month", "stats", "default_periods")
    }
    data["days"] = days
    return query_success(data, snapshot)


@api_endpoint
def calendar_day_command(action):
    body = subject_command_body("日历")
    domain = _service()
    payload = domain.normalize(action, body["input"])
    subject, command, day = _day_subject(payload["date"]), "calendar." + action, payload["date"]

    def prefetch(ticket):
        facts, stamp = domain.read_facts(day, day)
        before = domain.day_state(facts, day)
        ticket.confirm_snapshot(before)
        return domain.prepare_day(action, payload, facts, before), stamp

    outcome = WorkbenchCommandService(g.db, current_app.logger).execute_prefetched(
        request_key=body["request_key"],
        action=command,
        context_ref=subject,
        normalized_input=calendar_command_json(payload),
        admit_ticket=lambda: admit_write_context(body["write_token"], subject, command),
        prefetch=prefetch,
        confirm_in_lock=lambda ticket, _facts_changed: ticket.confirm_live(),
        mutate=domain.write_day,
    )
    return json_response(outcome)


_PREVIEW_UNREADABLE = "提交的内容格式不正确，日历还没有修改。请刷新页面后重新点「预览变更」。"
_PREVIEW = BodyTexts(
    transport=_PREVIEW_UNREADABLE,
    malformed=_PREVIEW_UNREADABLE,
    incomplete="提交的内容有多余项，日历还没有修改。请刷新页面后重新点「预览变更」。",
)


def _preview_input():
    body = read_json_body(_PREVIEW)
    if not keys_conform(body, ("input",), ("replace_preview_ref",)):
        rejecter(_PREVIEW.incomplete)()
    replace_ref = body.get("replace_preview_ref")
    if replace_ref is not None and type(replace_ref) is not str:
        rejecter(_PREVIEW.incomplete)()
    return body["input"], replace_ref or None


@api_endpoint
def calendar_range_preview():
    payload, replace_ref = _preview_input()
    return _build_preview(_service(), payload, replace_ref=replace_ref)


def _build_preview(domain, payload, *, replace_ref=None):
    # 创建时刻、过期起点、快照时刻和登记表清理同用这一次取时。
    now = current_snapshot_time()
    preview = domain.preview(payload, now=now)
    context = preview_write_context(preview.preview_ref, preview.expires_at, ["calendar.confirm"])
    data = calendar_preview(preview)
    data["write_context"] = context
    retain_preview(preview, replace_ref=replace_ref)
    return query_success(data, unbound_snapshot(now))


@api_endpoint
def calendar_range_release():
    body = read_json_body(_PREVIEW)
    if not keys_conform(body, ("input",)):
        rejecter(_PREVIEW.incomplete)()
    payload = body["input"]
    if (
        not keys_conform(payload, ("preview_ref",))
        or type(payload["preview_ref"]) is not str
        or not payload["preview_ref"]
    ):
        rejecter(_PREVIEW.incomplete)()
    release_preview(payload["preview_ref"])
    return query_success({"released": True}, unbound_snapshot(current_snapshot_time()))


@api_endpoint
def calendar_range_confirm():
    body = subject_command_body("日历")
    domain = _service()
    payload = domain.normalize("confirm", body["input"])
    ref = payload["preview_ref"]

    def admit_ticket():
        preview = resolve_preview(ref)
        validate_preview_confirmation(body["write_token"], ref)
        return preview

    def confirm_in_lock(preview, _facts_changed):
        confirm_preview_live(preview)

    try:
        outcome = WorkbenchCommandService(g.db, current_app.logger).execute_prefetched(
            request_key=body["request_key"],
            action="calendar.confirm",
            context_ref=ref,
            normalized_input=payload,
            admit_ticket=admit_ticket,
            prefetch=domain.prepare_range_confirm,
            confirm_in_lock=confirm_in_lock,
            mutate=domain.write_range,
        )
    except WorkbenchCommandRejected as exc:
        if exc.status < 500:
            release_preview(ref)
        raise
    except (BusinessError, ValidationError):
        release_preview(ref)
        raise
    release_preview(ref)
    return json_response(outcome)


def register_calendar_routes(bp):
    register_calendar_defaults_routes(bp)
    bp.add_url_rule("/api/workbench/v1/calendar/month", view_func=calendar_month, methods=["GET"])
    for action in ("upsert", "delete"):
        bp.add_url_rule(
            "/api/workbench/v1/calendar/" + action,
            endpoint="calendar_" + action,
            view_func=calendar_day_command,
            defaults={"action": action},
            methods=["POST"],
        )
    bp.add_url_rule("/api/workbench/v1/calendar/range/preview", view_func=calendar_range_preview, methods=["POST"])
    bp.add_url_rule("/api/workbench/v1/calendar/range/release", view_func=calendar_range_release, methods=["POST"])
    bp.add_url_rule("/api/workbench/v1/calendar/range/confirm", view_func=calendar_range_confirm, methods=["POST"])
