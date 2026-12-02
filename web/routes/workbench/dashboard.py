"""Exclusive route hook. Mainline owns registration, receipt endpoint and schema."""

from typing import Any, List, Mapping, Tuple

from flask import current_app, g, request

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import MAX_BYTES, DashboardAnalysisQuery, DashboardQuery
from core.services.workbench import messages
from core.services.workbench.dashboard.commands import WorkbenchDashboardCommandService
from core.services.workbench.dashboard.facts import DashboardFacts
from core.services.workbench.dashboard.policy import read_history
from core.services.workbench.dashboard.service import WorkbenchDashboardService
from core.shared.refs import is_ref
from web.api_responses import (
    checked_query_response,
    deferred_envelope_tail,
    encode_json_bytes,
    json_response,
    query_envelope_tail,
)
from web.runtime_host import wall_clock

from .api_responses import api_endpoint
from .dashboard_analysis import dashboard_analysis, dashboard_candidate_comparison
from .read_budget import PLAN_READ_SLOTS
from .read_context import bind_revision_snapshot, page_integer, provisional_snapshot_ref, read_snapshot_time
from .request_json import BodyTexts, command_body, rejecter, single_value_arguments
from .write_context import admit_write_context, issue_write_context


def _arguments(detail, history):
    allowed = {"category", "status", "query", "sort", "direction", "page", "size", "source", "snapshot_ref"}
    if history:
        allowed.add("history_page")
    if not detail:
        allowed.update(("check_item_ref", "check_batch_ref"))
    single_value_arguments(allowed, message="值班台的筛选条件有重复或不支持的项，当前筛选没有变化。请刷新页面后重新选择。")
    numbers = {}
    for key, default in (("page", "1"), ("size", "20"), ("history_page", "1")):
        value = request.args.get(key, default)
        numbers[key] = page_integer(value)
    check_item_ref = request.args.get("check_item_ref")
    if check_item_ref is not None and not is_ref(check_item_ref):
        raise WorkbenchCommandRejected("invalid_input", "值班台核对条目编号无效。", 400)
    check_batch_ref = request.args.get("check_batch_ref")
    if check_batch_ref is not None and not is_ref(check_batch_ref):
        raise WorkbenchCommandRejected("invalid_input", "值班台核对批次编号无效。", 400)
    query = DashboardQuery(**{key: value for key, value in request.args.items() if key not in
                              ("page", "size", "snapshot_ref", "history_page", "check_item_ref", "check_batch_ref")},
                           number=numbers["page"], size=numbers["size"])
    token = request.args.get("snapshot_ref")
    if detail and not token:
        raise WorkbenchCommandRejected("snapshot_required", messages.STALE, 400)
    return query, token, numbers["history_page"], check_item_ref, check_batch_ref


def _history(repo, item_ref, number, size, *, total):
    """Read history in the same snapshot, after ``load_detail_item`` already verified ``item_ref``'s identity,
    and report it only after the item is known to be in scope."""
    try:
        return read_history(repo, item_ref, number, size, total=total), None
    except WorkbenchCommandRejected as exc:
        return None, exc


def _provisional_write_context(_subject_ref, actions, _guard):
    return {
        "write_token": provisional_snapshot_ref(),
        "expires_at": "1970-01-01T00:00:00",
        "capabilities": {action: True for action in actions},
        "blocked_reasons": [],
    }


def _encode_dashboard_slices(result: Mapping[str, Any], field_name: str) -> Tuple[bytes, bytes]:
    before: List[bytes] = []
    after: List[bytes] = []
    for key, value in sorted(result.items()):
        if key == field_name:
            continue
        pair = encode_json_bytes(key) + b":" + encode_json_bytes(value)
        if key < field_name:
            before.append(pair)
        else:
            after.append(pair)
    prefix = b"{" + b",".join(before) + (b"," if before else b"") + encode_json_bytes(field_name) + b":"
    suffix = (b"," + b",".join(after) if after else b"") + b"}"
    return prefix, suffix


