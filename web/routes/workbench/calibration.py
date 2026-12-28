"""Exclusive calibration GET endpoints; the main integrator owns registration."""

from datetime import datetime
from typing import Any, Dict, Optional, Tuple

from flask import g, request, send_file

from core.models.workbench_calibration import DUPLICATE_FILTER_MESSAGE, MAX_RESPONSE_BYTES, CalibrationQuery
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_execution_input import public_ref
from core.services.workbench import messages
from core.services.workbench.calibration.export import export_calibration
from core.services.workbench.calibration.facts import DetailSamplePageRequest
from core.services.workbench.calibration.service import (
    WorkbenchCalibrationService,
    calibration_workspace,
    export_suggestions,
    sample_reports_detail,
    suggestion_detail,
)
from core.services.workbench.facts.source_revisions import CALIBRATION_SOURCE_KEYS, read_source_revisions
from core.shared.strict_json import load_strict_json
from web.api_responses import encode_json_bytes, query_success, query_success_bytes

from .api_responses import api_endpoint
from .calibration_table import read_calibration_evaluated, register_calibration_table_routes
from .read_budget import PLAN_READ_SLOTS
from .request_json import rejecter, single_value_arguments
from .request_params import (
    current_snapshot_time,
    format_source_stamp,
    page_integer,
    parse_as_of,
    parse_source_stamp,
    verify_source_stamp,
)

_TOO_LARGE = "这次要读的校准明细超过 8 MB，请缩小筛选范围后点「刷新」。"
_SAMPLE_PAGE_PARAMS = ("excluded_page", "excluded_size", "sample_ref")


def _sample_page_request() -> DetailSamplePageRequest:
    excluded_page = page_integer(request.args.get("excluded_page", "1"), max_digits=7)
    excluded_size = page_integer(request.args.get("excluded_size", "10"), max_digits=3)
    if not 1 <= excluded_page <= 1000000 or not 1 <= excluded_size <= 100:
        raise WorkbenchCommandRejected("invalid_input", "完工记录页码须为1至1000000，每页须为1至100条。", 400)
    locate_sample_ref = request.args.get("sample_ref")
    if locate_sample_ref is not None:
        public_ref(locate_sample_ref)
    return DetailSamplePageRequest(
        excluded_page=excluded_page,
        excluded_size=excluded_size,
        locate_sample_ref=locate_sample_ref,
    )


def _arguments(
    *, export: bool, detail: bool, sample_paging: bool = False
) -> Tuple[CalibrationQuery, Optional[datetime], Optional[str], Optional[str]]:
    allowed = {
        "query",
        "part_ref",
        "source",
        "status",
        "deviation",
        "page",
        "size",
        "sort",
        "direction",
        "column_filters",
    }
    if export or detail:
        allowed.update(("as_of", "source_stamp"))
    if export:
        allowed.add("format")
    if sample_paging:
        allowed.update(_SAMPLE_PAGE_PARAMS)
    if not export and not detail:
        # 只有列表接受核对编号：它只问“这条建议在不在当前筛选结果里”，不进筛选范围。
        allowed.add("check_suggestion_ref")
    single_value_arguments(
        allowed, message="工时校准的筛选条件有重复或不支持的项，当前筛选没有变化。请刷新页面后重新选择。"
    )
    ignored = ("as_of", "source_stamp", "format", "page", "size", "check_suggestion_ref") + _SAMPLE_PAGE_PARAMS
    fields: Dict[str, Any] = {key: value for key, value in request.args.items() if key not in ignored}
    fields.update(
        number=page_integer(request.args.get("page", "1"), max_digits=7),
        size=page_integer(request.args.get("size", "20"), max_digits=7),
    )
    if "column_filters" in fields:
        fields["column_filters"] = load_strict_json(
            fields["column_filters"],
            on_malformed=rejecter("列筛选内容读不出来，当前筛选没有变化。请点「清除筛选」后重新选择。"),
            on_duplicate=rejecter(DUPLICATE_FILTER_MESSAGE),
        )
    query = CalibrationQuery(**fields)
    check_suggestion_ref = request.args.get("check_suggestion_ref")
    if check_suggestion_ref is not None:
        public_ref(check_suggestion_ref)
    if export or detail:
        as_of, _ = parse_as_of(request.args.get("as_of"))
        source_stamp = parse_source_stamp(
            request.args.get("source_stamp"),
            missing_message=messages.STALE,
            missing_status=400,
        )
        return query, as_of, source_stamp, check_suggestion_ref
    return query, None, None, check_suggestion_ref


