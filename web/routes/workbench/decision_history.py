"""Archived history and complete native downloads through one read contract."""

from io import BytesIO

from flask import g, send_file

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_decision_history import QUERY_FIELDS
from core.services.workbench.decision_file_export import write_decision_xlsx
from web.api_responses import query_success

from .api_responses import api_endpoint
from .read_budget import PLAN_READ_SLOTS
from .read_context import snapshot_binder
from .request_json import single_value_arguments


def _query(extra=()):
    return single_value_arguments(QUERY_FIELDS + extra, message="筛选条件有误，请重新选择。", status=422)


@api_endpoint
def decision_history():
    values = _query()
    token = values.pop("snapshot_ref", None)
    with PLAN_READ_SLOTS.slot():
        from core.services.workbench.history.queries import read_decision_history

        data, snapshot = read_decision_history(g.db, values, bind_snapshot=snapshot_binder(token))
    return query_success(data, snapshot)


@api_endpoint
def decision_history_export():
    values = _query(("format", "section"))
    fmt, section, token = values.pop("format", None), values.pop("section", "entries"), values.pop("snapshot_ref", None)
    if (
        fmt not in ("csv", "xlsx")
        or section not in ("entries", "conditions", "configurations", "all")
        or fmt == "csv"
        and section == "all"
    ):
        raise WorkbenchCommandRejected(
            "invalid_input", "CSV 只能导出单项内容，导出全部内容请选择 Excel（XLSX）格式。", 422
        )
    if not token:
        raise WorkbenchCommandRejected("invalid_input", "请先刷新历史记录后再导出。", 422)
    with PLAN_READ_SLOTS.slot():
        from core.services.workbench.history.export import (
            HISTORY_EXPORT_VERSION,
            write_history_export,
        )
        from core.services.workbench.history.queries import read_history_all

        data, snapshot = read_history_all(
            g.db,
            values,
            section=None if section == "all" else section,
            export_format=fmt,
            bind_snapshot=snapshot_binder(token),
        )
    download = (
        write_decision_xlsx(write_history_export, data, snapshot, section)
        if fmt == "xlsx"
        else write_history_export(data, snapshot, fmt, section)
    )
    response = send_file(
        BytesIO(download.content),
        mimetype=download.mime_type,
        as_attachment=True,
        download_name=download.filename,
        max_age=0,
    )
    response.headers["X-Workbench-Snapshot-Ref"] = snapshot["snapshot_ref"]
    response.headers["X-Workbench-Export-Version"] = str(HISTORY_EXPORT_VERSION)
    response.headers["X-Workbench-Row-Count"] = str(download.row_count)
    return response


def register_decision_history_routes(bp):
    base = "/api/workbench/v1/scheduling/decision-history"
    bp.add_url_rule(base, view_func=decision_history, methods=["GET"])
    bp.add_url_rule(base + "/export", view_func=decision_history_export, methods=["GET"])
