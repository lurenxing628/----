"""Explicit GET registration only; sharing the admission URL never enables writes."""

import re

from flask import current_app, g, request

from core.models.workbench_run_history import RunHistoryScope, reject
from core.services.workbench.run.history import WorkbenchRunHistoryQueryService
from web.api_responses import query_success
from web.runtime_host import run_dispatcher

from .api_responses import api_endpoint
from .request_json import single_value_arguments
from .request_params import current_snapshot_time


def _integer(name: str, default: str) -> int:
    value = request.args.get(name, default)
    if re.fullmatch(r"[1-9][0-9]{0,6}", value) is None:
        reject("invalid_input", "页码或每页数量填写不对，列表没有变化。请回到第 1 页重新查询。")
    return int(value)


@api_endpoint
def run_history_list():
    allowed = ("page", "size", "state", "accepted_from", "accepted_to", "sort", "order")
    single_value_arguments(
        allowed, message="排产记录的筛选条件有重复或不支持的项，当前筛选没有变化。请刷新页面后重新选择。"
    )
    as_of = current_snapshot_time()
    scope = RunHistoryScope(
        state=request.args.get("state", "all"),
        accepted_from=request.args.get("accepted_from"),
        accepted_to=request.args.get("accepted_to"),
        sort=request.args.get("sort", "accepted_at"),
        order=request.args.get("order", "desc"),
        page=_integer("page", "1"),
        size=_integer("size", "20"),
    )
    dispatcher = run_dispatcher(current_app)
    active_run, recent_failures = dispatcher.session_runs() if dispatcher is not None else (None, [])
    data = WorkbenchRunHistoryQueryService(g.db).latest_catalog(
        scope, active_run=active_run, recent_failures=recent_failures
    )
    return query_success(data, as_of)


def register_run_history_routes(bp):
    bp.add_url_rule("/api/workbench/v1/scheduling/runs", view_func=run_history_list, methods=["GET"])
