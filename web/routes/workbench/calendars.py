"""Real WorkCalendar HTTP adapter; registration is explicitly owned by the host.

GET /api/workbench/v1/calendar/month?year=2026&month=9
POST /calendar/upsert|delete: {request_key,input:{date,fields?,expected_day,expected_default_revision}}
POST /calendar/range/preview: {input:{start_date,end_date,scope,operation,fields}}
POST /calendar/range/confirm: {request_key,input:{preview_ref}}

Month is one-based. Dates are factory-local ISO date keys, never UTC instants.
Reads close their read transaction before projecting; writes run ``execute_prefetched``: facts are read in a short
read transaction, the write is prepared outside any transaction and only written under the write lock.
"""

from flask import current_app, g

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_calendar import calendar_month_query
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.source_revisions import read_source_revisions
from core.services.workbench.resource.calendars import WorkbenchCalendarService
from core.shared.key_sets import keys_conform
from core.shared.refs import is_ref
from web.api_responses import json_response, query_success
from web.public_token_registry import preview_digest

from .api_responses import api_endpoint
from .calendar_defaults import register_calendar_defaults_routes
from .calendars_projection import calendar_day, calendar_preview, calendar_snapshot
from .request_json import BodyTexts, read_json_body, rejecter, single_value_arguments
from .request_params import current_snapshot_time
from .resource_action_context import extract_expected_revision
from .write_context import admit_preview, retain_preview, subject_command_body

RANGE_PREVIEW_SCOPE = "workbench-calendar-range-v1"
_RANGE_STALE_MESSAGE = "预检结果已失效，日历没有修改。请点「重新预检」。"
_DAY_STALE_MESSAGE = "该日期的日历或默认班制已变化，请刷新后再操作。"


def _service():
    return WorkbenchCalendarService(g.db, current_app.logger)


def _month_input():
    return calendar_month_query(
        single_value_arguments(
            {"year", "month"},
            message="工作日历的查询条件有重复或不支持的项，当前月份没有变化。请刷新页面后重新选择月份。",
        )
    )


def parse_expected_day(raw_input):
    """Parse ``expected_day`` (``None`` or ``{"calendar_ref": <48hex>, "revision": <int>}``) without mutating input."""
    if type(raw_input) is not dict or "expected_day" not in raw_input:
        raise WorkbenchCommandRejected("invalid_input", "日历保存缺少日期版本信息，请刷新页面后重新填写。", 400)
    raw_day = raw_input["expected_day"]
    if raw_day is None:
        expected_day = None
    elif (
        keys_conform(raw_day, ("calendar_ref", "revision"))
        and is_ref(raw_day["calendar_ref"])
        and type(raw_day["revision"]) is int
        and raw_day["revision"] > 0
    ):
        expected_day = (raw_day["calendar_ref"], raw_day["revision"])
    else:
        raise WorkbenchCommandRejected("invalid_input", "日历日期版本信息格式不正确，请刷新页面后重新填写。", 400)
    return expected_day, {key: value for key, value in raw_input.items() if key != "expected_day"}


def _current_day_token(state):
    identity = state["identity"]
    return None if identity is None else (identity["ref"], identity["revision"])


@api_endpoint
def calendar_month():
    values = _month_input()
    as_of = current_snapshot_time()
    domain = _service()
    with TransactionManager(g.db).transaction():
        reading = domain.month_reading(**values)
        default_revision = read_source_revisions(g.db, ("workbench_calendar_defaults",))["workbench_calendar_defaults"]
    month = domain.month(reading, as_of=as_of)
    days = []
    for day in month["days"]:
        state = calendar_snapshot(day)
        public = {
            **calendar_day(state),
            "day_revision": state["revision"],
            **{key: day[key] for key in ("day", "weekday", "is_weekend", "is_today")},
            "capabilities": {"calendar.upsert": True, "calendar.delete": True},
            "blocked_reasons": [],
        }
        days.append(public)
    data = {
        key: month[key]
        for key in ("year", "month", "as_of", "time_basis", "previous_month", "next_month", "stats", "default_periods")
    }
    data["default_revision"] = default_revision
    data["days"] = days
    return query_success(data, as_of)


@api_endpoint
def calendar_day_command(action):
    body = subject_command_body("日历")
    expected_day, rest = parse_expected_day(body["input"])
    expected_default_revision, clean_input = extract_expected_revision(
        rest,
        "expected_default_revision",
        message="日历保存缺少默认班制版本信息，请刷新页面后重新填写。",
    )
    domain = _service()
    payload = domain.normalize(action, clean_input)
    command, day = "calendar." + action, payload["date"]

    def prefetch():
        facts, stamp = domain.read_facts(day, day)
        before = domain.day_state(facts, day)
        if (
            _current_day_token(before) != expected_day
            or stamp.expected["workbench_calendar_defaults"] != expected_default_revision
        ):
            raise WorkbenchCommandRejected("stale_write", _DAY_STALE_MESSAGE)
        return domain.prepare_day(action, payload, facts, before), stamp

    outcome = WorkbenchCommandService(g.db, current_app.logger).execute_prefetched(
        action=command,
        prefetch=prefetch,
        confirm_in_lock=lambda _prepared: None,
        mutate=domain.write_day,
    )
    return json_response(outcome)


_PREVIEW_UNREADABLE = "提交的内容格式不正确，日历还没有修改。请刷新页面后重新点「预检变更」。"
_PREVIEW = BodyTexts(
    transport=_PREVIEW_UNREADABLE,
    malformed=_PREVIEW_UNREADABLE,
    incomplete="提交的内容有多余项，日历还没有修改。请刷新页面后重新点「预检变更」。",
)


def _preview_input():
    body = read_json_body(_PREVIEW)
    if not keys_conform(body, ("input",)):
        rejecter(_PREVIEW.incomplete)()
    return body["input"]


@api_endpoint
def calendar_range_preview():
    return _build_preview(_service(), _preview_input())


def _build_preview(domain, payload):
    now = current_snapshot_time()
    preview = domain.preview(payload, now=now)
    digest = preview_digest(
        {
            "request": preview.request,
            "dates": preview.dates,
            "expected_states": preview.expected_states,
            "expected_default_periods_json": preview.expected_default_periods_json,
        }
    )
    ref = retain_preview(
        RANGE_PREVIEW_SCOPE,
        target_identity=("calendar_range", preview.request["start_date"], preview.request["end_date"]),
        normalized_input=preview.for_retention(),
        preview_output_digest=digest,
    )
    data = calendar_preview(preview)
    data["preview_ref"] = ref
    data["capabilities"] = {"calendar.confirm": True}
    data["blocked_reasons"] = []
    return query_success(data, now)


@api_endpoint
def calendar_range_confirm():
    body = subject_command_body("日历")
    domain = _service()
    payload = domain.normalize("confirm", body["input"])
    ref = payload["preview_ref"]
    record = admit_preview(RANGE_PREVIEW_SCOPE, ref, stale_message=_RANGE_STALE_MESSAGE)
    preview = record.normalized_input
    outcome = WorkbenchCommandService(g.db, current_app.logger).execute_prefetched(
        action="calendar.confirm",
        prefetch=lambda: domain.prepare_range_confirm(preview),
        confirm_in_lock=lambda _prepared: None,
        mutate=domain.write_range,
    )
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
    bp.add_url_rule("/api/workbench/v1/calendar/range/confirm", view_func=calendar_range_confirm, methods=["POST"])
