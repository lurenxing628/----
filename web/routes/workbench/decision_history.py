"""Archived history and complete native downloads through one read contract."""

from contextlib import suppress

from flask import current_app, g, send_file

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_decision_history import QUERY_FIELDS
from core.services.workbench.history.export import HISTORY_EXPORT_VERSION, write_history_export
from core.services.workbench.history.queries import (
    DECISION_HISTORY_SOURCE_KEYS,
    read_decision_history,
    read_history_all,
)
from web.api_responses import query_success
from web.read_cache import TrialHistoryEntryCache, get_read_cache

from .api_responses import api_endpoint
from .read_budget import PLAN_READ_SLOTS
from .request_json import single_value_arguments
from .request_params import (
    current_snapshot_time,
    format_source_stamp,
    parse_as_of,
    parse_source_stamp,
    verify_source_stamp,
)


def _query(extra=()):
    return single_value_arguments(QUERY_FIELDS + extra, message="筛选条件有误，请重新选择。", status=422)


@api_endpoint
def decision_history():
    values = _query()
    as_of = current_snapshot_time()
    entry_cache = TrialHistoryEntryCache(get_read_cache(current_app))
    with PLAN_READ_SLOTS.slot():
        data, revisions = read_decision_history(g.db, values, entry_cache=entry_cache)
    stamp = format_source_stamp(revisions, DECISION_HISTORY_SOURCE_KEYS)
    return query_success(data, as_of, source_stamp=stamp)


@api_endpoint
def decision_history_export():
    values = _query(("format", "section", "as_of", "source_stamp"))
    fmt = values.pop("format", None)
    section = values.pop("section", "entries")
    raw_as_of = values.pop("as_of", None)
    raw_stamp = values.pop("source_stamp", None)
    if (
        fmt not in ("csv", "xlsx")
        or section not in ("entries", "conditions", "configurations", "all")
        or fmt == "csv"
        and section == "all"
    ):
        raise WorkbenchCommandRejected(
            "invalid_input", "CSV 只能导出单项内容，导出全部内容请选择 Excel（XLSX）格式。", 422
        )
    stamp = parse_source_stamp(raw_stamp, missing_message="请先刷新历史记录后再导出。", missing_status=422)
    _as_of, as_of_text = parse_as_of(raw_as_of)
    entry_cache = TrialHistoryEntryCache(get_read_cache(current_app))
    with PLAN_READ_SLOTS.slot():
        data = read_history_all(
            g.db,
            values,
            section=None if section == "all" else section,
            export_format=fmt,
            entry_cache=entry_cache,
            verify_revisions=lambda revs: verify_source_stamp(revs, DECISION_HISTORY_SOURCE_KEYS, stamp),
        )
    download = write_history_export(data, as_of_text, fmt, section)
    try:
        response = send_file(
            download.stream,
            mimetype=download.mime_type,
            as_attachment=True,
            download_name=download.filename,
            max_age=0,
        )
        response.headers["X-Workbench-As-Of"] = as_of_text
        response.headers["X-Workbench-Export-Version"] = str(HISTORY_EXPORT_VERSION)
        response.headers["X-Workbench-Row-Count"] = str(download.row_count)
        return response
    except BaseException:
        with suppress(OSError):
            download.stream.close()
        raise


def register_decision_history_routes(bp):
    base = "/api/workbench/v1/scheduling/decision-history"
    bp.add_url_rule(base, view_func=decision_history, methods=["GET"])
    bp.add_url_rule(base + "/export", view_func=decision_history_export, methods=["GET"])
