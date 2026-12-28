"""Process facets share the full process snapshot and retain other column rules."""

import re

from flask import current_app, g, request

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_process_table_query import (
    DUPLICATE_QUERY_MESSAGE,
    process_table_request,
    validate_process_facet_request,
)
from core.services.workbench.process.queries import WorkbenchProcessQueryService
from core.shared.strict_json import load_strict_json
from web.api_responses import query_success

from .api_responses import api_endpoint
from .request_json import rejecter, single_value_arguments
from .request_params import current_snapshot_time


def _positive(key, default):
    value = request.args.get(key, str(default))
    if re.fullmatch(r"[1-9][0-9]{0,6}", value) is None:
        raise WorkbenchCommandRejected(
            "invalid_input", "页码或每页数量填写不对，筛选选项没有变化。请回到第 1 页重新查询。", 400
        )
    return int(value)


@api_endpoint
def process_facets(column, selection=False):
    allowed = {"scope", "query", "page", "size"}
    single_value_arguments(
        allowed, message="列筛选的查询条件有重复或不支持的项，筛选没有变化。请刷新页面后重新打开列筛选。"
    )
    scope = load_strict_json(
        request.args.get("scope", "{}"),
        on_malformed=rejecter("筛选内容读不出来，筛选没有变化。请点「清除筛选」后重新选择。"),
        on_duplicate=rejecter(DUPLICATE_QUERY_MESSAGE),
    )
    query = process_table_request(scope)
    search, number, size = request.args.get("query", ""), _positive("page", 1), _positive("size", 100)
    validate_process_facet_request(column, search, number, size)
    if selection and number != 1:
        raise WorkbenchCommandRejected(
            "invalid_input", "「全选当前筛选」不分页，这次没有翻页。请直接点「全选当前筛选」。", 400
        )
    as_of = current_snapshot_time()
    reader = WorkbenchProcessQueryService(g.db, current_app.logger)
    with reader.read_snapshot() as fact_scope:
        data = (
            fact_scope.facet_selection(query, column, search)
            if selection
            else fact_scope.facets(query, column, search, number, size)
        )
    return query_success(data, as_of)


def register_process_table_routes(bp):
    bp.add_url_rule("/api/workbench/v1/process-table/facets/<column>", view_func=process_facets, methods=["GET"])
    bp.add_url_rule(
        "/api/workbench/v1/process-table/facet-selection/<column>",
        endpoint="process_facet_selection",
        view_func=process_facets,
        defaults={"selection": True},
        methods=["GET"],
    )
