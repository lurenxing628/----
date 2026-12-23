"""Standalone registration; every continuation validates the original read scope."""

import re
from urllib.parse import quote

from flask import Response, g, request

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_master_overview import invalid, read_scope
from core.services.workbench import messages
from core.services.workbench.master.overview import MasterOverviewService
from web.api_responses import query_success

from .api_responses import api_endpoint
from .read_context import bind_read_snapshot, current_snapshot_time
from .request_json import single_value_arguments

BASE = "/api/workbench/v1/master-overview"


def _request(extra=(), require_snapshot=False):
    allowed = {"scope", "snapshot_ref"} | set(extra)
    single_value_arguments(
        allowed, message="资料总览的查询条件有重复或不支持的项，当前筛选没有变化。请刷新页面后重新选择。"
    )
    scope = read_scope(request.args.get("scope", "{}"))
    token = request.args.get("snapshot_ref")
    if require_snapshot and not token:
        raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)
    return scope, token


def _binder(scope, token):
    """The ``bind_snapshot`` a read binds in its transaction: rebind ``token`` to ``scope``, or issue a fresh snapshot."""
    return lambda state, as_of: bind_read_snapshot(scope.scope(), state, token, as_of=as_of)


def _page(key):
    value = request.args.get(key, "1")
    if re.fullmatch(r"[1-9][0-9]{0,8}", value) is None:
        invalid("页码填写不对，列表没有变化。请回到第 1 页重新查询。")
    return int(value)


@api_endpoint
def master_overview_list():
    page = _page("page")
    scope, token = _request(("page",))
    view, snapshot = MasterOverviewService(g.db).read(
        as_of=current_snapshot_time(), bind_snapshot=_binder(scope, token)
    )
    return query_success(view.page(scope, page), snapshot)


@api_endpoint
def master_overview_detail(domain, ref):
    scope, token = _request(("section", "detail_page"), require_snapshot=True)
    section = request.args.get("section", "issues")
    if section not in ("issues", "relations", "fields"):
        invalid("要看的详情类别不对，详情没有打开。请刷新页面后重新点开这一行。")
    detail_page = _page("detail_page")
    view, snapshot = MasterOverviewService(g.db).read(
        as_of=current_snapshot_time(), bind_snapshot=_binder(scope, token)
    )
    return query_success(view.detail(scope, domain, ref, section, detail_page), snapshot)


@api_endpoint
def master_overview_locate(domain, ref):
    scope, token = _request()
    # 页内关联跳转带原读票，先核对来源没变；跨页首进无读票时不白签旧范围临时票，定位后只为目标范围签一张。
    bind_snapshot = (lambda _state, _as_of: None) if token is None else _binder(scope, token)
    view, _ = MasterOverviewService(g.db).read(as_of=current_snapshot_time(), bind_snapshot=bind_snapshot)
    target_scope, data = view.locate(scope, domain, ref)
    snapshot = bind_read_snapshot(target_scope.scope(), view.facts.snapshot_state, None, as_of=view.facts.as_of)
    return query_success(data, snapshot)


@api_endpoint
def master_overview_export():
    scope, token = _request(require_snapshot=True)
    view, snapshot = MasterOverviewService(g.db).read(
        as_of=current_snapshot_time(), bind_snapshot=_binder(scope, token)
    )
    content, count = view.csv(scope)
    filename = "基础资料待维护项.csv" if scope.view == "issues" else "基础资料清单.csv"
    response = Response(content, content_type="text/csv; charset=utf-8")
    response.headers.update(
        {
            "X-Workbench-Snapshot-Ref": snapshot["snapshot_ref"],
            "X-Workbench-Row-Count": str(count),
            "X-Workbench-As-Of": snapshot["as_of"],
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(filename),
        }
    )
    return response


def register_master_overview_routes(bp):
    bp.add_url_rule(BASE, view_func=master_overview_list, methods=["GET"])
    bp.add_url_rule(BASE + "/entities/<domain>/<ref>", view_func=master_overview_detail, methods=["GET"])
    bp.add_url_rule(BASE + "/locate/<domain>/<ref>", view_func=master_overview_locate, methods=["GET"])
    bp.add_url_rule(BASE + "/export", view_func=master_overview_export, methods=["GET"])