def _read_list():
    query, token, _, check_item_ref, check_batch_ref = _arguments(False, False)
    as_of, binding = read_snapshot_time(token)
    reader = WorkbenchDashboardService(g.db, context_factory=_provisional_write_context)
    with PLAN_READ_SLOTS.slot(lane=request.headers.get("X-Workbench-Read-Lane")):
        with reader.read_snapshot():
            revisions = DashboardFacts.precheck_binding(g.db, query.scope(), binding)
            sources = reader.load(as_of)
        # 读事务到此结束：整份看板的投影和指纹只用已读出的事实，算多久都不挡别人提交写入。
        data = reader.project(sources)
        analysis, analysis_error = None, None
        try:
            analysis = reader.analysis(sources, DashboardAnalysisQuery("overview"))
        except WorkbenchCommandRejected as exc:
            analysis_error = str(exc)
    result, page_items = reader.prepare_workspace(data, query, check_item_ref=check_item_ref)
    if check_batch_ref is not None:
        result["checked_batch"] = {
            "batch_ref": check_batch_ref,
            "in_plan": sources.facts.has_plan_batch_ref(check_batch_ref),
        }
    result["analysis"] = analysis
    result["analysis_error"] = analysis_error
    as_of_text = sources.facts.now.isoformat(timespec="seconds")
    prefix_bytes, suffix_bytes = _encode_dashboard_slices(result, "items")
    provisional_items_bytes = encode_json_bytes(result["items"])
    if binding is not None:
        snapshot = bind_revision_snapshot(
            query.scope(), token, as_of=as_of_text, binding=binding, revisions=revisions
        )
        outer_tail = query_envelope_tail(snapshot)
        outer_deferred = None
        total = (
            len(b'{"data":')
            + len(prefix_bytes)
            + len(provisional_items_bytes)
            + len(suffix_bytes)
            + len(outer_tail)
        )
    else:
        outer_prefix, outer_suffix, outer_tail_len = deferred_envelope_tail(as_of_text)
        outer_tail = b""
        outer_deferred = (outer_prefix, outer_suffix)
        total = (
            len(b'{"data":')
            + len(prefix_bytes)
            + len(provisional_items_bytes)
            + len(suffix_bytes)
            + outer_tail_len
        )
    if total > MAX_BYTES:
        raise WorkbenchCommandRejected("query_too_large", "这次要读的数据超过上限，请缩小范围后重试。", 413)
    issued_items = [
        {
            **pub,
            "write_context": issue_write_context(raw["item_ref"], reader.item_actions(raw), raw["_guard"]),
        }
        for pub, raw in zip(result["items"], page_items)
    ]
    issued_items_bytes = encode_json_bytes(issued_items)
    if outer_deferred is not None:
        snapshot = bind_revision_snapshot(
            query.scope(), token, as_of=as_of_text, binding=binding, revisions=revisions
        )
        parts: Tuple[bytes, ...] = (
            b'{"data":',
            prefix_bytes,
            issued_items_bytes,
            suffix_bytes,
            outer_deferred[0],
            snapshot["snapshot_ref"].encode("ascii"),
            outer_deferred[1],
        )
    else:
        parts = (b'{"data":', prefix_bytes, issued_items_bytes, suffix_bytes, outer_tail)
    return checked_query_response(parts, total)


def _read_item(item_ref, *, history=False):
    query, token, history_page, _, _ = _arguments(True, history)
    as_of, binding = read_snapshot_time(token)
    reader = WorkbenchDashboardService(g.db, context_factory=_provisional_write_context)
    with PLAN_READ_SLOTS.slot():
        with reader.read_snapshot():
            DashboardFacts.precheck_binding(g.db, query.scope(), binding)
            captured = reader.load_detail_item(item_ref, as_of, query)
            records = (
                _history(
                    reader.repo,
                    item_ref,
                    history_page,
                    query.size,
                    total=captured.saved["revision"] if captured.saved else 0,
                )
                if history
                else None
            )
        item = reader.project_detail_item(captured, query)
    snapshot = {"snapshot_ref": token, "as_of": as_of.isoformat(timespec="seconds")}
    provisional_public = reader.public_item(item)
    result: Any = {"item": provisional_public, "as_of": snapshot["as_of"], "scope": query.scope()}
    if records is not None:
        result["history"], error = records
        if error is not None:
            raise error
    prefix_bytes, suffix_bytes = _encode_dashboard_slices(result, "item")
    provisional_item_bytes = encode_json_bytes(provisional_public)
    outer_tail = query_envelope_tail(snapshot)
    total = (
        len(b'{"data":')
        + len(prefix_bytes)
        + len(provisional_item_bytes)
        + len(suffix_bytes)
        + len(outer_tail)
    )
    if total > MAX_BYTES:
        raise WorkbenchCommandRejected("query_too_large", "这次要读的数据超过上限，请缩小范围后重试。", 413)
    issued_public = {
        **provisional_public,
        "write_context": issue_write_context(item["item_ref"], reader.item_actions(item), item["_guard"]),
    }
    parts = (b'{"data":', prefix_bytes, encode_json_bytes(issued_public), suffix_bytes, outer_tail)
    return checked_query_response(parts, total)


@api_endpoint
def dashboard_list():
    return _read_list()


@api_endpoint
def dashboard_detail(item_ref):
    return _read_item(item_ref)


@api_endpoint
def dashboard_history(item_ref):
    return _read_item(item_ref, history=True)


_UNREADABLE = "提交的内容格式不正确，处置还没有保存。请刷新页面后重新填写。"
_COMMAND = BodyTexts(transport=_UNREADABLE, malformed=_UNREADABLE,
                     incomplete="提交的内容不完整或有多余项，处置还没有保存。请刷新页面后重新填写。")


def _command(item_ref, action):
    body = command_body(_COMMAND, stale="本页数据已过期，处置还没有保存。请刷新页面后重新填写。")
    if type(body["input"]) is not dict:
        rejecter(_COMMAND.incomplete)()
    service = WorkbenchDashboardCommandService(g.db, clock=wall_clock(current_app))
    result = service.execute(action, item_ref, body["input"], request_key=body["request_key"], admission=PLAN_READ_SLOTS.slot,
        admit_context=lambda subject, verb: admit_write_context(body["write_token"], subject, verb))
    return json_response(result)


@api_endpoint
def dashboard_transition(item_ref):
    return _command(item_ref, "transition")


@api_endpoint
def dashboard_reopen(item_ref):
    return _command(item_ref, "reopen")


def register_dashboard_routes(bp):
    root = "/api/workbench/v1/dashboard"
    for path, function, method in (("", dashboard_list, "GET"), ("/items/<item_ref>", dashboard_detail, "GET"),
                                   ("/analysis", dashboard_analysis, "GET"),
                                   ("/candidates/<candidate_ref>/comparison", dashboard_candidate_comparison, "GET"),
                                   ("/items/<item_ref>/history", dashboard_history, "GET"),
                                   ("/items/<item_ref>/transition", dashboard_transition, "POST"),
                                   ("/items/<item_ref>/reopen", dashboard_reopen, "POST")):
        bp.add_url_rule(root + path, view_func=function, methods=[method])
