"""Standalone registration; master-overview reads are stateless and export checks as_of + source_stamp."""

import re
from urllib.parse import quote

from flask import Response, g, request

from core.models.workbench_master_overview import invalid, read_scope
from core.services.workbench.facts.source_revisions import MASTER_OVERVIEW_SOURCE_KEYS
from core.services.workbench.master.overview import MasterOverviewService
from web.api_responses import query_success

from .api_responses import api_endpoint
from .request_json import single_value_arguments
from .request_params import (
    current_snapshot_time,
    format_source_stamp,
    parse_as_of,
    parse_source_stamp,
    verify_source_stamp,
)

BASE = "/api/workbench/v1/master-overview"


def _request(extra=()):
    allowed = {"scope"} | set(extra)
    single_value_arguments(allowed, message="资料总览的查询条件有重复或不支持的项，请刷新页面后重新选择。")
    return read_scope(request.args.get("scope", "{}"))


def _source_stamp(view):
    return format_source_stamp(view.facts.revisions, MASTER_OVERVIEW_SOURCE_KEYS, material_day=view.facts.material_day)


def _page(key):
    value = request.args.get(key, "1")
    if re.fullmatch(r"[1-9][0-9]{0,8}", value) is None:
        invalid("页码填写不对，请回到第 1 页重新查询。")
    return int(value)


@api_endpoint
def master_overview_list():
    page = _page("page")
    scope = _request(("page",))
    view = MasterOverviewService(g.db).read(as_of=current_snapshot_time())
    return query_success(view.page(scope, page), view.facts.as_of, source_stamp=_source_stamp(view))


@api_endpoint
def master_overview_detail(domain, ref):
    scope = _request(("section", "detail_page"))
    section = request.args.get("section", "issues")
    if section not in ("issues", "relations", "fields"):
        invalid("要看的详情类别不对，请刷新页面后重新点开这一行。")
    detail_page = _page("detail_page")
    view = MasterOverviewService(g.db).read(as_of=current_snapshot_time())
    return query_success(view.detail(scope, domain, ref, section, detail_page), view.facts.as_of)


@api_endpoint
def master_overview_locate(domain, ref):
    scope = _request()
    view = MasterOverviewService(g.db).read(as_of=current_snapshot_time())
    _target_scope, data = view.locate(scope, domain, ref)
    return query_success(data, view.facts.as_of, source_stamp=_source_stamp(view))


@api_endpoint
def master_overview_export():
    scope = _request(("as_of", "source_stamp"))
    _, as_of_text = parse_as_of(request.args.get("as_of"))
    provided_stamp = parse_source_stamp(
        request.args.get("source_stamp"),
        missing_message="导出条件缺少数据版本，请刷新页面后重新导出。",
    )
    view = MasterOverviewService(g.db).read(
        as_of=current_snapshot_time(),
        verify_revisions=lambda revs, day: verify_source_stamp(
            revs, MASTER_OVERVIEW_SOURCE_KEYS, provided_stamp, material_day=day
        ),
    )
    content, count = view.csv(scope)
    filename = "基础资料待维护项.csv" if scope.view == "issues" else "基础资料清单.csv"
    response = Response(content, content_type="text/csv; charset=utf-8")
    response.headers.update(
        {
            "X-Workbench-Row-Count": str(count),
            "X-Workbench-As-Of": as_of_text,
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(filename),
        }
    )
    return response


def register_master_overview_routes(bp):
    bp.add_url_rule(BASE, view_func=master_overview_list, methods=["GET"])
    bp.add_url_rule(BASE + "/entities/<domain>/<ref>", view_func=master_overview_detail, methods=["GET"])
    bp.add_url_rule(BASE + "/locate/<domain>/<ref>", view_func=master_overview_locate, methods=["GET"])
    bp.add_url_rule(BASE + "/export", view_func=master_overview_export, methods=["GET"])
