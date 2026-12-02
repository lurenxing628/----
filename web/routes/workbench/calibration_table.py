"""Calibration facets bind all toolbar filters and every other column to one snapshot."""

from dataclasses import replace

from flask import g, request

from core.models.workbench_calibration import DUPLICATE_FILTER_MESSAGE, CalibrationQuery
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench import messages
from core.services.workbench.calibration.facts import evaluate_calibration
from core.services.workbench.calibration.service import WorkbenchCalibrationService, filtered_suggestions
from core.services.workbench.calibration.table import facet_data, validate_facet
from core.shared.key_sets import keys_conform
from core.shared.strict_json import load_strict_json
from web.api_responses import query_success

from .api_responses import api_endpoint
from .read_budget import PLAN_READ_SLOTS
from .read_context import (
    current_snapshot_time,
    fact_value,
    issue_read_facts,
    page_integer,
    rebind_read_snapshot,
    resolve_read_snapshot,
)
from .request_json import rejecter, single_value_arguments


def _facet_arguments(column, *, selection):
    single_value_arguments({"scope", "query", "page", "size", "snapshot_ref"},
                           message="列筛选的查询条件有重复或不支持的项，筛选没有变化。请刷新页面后重新打开列筛选。")
    scope = load_strict_json(
        request.args.get("scope", "{}"),
        on_malformed=rejecter("列筛选内容读不出来，筛选没有变化。请点「清除筛选」后重新选择。"),
        on_duplicate=rejecter(DUPLICATE_FILTER_MESSAGE),
    )
    if not keys_conform(scope, (), ("query", "part_ref", "source", "status", "deviation", "column_filters")):
        raise WorkbenchCommandRejected("invalid_input", "列筛选里有不支持的列，筛选没有变化。请刷新页面后重新打开列筛选。", 400)
    query = CalibrationQuery(**scope)
    if column in query.column_filters:
        query = replace(
            query,
            column_filters={key: value for key, value in query.column_filters.items() if key != column},
        )
    search = request.args.get("query", "")
    number = page_integer(request.args.get("page", "1"), max_digits=7)
    size = page_integer(request.args.get("size", "100"), max_digits=7)
    validate_facet(column, search, number, size)
    if selection and number != 1:
        raise WorkbenchCommandRejected("invalid_input", "「全选当前筛选」不分页，这次没有翻页。请直接点「全选当前筛选」。", 400)
    token = request.args.get("snapshot_ref")
    if (selection or number > 1) and not token:
        raise WorkbenchCommandRejected("snapshot_required", messages.STALE, 400)
    return query, search, number, size, token


@api_endpoint
def calibration_facets(column, selection=False):
    query, search, number, size, token = _facet_arguments(column, selection=selection)
    binding = resolve_read_snapshot(token) if token is not None else None
    service = WorkbenchCalibrationService(g.db)
    bound = {"kind": "calibration_table_facets", "scope": query.scope(), "column": column, "query": search, "size": size}
    with PLAN_READ_SLOTS.slot():
        with service.read_snapshot():
            if binding is not None:
                effective_as_of = binding.as_of_time
                snapshot, read = service.read_bound(
                    query, bind_snapshot=lambda content: rebind_read_snapshot(bound, content, token, binding=binding)
                )
            else:
                effective_as_of = current_snapshot_time()
                content = service.source_content()
                read = service.read(query)
        # 读事务已释放：样本评估和列筛选计数只在内存里用已读出的事实做，仍占着读额度。
        cell_cache = {}
        facts = evaluate_calibration(read, as_of=effective_as_of)
        rows = filtered_suggestions(facts["rows"], query, cell_cache=cell_cache, sort=False)
        data = facet_data(rows, column, search, number, size, selection=selection, cell_cache=cell_cache)
        if binding is None:
            snapshot = issue_read_facts(bound, fact_value(content), as_of=effective_as_of)
    return query_success(data, snapshot)


def register_calibration_table_routes(bp):
    bp.add_url_rule("/api/workbench/v1/calibration/facets/<column>", view_func=calibration_facets, methods=["GET"])
    bp.add_url_rule(
        "/api/workbench/v1/calibration/facet-selection/<column>",
        endpoint="calibration_facet_selection",
        view_func=calibration_facets,
        defaults={"selection": True},
        methods=["GET"],
    )
