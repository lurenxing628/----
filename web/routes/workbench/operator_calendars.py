"""个人工作日历的读写路由。

单日保存与清除走范式 ①（核对人员修订号、单日身份修订元组与默认工作时段修订号）；
范围设置与清除走范式 ③（先只读预检并登记 PreviewRegistry，再按 preview_ref 锁内重算核摘要写入）。
"""

from flask import current_app, g

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_calendar import calendar_command_json, calendar_month_query
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.source_revisions import read_source_revisions
from core.services.workbench.resource.operator_calendars import WorkbenchOperatorCalendarService
from core.services.workbench.resource.queries import WorkbenchResourceQueryService
from web.api_responses import json_response, query_success
from web.public_token_registry import preview_digest

from .api_responses import api_endpoint
from .calendars import parse_expected_day
from .request_json import command_body, preview_confirm_body, single_value_arguments
from .request_params import current_snapshot_time
from .resource_action_context import (
    BODY,
    CONFIRM_MISMATCH_MESSAGE,
    EXPIRED_MESSAGE,
    STALE_REF_MESSAGE,
    extract_expected_revision,
    json_body,
    read_endpoint,
)
from .write_context import admit_preview, retain_preview

ACTIONS = {
    "upsert": "operator.calendar_upsert",
    "delete": "operator.calendar_delete",
    "range": "operator.calendar_range",
}
RANGE_PREVIEW_SCOPE = "workbench-operator-calendar-range-v1"
_DAY_STALE_MESSAGE = "该日期的个人日历、人员资料或默认班制已变化，请刷新后再操作。"
_RANGE_MISMATCH_MESSAGE = "预检结果与当前人员日历范围操作对不上，请点「重新预检」。"


def _reader():
    return WorkbenchResourceQueryService(g.db, "operator", current_app.logger)


def _service(operator_code):
    return WorkbenchOperatorCalendarService(g.db, operator_code, current_app.logger)


def _month_input():
    return calendar_month_query(
        single_value_arguments(
            {"year", "month"},
            message="个人日历的查询条件有重复或不支持的项，当前月份没有变化。请刷新页面后重新选择月份。",
        )
    )


def _current_day_token(state):
    identity = state["identity"]
    return None if identity is None else (identity["ref"], identity["revision"])


def _range_digest(operator_ref, public_request, counts, days):
    return preview_digest({"operator_ref": operator_ref, "range": public_request, "counts": counts, "days": days})


@read_endpoint
def operator_calendar_month(ref):
    values = _month_input()
    reader = _reader()
    as_of = current_snapshot_time()
    with TransactionManager(g.db).transaction():
        identity, _record = reader.resolve_record(ref)
        default_revision = read_source_revisions(g.db, ("workbench_calendar_defaults",))["workbench_calendar_defaults"]
        service = _service(identity.entity_key)
        month = service.month(**values, as_of=as_of)
        days = []
        for day in month["days"]:
            day_identity = day["identity"]
            public = {
                **WorkbenchOperatorCalendarService.public_day(day),
                "day_revision": None if day_identity is None else day_identity["revision"],
                "default_periods": month["default_periods"],
                **{key: day[key] for key in ("day", "weekday", "is_weekend", "is_today")},
            }
            days.append(public)
        data = {
            key: month[key] for key in ("year", "month", "as_of", "time_basis", "previous_month", "next_month", "stats")
        }
        data.update(
            operator_ref=ref,
            operator_revision=identity.revision,
            default_revision=default_revision,
            days=days,
            capabilities={ACTIONS["upsert"]: True, ACTIONS["delete"]: True},
            blocked_reasons=[],
        )
    return query_success(data, as_of)


@api_endpoint
def operator_calendar_command(ref, action):
    body = command_body(BODY)
    expected_operator_revision, rest = extract_expected_revision(
        body["input"],
        "expected_operator_revision",
        message="个人日历保存缺少人员版本信息，请刷新页面后重新填写。",
    )
    expected_day, rest = parse_expected_day(rest)
    expected_default_revision, clean_input = extract_expected_revision(
        rest,
        "expected_default_revision",
        message="个人日历保存缺少默认班制版本信息，请刷新页面后重新填写。",
    )
    payload = WorkbenchOperatorCalendarService.normalize(action, clean_input)

    def guard():
        identity, _record = _reader().resolve_record(ref)
        service = _service(identity.entity_key)
        day = payload["date"]
        before = service.day_state(day, service.range_states(day, day))
        default_revision = read_source_revisions(g.db, ("workbench_calendar_defaults",))["workbench_calendar_defaults"]
        if (
            identity.revision != expected_operator_revision
            or _current_day_token(before) != expected_day
            or default_revision != expected_default_revision
        ):
            raise WorkbenchCommandRejected("stale_write", _DAY_STALE_MESSAGE)
        return service, before

    def mutate(checked):
        service, checked_state = checked
        return service.apply_checked(action, payload, checked_state)

    outcome = WorkbenchCommandService(g.db, current_app.logger).execute(
        action=ACTIONS[action],
        guard=guard,
        mutate=mutate,
    )
    return json_response(outcome)


