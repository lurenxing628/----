"""Registration is owned by the main integrator; all report routes are GET-only."""

from __future__ import annotations

from flask import current_app, g, request

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_WINDOW_RESPONSE_BYTES
from core.models.workbench_report import reference
from core.services.workbench import messages
from core.services.workbench.facts.source_revisions import REPORT_SOURCE_KEYS
from core.services.workbench.report.columns import public_columns
from core.services.workbench.report.exports import export_table
from core.services.workbench.report.facts import WorkbenchReportFacts, project_report_facts
from core.services.workbench.report.queries import (
    report_detail,
    report_export_cohort,
    report_workspace,
)
from web.api_responses import encode_json_bytes, query_success_bytes

from .api_responses import api_endpoint
from .read_budget import PLAN_READ_SLOTS
from .report_request import arguments, download_response
from .reports_catalog import cached_report_facts, register_report_catalog_routes
from .request_params import current_snapshot_time, format_source_stamp, verify_source_stamp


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
    scope, topic, page, as_of, source_stamp = arguments(export, operation_ref is not None)
    if operation_ref is not None:
        reference(operation_ref)
    if export:
        format_name = request.args.get("format", "csv")
        if format_name not in ("csv", "xlsx"):
            raise WorkbenchCommandRejected("invalid_input", "只能导出 CSV 或 XLSX，请重新选择格式。", 400)
    reader = WorkbenchReportFacts(g.db, current_app.logger)
    if operation_ref is not None:
        assert as_of is not None and source_stamp is not None
        as_of_text = as_of.isoformat(timespec="seconds")
        with reader.read_snapshot() as snapshot:
            current_stamp = verify_source_stamp(snapshot.revisions, REPORT_SOURCE_KEYS, source_stamp)
            read = reader.read(
                snapshot.plan_context,
                scope,
                include_choices=False,
                revisions=snapshot.revisions,
                include_history=True,
                check_records_export_limit=False,
                operation_ref=operation_ref,
            )
        data = report_detail(project_report_facts(read), as_of)
        return query_success_bytes(
            encode_json_bytes(data),
            as_of_text,
            source_stamp=current_stamp,
            byte_limit=MAX_WINDOW_RESPONSE_BYTES,
            too_large_message="这次要读的报表数据太多，请缩小筛选范围后点「刷新」。",
        )
    if export:
        assert as_of is not None and source_stamp is not None
        as_of_text = as_of.isoformat(timespec="seconds")
        with PLAN_READ_SLOTS.slot():
            with reader.read_snapshot() as snapshot:
                verify_source_stamp(snapshot.revisions, REPORT_SOURCE_KEYS, source_stamp)
                read = reader.read(
                    snapshot.plan_context,
                    scope,
                    include_choices=False,
                    revisions=snapshot.revisions,
                    include_history=topic == "records",
                    check_records_export_limit=topic == "records",
                    operation_ref=None,
                )
            # 读事务已释放：下面只在内存里投影已读出的结果，仍占着读额度。
            data, rows, row_count = report_export_cohort(
                project_report_facts(read), as_of, topic, page, include_summary=format_name == "xlsx"
            )
            data["columns"] = public_columns(topic)
        # 读事务和读额度都已释放：文件只用已读出的结果生成，不挡别人提交写入。
        return download_response(export_table(data, rows, as_of_text, format_name, row_count), as_of_text)
    now = current_snapshot_time()
    as_of_text = now.isoformat(timespec="seconds")
    for _ in range(3):
        facts = cached_report_facts(reader, scope, include_choices=True)
        hydrate = (
            (lambda rep_refs, revs=facts["revisions"]: _hydrate_record_page(reader, rep_refs, expected_revisions=revs))
            if topic == "records"
            else None
        )
        try:
            data = report_workspace(facts, now, topic, page, hydrate_records=hydrate)
        except _ReportSnapshotAdvanced:
            continue
        break
    else:
        raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)
    stamp = format_source_stamp(facts["revisions"], REPORT_SOURCE_KEYS)
    data["columns"] = public_columns(topic)
    data["exports"] = {
        "url": "/api/workbench/v1/analytics/export",
        "formats": ["csv", "xlsx"],
        "scope": "all_filtered_rows",
    }
    return query_success_bytes(
        encode_json_bytes(data),
        as_of_text,
        source_stamp=stamp,
        byte_limit=MAX_WINDOW_RESPONSE_BYTES,
        too_large_message="这次要读的报表数据太多，请缩小筛选范围后点「刷新」。",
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
