"""Exclusive calibration GET endpoints; the main integrator owns registration."""

from typing import Any, Dict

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
from core.shared.strict_json import load_strict_json
from web.api_responses import encode_json_bytes, query_success, query_success_issued_bytes

from .api_responses import api_endpoint
from .calibration_table import read_calibration_evaluated, register_calibration_table_routes
from .read_budget import PLAN_READ_SLOTS
from .read_context import (
    current_snapshot_time,
    issue_read_facts,
    page_integer,
    rebind_read_snapshot,
    resolve_read_snapshot,
)
from .request_json import rejecter, single_value_arguments

_TOO_LARGE = "这次要读的校准明细超过 8 MB，请缩小筛选范围后点「刷新」。"
_SAMPLE_PAGE_PARAMS = ("excluded_page", "excluded_size", "unbound_page", "unbound_size", "sample_ref")


def _sample_page_request() -> DetailSamplePageRequest:
    excluded_page = page_integer(request.args.get("excluded_page", "1"), max_digits=7)
    excluded_size = page_integer(request.args.get("excluded_size", "10"), max_digits=3)
    unbound_page = page_integer(request.args.get("unbound_page", "1"), max_digits=7)
    unbound_size = page_integer(request.args.get("unbound_size", "10"), max_digits=3)
    if (
        not 1 <= excluded_page <= 1000000
        or not 1 <= unbound_page <= 1000000
        or not 1 <= excluded_size <= 100
        or not 1 <= unbound_size <= 100
    ):
        raise WorkbenchCommandRejected("invalid_input", "完工记录页码须为1至1000000，每页须为1至100条。", 400)
    locate_sample_ref = request.args.get("sample_ref")
    if locate_sample_ref is not None:
        public_ref(locate_sample_ref)
    return DetailSamplePageRequest(
        excluded_page=excluded_page,
        excluded_size=excluded_size,
        unbound_page=unbound_page,
        unbound_size=unbound_size,
        locate_sample_ref=locate_sample_ref,
    )


def _arguments(*, export, detail, sample_paging=False):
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
        "snapshot_ref",
        "column_filters",
    }
    if export:
        allowed.add("format")
    if sample_paging:
        allowed.update(_SAMPLE_PAGE_PARAMS)
    if not export and not detail:
        # 只有列表接受核对编号：它只问“这条建议在不在当前筛选结果里”，不进筛选范围，也不进快照票绑定。
        allowed.add("check_suggestion_ref")
    single_value_arguments(
        allowed, message="工时校准的筛选条件有重复或不支持的项，当前筛选没有变化。请刷新页面后重新选择。"
    )
    ignored = ("snapshot_ref", "format", "page", "size", "check_suggestion_ref") + _SAMPLE_PAGE_PARAMS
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
    token = request.args.get("snapshot_ref")
    if (export or detail) and not token:
        raise WorkbenchCommandRejected("snapshot_required", messages.STALE, 400)
    check_suggestion_ref = request.args.get("check_suggestion_ref")
    if check_suggestion_ref is not None:
        public_ref(check_suggestion_ref)
    return query, token, check_suggestion_ref


def _list():
    query, token, check_suggestion_ref = _arguments(export=False, detail=False)
    binding = resolve_read_snapshot(token) if token is not None else None
    as_of = binding.as_of_time if binding is not None else current_snapshot_time()
    as_of_text = as_of.isoformat(timespec="seconds")
    chassis, snapshot = read_calibration_evaluated(
        query,
        as_of=as_of,
        token=token,
        binding=binding,
        scope_dict=query.scope(),
    )
    data = calibration_workspace(
        chassis.evaluation,
        query,
        clamp_page=binding is None,
        check_suggestion_ref=check_suggestion_ref,
        generated_at=as_of_text,
    )
    return query_success_issued_bytes(
        encode_json_bytes(data),
        snapshot=snapshot,
        as_of_text=as_of_text,
        issue_snapshot=lambda: issue_read_facts(query.scope(), chassis.content_fp, as_of=as_of_text),
        byte_limit=MAX_RESPONSE_BYTES,
        too_large_message=_TOO_LARGE,
    )


def _export():
    query, token, _ = _arguments(export=True, detail=False)
    format_name = request.args.get("format", "csv")
    if format_name not in ("csv", "xlsx"):
        raise WorkbenchCommandRejected("invalid_input", "只支持 CSV 或 XLSX 格式。", 400)
    binding = resolve_read_snapshot(token)
    as_of = binding.as_of_time
    chassis, snapshot = read_calibration_evaluated(
        query,
        as_of=as_of,
        token=token,
        binding=binding,
        scope_dict=query.scope(),
    )
    assert snapshot is not None
    rows = export_suggestions(chassis.evaluation, query)
    source_constraints = [item.to_dict() for item in chassis.evaluation.source_constraints]
    file = export_calibration(query.scope(), source_constraints, rows, snapshot, format_name)
    response = send_file(
        file.data,
        mimetype=file.content_type,
        as_attachment=True,
        download_name=file.filename,
        max_age=0,
    )
    response.headers["X-Workbench-Snapshot-Ref"] = snapshot["snapshot_ref"]
    response.headers["X-Workbench-As-Of"] = snapshot["as_of"]
    response.headers["X-Workbench-Row-Count"] = str(file.estimated_rows)
    return response


def _detail(suggestion_ref):
    query, token, _ = _arguments(export=False, detail=True, sample_paging=True)
    paging = _sample_page_request()
    public_ref(suggestion_ref)
    binding = resolve_read_snapshot(token)
    as_of = binding.as_of_time
    service = WorkbenchCalibrationService(g.db)
    with PLAN_READ_SLOTS.slot():
        with service.read_snapshot() as ledger_scope:
            detail = service.read_detail(
                ledger_scope,
                query,
                suggestion_ref,
                bind_snapshot=lambda content: rebind_read_snapshot(query.scope(), content, token, binding=binding),
                sample_paging=paging,
            )
        # 读事务已释放：只投影当页可见样本与入选修订，仍占着读额度。
        data = suggestion_detail(detail, query, as_of=as_of)
    return query_success(data, detail["snapshot"], byte_limit=MAX_RESPONSE_BYTES, too_large_message=_TOO_LARGE)


def _sample_reports(suggestion_ref, sample_ref):
    query, token, _ = _arguments(export=False, detail=True, sample_paging=False)
    public_ref(suggestion_ref)
    public_ref(sample_ref)
    binding = resolve_read_snapshot(token)
    service = WorkbenchCalibrationService(g.db)
    with PLAN_READ_SLOTS.slot():
        with service.read_snapshot() as ledger_scope:
            loaded = service.read_sample_reports(
                ledger_scope,
                query,
                suggestion_ref,
                sample_ref,
                bind_snapshot=lambda content: rebind_read_snapshot(query.scope(), content, token, binding=binding),
            )
        data = sample_reports_detail(loaded)
    return query_success(data, loaded["snapshot"], byte_limit=MAX_RESPONSE_BYTES, too_large_message=_TOO_LARGE)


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