@read_endpoint
def operator_calendar_range_preview(ref):
    body = json_body({"input"})
    raw_input = body["input"]
    if type(raw_input) is dict and "expected_operator_revision" in raw_input:
        expected_operator_revision, clean_input = extract_expected_revision(
            raw_input,
            "expected_operator_revision",
            message="个人日历范围预检的人员版本格式不正确，请刷新页面后重试。",
        )
    else:
        expected_operator_revision = None
        clean_input = raw_input
    request_range = WorkbenchOperatorCalendarService.normalize("range", clean_input)
    public_request = calendar_command_json(request_range)
    as_of = current_snapshot_time()
    reader = _reader()
    with TransactionManager(g.db).transaction():
        identity, _record = reader.resolve_record(ref)
        if expected_operator_revision is not None and identity.revision != expected_operator_revision:
            raise WorkbenchCommandRejected("stale_write", _DAY_STALE_MESSAGE)
        preview = _service(identity.entity_key).preview_range(request_range)
    digest = _range_digest(ref, public_request, preview["counts"], preview["days"])
    preview_ref = retain_preview(
        RANGE_PREVIEW_SCOPE,
        target_identity=("operator", ref, identity.revision),
        normalized_input={"operator_ref": ref, "request": request_range, "public_request": public_request},
        preview_output_digest=digest,
    )
    data = {
        "operator_ref": ref,
        "preview_ref": preview_ref,
        "range": public_request,
        "counts": preview["counts"],
        "days": preview["days"],
        "capabilities": {ACTIONS["range"]: True},
        "blocked_reasons": [],
    }
    return query_success(data, as_of)


@api_endpoint
def operator_calendar_range_confirm(ref):
    body = preview_confirm_body(BODY, stale_ref=STALE_REF_MESSAGE, mismatch=CONFIRM_MISMATCH_MESSAGE)
    preview_ref = body["input"]["preview_ref"]
    record = admit_preview(
        RANGE_PREVIEW_SCOPE,
        preview_ref,
        stale_message=EXPIRED_MESSAGE,
        mismatch_message=_RANGE_MISMATCH_MESSAGE,
    )
    retained = record.normalized_input
    if retained["operator_ref"] != ref:
        raise WorkbenchCommandRejected("stale_write", _RANGE_MISMATCH_MESSAGE)

    def guard():
        identity, _record = _reader().resolve_record(ref)
        if ("operator", ref, identity.revision) != record.target_identity:
            raise WorkbenchCommandRejected("stale_write", "预检之后人员资料或日历有变化，请点「重新预检」。")
        service = _service(identity.entity_key)
        changes, current_preview = service.plan_and_preview_range(retained["request"])
        current_digest = _range_digest(
            ref, retained["public_request"], current_preview["counts"], current_preview["days"]
        )
        if current_digest != record.preview_output_digest:
            raise WorkbenchCommandRejected("stale_write", "预检之后个人日历有变化，请点「重新预检」。")
        return service, changes

    def mutate(checked):
        service, changes = checked
        return service.apply_range(changes)

    outcome = WorkbenchCommandService(g.db, current_app.logger).execute(
        action=ACTIONS["range"],
        guard=guard,
        mutate=mutate,
    )
    return json_response(outcome)


def register_operator_calendar_routes(bp):
    base = "/api/workbench/v1/entities/operator/<ref>/calendar"
    bp.add_url_rule(base + "/month", view_func=operator_calendar_month, methods=["GET"])
    for action in ("upsert", "delete"):
        bp.add_url_rule(
            base + "/" + action,
            endpoint="operator_calendar_" + action,
            view_func=operator_calendar_command,
            defaults={"action": action},
            methods=["POST"],
        )
    bp.add_url_rule(base + "/range-preview", view_func=operator_calendar_range_preview, methods=["POST"])
    bp.add_url_rule(base + "/range-confirm", view_func=operator_calendar_range_confirm, methods=["POST"])