def _list():
    query, _, _, check_suggestion_ref = _arguments(export=False, detail=False)
    as_of = current_snapshot_time()
    as_of_text = as_of.isoformat(timespec="seconds")
    chassis = read_calibration_evaluated(query, as_of=as_of)
    stamp = format_source_stamp(chassis.revisions, CALIBRATION_SOURCE_KEYS)
    data = calibration_workspace(
        chassis.evaluation,
        query,
        check_suggestion_ref=check_suggestion_ref,
        generated_at=as_of_text,
    )
    return query_success_bytes(
        encode_json_bytes(data),
        as_of_text,
        source_stamp=stamp,
        byte_limit=MAX_RESPONSE_BYTES,
        too_large_message=_TOO_LARGE,
    )


def _export():
    query, as_of, source_stamp, _ = _arguments(export=True, detail=False)
    format_name = request.args.get("format", "csv")
    if format_name not in ("csv", "xlsx"):
        raise WorkbenchCommandRejected("invalid_input", "只支持 CSV 或 XLSX 格式。", 400)
    assert as_of is not None and source_stamp is not None
    as_of_text = as_of.isoformat(timespec="seconds")
    chassis = read_calibration_evaluated(query, as_of=as_of, expected_stamp=source_stamp)
    rows = export_suggestions(chassis.evaluation, query)
    file = export_calibration(query.scope(), rows, as_of_text, format_name)
    response = send_file(
        file.data,
        mimetype=file.content_type,
        as_attachment=True,
        download_name=file.filename,
        max_age=0,
    )
    response.headers["X-Workbench-As-Of"] = as_of_text
    response.headers["X-Workbench-Row-Count"] = str(file.estimated_rows)
    return response


def _detail(suggestion_ref):
    query, as_of, source_stamp, _ = _arguments(export=False, detail=True, sample_paging=True)
    paging = _sample_page_request()
    public_ref(suggestion_ref)
    assert as_of is not None and source_stamp is not None
    as_of_text = as_of.isoformat(timespec="seconds")
    service = WorkbenchCalibrationService(g.db)
    with PLAN_READ_SLOTS.slot():
        with service.read_snapshot() as ledger_scope:
            revs = read_source_revisions(service.conn, CALIBRATION_SOURCE_KEYS)
            current_stamp = verify_source_stamp(revs, CALIBRATION_SOURCE_KEYS, source_stamp)
            detail = service.read_detail(
                ledger_scope,
                query,
                suggestion_ref,
                as_of=as_of,
                sample_paging=paging,
            )
        # 读事务已释放：只投影当页可见样本与入选修订，仍占着读额度。
        data = suggestion_detail(detail, query, as_of=as_of)
    return query_success(
        data,
        as_of_text,
        source_stamp=current_stamp,
        byte_limit=MAX_RESPONSE_BYTES,
        too_large_message=_TOO_LARGE,
    )


def _sample_reports(suggestion_ref, sample_ref):
    query, as_of, source_stamp, _ = _arguments(export=False, detail=True, sample_paging=False)
    public_ref(suggestion_ref)
    public_ref(sample_ref)
    assert as_of is not None and source_stamp is not None
    as_of_text = as_of.isoformat(timespec="seconds")
    service = WorkbenchCalibrationService(g.db)
    with PLAN_READ_SLOTS.slot():
        with service.read_snapshot() as ledger_scope:
            revs = read_source_revisions(service.conn, CALIBRATION_SOURCE_KEYS)
            current_stamp = verify_source_stamp(revs, CALIBRATION_SOURCE_KEYS, source_stamp)
            loaded = service.read_sample_reports(
                ledger_scope,
                query,
                suggestion_ref,
                sample_ref,
            )
        data = sample_reports_detail(loaded)
    return query_success(
        data,
        as_of_text,
        source_stamp=current_stamp,
        byte_limit=MAX_RESPONSE_BYTES,
        too_large_message=_TOO_LARGE,
    )


@api_endpoint
def calibration_list():
    return _list()


@api_endpoint
def calibration_detail(suggestion_ref):
    return _detail(suggestion_ref)


@api_endpoint
def calibration_sample_reports(suggestion_ref, sample_ref):
    return _sample_reports(suggestion_ref, sample_ref)


@api_endpoint
def calibration_export():
    return _export()


def register_calibration_routes(bp):
    bp.add_url_rule("/api/workbench/v1/calibration", view_func=calibration_list, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/calibration/export", view_func=calibration_export, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/calibration/<suggestion_ref>", view_func=calibration_detail, methods=["GET"])
    bp.add_url_rule(
        "/api/workbench/v1/calibration/<suggestion_ref>/samples/<sample_ref>/reports",
        view_func=calibration_sample_reports,
        methods=["GET"],
    )
    register_calibration_table_routes(bp)
