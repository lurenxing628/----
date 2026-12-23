"""Registration is owned by the main integrator; all report routes are GET-only."""

from __future__ import annotations

from flask import current_app, g, request

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_WINDOW_RESPONSE_BYTES
from core.models.workbench_report import reference
from core.services.workbench import messages
from core.services.workbench.report.columns import public_columns
from core.services.workbench.report.exports import export_table
from core.services.workbench.report.facts import WorkbenchReportFacts, project_report_facts
from core.services.workbench.report.queries import (
    report_detail,
    report_export_cohort,
    report_workspace,
)
from web.api_responses import encode_json_bytes, query_success_issued_bytes

from .api_responses import api_endpoint
from .read_budget import PLAN_READ_SLOTS
from .read_context import DeferredReadSnapshot
from .report_request import arguments, download_response
from .reports_catalog import cached_report_facts, register_report_catalog_routes


class _ReportSnapshotAdvanced(Exception):
    """Raised when source revisions advance between cached analytics facts and page record hydration."""


def _hydrate_record_page(reader: WorkbenchReportFacts, report_refs, *, expected_revisions):
    with PLAN_READ_SLOTS.slot():
        hydrated = reader.load_page_reports(
            report_refs,
            expected_revisions=expected_revisions,
        )
    if hydrated is None:
        raise _ReportSnapshotAdvanced()
    return hydrated


def _read(export=False, operation_ref=None):
    scope, topic, page, token = arguments(export, operation_ref is not None)
    if operation_ref is not None:
        reference(operation_ref)
    if export:
        format_name = request.args.get("format", "csv")
        if format_name not in ("csv", "xlsx"):
            raise WorkbenchCommandRejected("invalid_input", "只能导出 CSV 或 XLSX，没有开始下载。请重新选择格式。", 400)
    reader = WorkbenchReportFacts(g.db, current_app.logger)
    snap = DeferredReadSnapshot(token)
    if operation_ref is not None:
        with reader.read_snapshot() as snapshot:
            read = reader.read(
                snapshot.plan_context,
                scope,
                bind_snapshot=snap.bind,
                include_choices=False,
                revisions=snapshot.revisions,
                include_history=True,
                check_records_export_limit=False,
                operation_ref=operation_ref,
            )
        data = report_detail(project_report_facts(read), snap.as_of)
    elif export:
        with PLAN_READ_SLOTS.slot():
            with reader.read_snapshot() as snapshot:
                read = reader.read(
                    snapshot.plan_context,
                    scope,
                    bind_snapshot=snap.bind,
                    include_choices=False,
                    revisions=snapshot.revisions,
                    include_history=topic == "records",
                    check_records_export_limit=topic == "records",
                    operation_ref=None,
                )
            # 读事务已释放：下面只在内存里投影已读出的结果，仍占着读额度。
            data, rows, decision = report_export_cohort(
                project_report_facts(read), snap.as_of, topic, page, include_summary=format_name == "xlsx"
            )
            data["columns"] = public_columns(topic)
        snapshot = snap.export_snapshot()
        # 读事务和读额度都已释放：文件只用已读出的结果生成；CSV 在发送时边编码边输出，不挡别人提交写入。
        return download_response(export_table(reader.engine, data, rows, snapshot, format_name, decision), snapshot)
    else:
        for _ in range(3):
            facts = cached_report_facts(reader, scope, snap, include_choices=True)
            hydrate = (
                (
                    lambda rep_refs, revs=facts["revisions"]: _hydrate_record_page(
                        reader, rep_refs, expected_revisions=revs
                    )
                )
                if topic == "records"
                else None
            )
            try:
                data = report_workspace(facts, snap.as_of, topic, page, hydrate_records=hydrate)
            except _ReportSnapshotAdvanced:
                if snap.token is not None:
                    raise WorkbenchCommandRejected("snapshot_stale", messages.STALE) from None
                continue
            break
        else:
            raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)
        data["columns"] = public_columns(topic)
        data["exports"] = {
            "url": "/api/workbench/v1/analytics/export",
            "formats": ["csv", "xlsx"],
            "scope": "all_filtered_rows",
        }
    return query_success_issued_bytes(
        encode_json_bytes(data),
        snapshot=snap.rebound,
        as_of_text=snap.as_of_text,
        issue_snapshot=snap.issue,
        byte_limit=MAX_WINDOW_RESPONSE_BYTES,
        too_large_message="这次要读的报表数据太多，系统没有给出不完整结果。请缩小筛选范围后点「刷新」。",
    )


@api_endpoint
def analytics():
    return _read()


@api_endpoint
def analytics_export():
    return _read(export=True)


@api_endpoint
def analytics_operation(operation_ref):
    return _read(operation_ref=operation_ref)


def register_report_routes(bp):
    bp.add_url_rule("/api/workbench/v1/analytics", view_func=analytics, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/analytics/export", view_func=analytics_export, methods=["GET"])
    bp.add_url_rule(
        "/api/workbench/v1/analytics/operations/<operation_ref>", view_func=analytics_operation, methods=["GET"]
    )
    register_report_catalog_routes(bp)
