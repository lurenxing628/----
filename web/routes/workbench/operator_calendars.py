"""个人工作日历的读写路由。

写入照「编辑可操作设备」那条已跑通的链路：先用月份或范围的写令牌确认人员及日历事实没有变化，再进命令服务。
范围设置与清除共用一个两段式入口（先只读预检逐日结果，再确认），单日保存和清除是一段式，与全局日历页一致。
月票绑人员、默认工作时段修订号和当月原始日历事实（``month_facts``）；范围票绑人员、这次范围操作（含应用到与字段）
和逐日事实（``range_plan``）：签发的读取和写锁内的核对算同一份，核对不重建展示。
"""

from dataclasses import asdict

from flask import current_app, g, request

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_calendar import calendar_command_json, calendar_month_query
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.source_revisions import (
    OPERATOR_CALENDAR_SOURCE_KEYS,
    read_source_revisions,
)
from core.services.workbench.resource.operator_calendars import WorkbenchOperatorCalendarService
from core.services.workbench.resource.queries import WorkbenchResourceQueryService
from web.api_responses import json_response, query_success

from .api_responses import api_endpoint
from .read_context import bind_read_snapshot, current_snapshot_time, read_snapshot_time, unbound_snapshot
from .request_json import command_body, single_value_arguments
from .resource_action_context import BODY, PAGE_STALE_MESSAGE, json_body, read_endpoint
from .write_context import admit_write_context, issue_write_context

ACTIONS = {
    "upsert": "operator.calendar_upsert",
    "delete": "operator.calendar_delete",
    "range": "operator.calendar_range",
}


def _reader():
    return WorkbenchResourceQueryService(g.db, "operator", current_app.logger)


def _service(operator_code):
    return WorkbenchOperatorCalendarService(g.db, operator_code, current_app.logger)


def _operator_state(reader, ref):
    identity, record = reader.resolve_record(ref)
    return identity, {"identity": asdict(identity), "record": record}


def _month_input():
    return calendar_month_query(
        single_value_arguments(
            {"year", "month", "snapshot_ref"},
            message="个人日历的查询条件有重复或不支持的项，当前月份没有变化。请刷新页面后重新选择月份。",
        )
    )


def _range_binding(resource_state, request, days):
    """范围写令牌绑定的事实：人员、这次范围操作的纯 JSON 意图和逐日事实（``range_plan``）。"""
    return {"resource": resource_state, "request": request, "days": days}


def _month_write_binding(resource_state, facts, default_revision: int):
    """月度单日写令牌绑定的事实：人员、默认工作时段修订号和当月原始日历事实（``month_facts``）。"""
    return {"resource": resource_state, "workbench_calendar_defaults": default_revision, **facts}


@read_endpoint
def operator_calendar_month(ref):
    values, token = _month_input(), request.args.get("snapshot_ref")
    reader = _reader()
    as_of, read_binding = read_snapshot_time(token)
    with TransactionManager(g.db).transaction():
        identity, resource_state = _operator_state(reader, ref)
        revisions = read_source_revisions(g.db, OPERATOR_CALENDAR_SOURCE_KEYS)
        snapshot = bind_read_snapshot(
            {"kind": "operator_calendar", "ref": ref, **values},
            {"operator": resource_state, "revisions": revisions},
            token,
            as_of=as_of,
            binding=read_binding,
        )
        service = _service(identity.entity_key)
        month = service.month(**values, as_of=as_of)
        days = []
        for day in month["days"]:
            public = {
                **WorkbenchOperatorCalendarService.public_day(day),
                "default_periods": month["default_periods"],
                **{key: day[key] for key in ("day", "weekday", "is_weekend", "is_today")},
            }
            days.append(public)
        data = {
            key: month[key] for key in ("year", "month", "as_of", "time_basis", "previous_month", "next_month", "stats")
        }
        data.update(operator_ref=ref, days=days)
        # 月读只签单日保存与清除；范围设置与清除的能力和令牌只由范围预检签发，确认端也只认那一份。
        data["write_context"] = issue_write_context(
            ref,
            [ACTIONS["upsert"], ACTIONS["delete"]],
            _month_write_binding(resource_state, month["facts"], revisions["workbench_calendar_defaults"]),
        )
    return query_success(data, snapshot)


def _guarded_day(ref, ticket, day):
    """Confirm the Step 0 admitted month ticket against current facts under the write lock."""
    identity, resource_state = _operator_state(_reader(), ref)
    service = _service(identity.entity_key)
    facts = service.month_facts(int(day[:4]), int(day[5:7]))
    default_revision = read_source_revisions(g.db, ("workbench_calendar_defaults",))["workbench_calendar_defaults"]
    ticket.confirm(_month_write_binding(resource_state, facts, default_revision))
    return service, service.checked_day(facts, day)


def _guarded_range(ref, ticket, request, public_request):
    """Confirm the Step 0 admitted range ticket against the range's current day facts under the write lock."""
    identity, resource_state = _operator_state(_reader(), ref)
    service = _service(identity.entity_key)
    changes, days = service.range_plan(request)
    ticket.confirm(_range_binding(resource_state, public_request, days))
    return service, changes


@api_endpoint
def operator_calendar_command(ref, action):
    body = command_body(BODY, stale=PAGE_STALE_MESSAGE)
    payload = WorkbenchOperatorCalendarService.normalize(action, body["input"])

    def mutate(checked):
        service, checked_state = checked
        return service.apply_checked(action, payload, checked_state)

    outcome = WorkbenchCommandService(g.db, current_app.logger).execute(
        request_key=body["request_key"],
        action=ACTIONS[action],
        context_ref=ref,
        normalized_input={"operator_ref": ref, **calendar_command_json(payload)},
        admit_ticket=lambda: admit_write_context(body["write_token"], ref, ACTIONS[action]),
        guard=lambda ticket: _guarded_day(ref, ticket, payload["date"]),
        mutate=mutate,
    )
    return json_response(outcome)


@read_endpoint
def operator_calendar_range_preview(ref):
    body = json_body({"input"})
    request_range = WorkbenchOperatorCalendarService.normalize("range", body["input"])
    public_request = calendar_command_json(request_range)
    as_of = current_snapshot_time()
    reader = _reader()
    # 在同一读事务内核对人员并预检这段日期；预检结果不续读，确认时由写令牌核对人员、这次操作和逐日事实都没变。
    with TransactionManager(g.db).transaction():
        identity, resource_state = _operator_state(reader, ref)
        preview = _service(identity.entity_key).preview_range(request_range)
        data = {
            "operator_ref": ref,
            "range": public_request,
            "counts": preview["counts"],
            "days": preview["days"],
            "write_context": issue_write_context(
                ref, [ACTIONS["range"]], _range_binding(resource_state, public_request, preview["facts"])
            ),
        }
    return query_success(data, unbound_snapshot(as_of))


@api_endpoint
def operator_calendar_range_confirm(ref):
    body = command_body(BODY, stale=PAGE_STALE_MESSAGE)
    request_range = WorkbenchOperatorCalendarService.normalize("range", body["input"])
    public_request = calendar_command_json(request_range)

    def mutate(checked):
        service, changes = checked
        return service.apply_range(changes)

    outcome = WorkbenchCommandService(g.db, current_app.logger).execute(
        request_key=body["request_key"],
        action=ACTIONS["range"],
        context_ref=ref,
        normalized_input={"operator_ref": ref, **public_request},
        admit_ticket=lambda: admit_write_context(body["write_token"], ref, ACTIONS["range"]),
        guard=lambda ticket: _guarded_range(ref, ticket, request_range, public_request),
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
