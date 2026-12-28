"""Report request shapes and downloads shared by the analytics and catalog routes."""

from __future__ import annotations

from datetime import datetime
from typing import Optional, Tuple

from flask import request, send_file

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_report import REPORT_SCOPE_KEYS, ReportPage, ReportScope
from core.services.workbench import messages
from core.services.workbench.report.columns import DEFAULT_REPORT_TOPIC, REPORT_TOPICS

from .request_json import single_value_arguments
from .request_params import page_integer, parse_as_of, parse_source_stamp


def _report_page(topic):
    sorts = tuple(REPORT_TOPICS[topic].sorts)
    sort = request.args["sort"] if "sort" in request.args else sorts[0]
    return ReportPage(
        page_integer(request.args.get("page", "1")),
        page_integer(request.args.get("size", "20")),
        sort,
        request.args.get("direction", "asc"),
        sorts,
    )


def arguments(
    export: bool = False, detail: bool = False
) -> Tuple[ReportScope, str, ReportPage, Optional[datetime], Optional[str]]:
    allowed = set(REPORT_SCOPE_KEYS) | {"topic", "page", "size", "sort", "direction"}
    if export or detail:
        allowed.update(("as_of", "source_stamp"))
    if export:
        allowed.add("format")
    single_value_arguments(allowed, message="报表的筛选条件有重复或不支持的项，请刷新页面后重新选择。")
    scope = ReportScope(**{key: request.args[key] for key in REPORT_SCOPE_KEYS if key in request.args})
    topic = request.args.get("topic", DEFAULT_REPORT_TOPIC)
    if topic not in REPORT_TOPICS:
        raise WorkbenchCommandRejected("invalid_input", "这个报表专题不支持，请从侧栏进入「报表中心」重新选择。", 400)
    page = _report_page(topic)
    if export or detail:
        as_of, _ = parse_as_of(request.args.get("as_of"))
        source_stamp = parse_source_stamp(
            request.args.get("source_stamp"),
            missing_message=messages.STALE,
            missing_status=400,
        )
        return scope, topic, page, as_of, source_stamp
    return scope, topic, page, None, None


def download_response(file, as_of_text: str):
    """CSV 和 XLSX 走同一个下载出口：``send_file`` 按块读 ``file.data`` 往外发，CSV 的 ``data`` 边读边编码，不带总长度。"""
    response = send_file(
        file.data, mimetype=file.content_type, as_attachment=True, download_name=file.filename, max_age=0
    )
    response.headers["X-Workbench-As-Of"] = as_of_text
    response.headers["X-Workbench-Row-Count"] = str(file.estimated_rows)
    return response
