"""全局与个人工作日历的文件路由。

导出范围是日期区间，不是列表筛选：日历页没有列表也没有勾选，三档范围在这里没有意义。
"""

from flask import current_app, g

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_calendar_file import (
    INSTRUCTIONS,
    calendar_kind,
    public_columns,
)
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_resource_action import resource_refs
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.file_writer import check_capacity
from core.services.workbench.resource.calendar_files.file_writer import write_calendar_file
from core.services.workbench.resource.calendar_files.files import WorkbenchCalendarFileService, check_range
from core.services.workbench.resource.calendar_files.operator_files import (
    KIND as OPERATOR_KIND,
)
from core.services.workbench.resource.calendar_files.operator_files import (
    WorkbenchOperatorCalendarFileService,
)
from core.shared.key_sets import keys_conform
from web.api_responses import json_response, query_success

from .api_responses import api_endpoint
from .request_json import preview_confirm_body
from .request_params import current_snapshot_time
from .resource_action_context import (
    BODY,
    CONFIRM_MISMATCH_MESSAGE,
    EXPIRED_MESSAGE,
    IMPORT_MISMATCH_MESSAGE,
    PREVIEW_SCOPE,
    STALE_REF_MESSAGE,
    admit_action_preview_record,
    admit_export_format,
    download_args,
    file_response,
    import_issues_response,
    issue_file_preview,
    json_body,
    read_endpoint,
    retained_import_preview,
    upload_body,
)

BASE = "/api/workbench/v1/calendar-files"


def _service(kind):
    if kind == OPERATOR_KIND:
        return WorkbenchOperatorCalendarFileService(g.db, current_app.logger)
    return WorkbenchCalendarFileService(g.db, kind, current_app.logger)


def _operator_refs(kind, body):
    """个人日历可以只导某几个人；不给就是全部人员。全局日历没有这一维。"""
    scope = body.get("scope")
    if scope is None:
        return {}
    if kind != OPERATOR_KIND or not keys_conform(scope, ("operator_refs",)):
        raise WorkbenchCommandRejected(
            "invalid_input", "导出范围里有不支持的项，没有开始下载。请刷新页面后重新点「导出」。", 400
        )
    return {"selected_refs": resource_refs(scope["operator_refs"], allow_empty=True)}


def _range_input(body):
    value = body["range"]
    if not keys_conform(value, ("start_date", "end_date")) or any(type(value[key]) is not str for key in value):
        raise WorkbenchCommandRejected(
            "invalid_input", "请选好开始和结束日期，没有开始下载。选好后重新点「导出」。", 400
        )
    check_range(value["start_date"], value["end_date"])
    return value["start_date"], value["end_date"]


def _import_response(kind, preview, as_of):
    data = issue_file_preview(preview, columns=public_columns(kind), instructions=INSTRUCTIONS[kind])
    return query_success(data, as_of)


@read_endpoint
def calendar_import_preview(kind):
    calendar_kind(kind)
    content, fmt, mode = upload_body()
    as_of = current_snapshot_time()
    return _import_response(kind, _service(kind).preview_import(content, file_format=fmt, mode=mode), as_of)


@read_endpoint
def calendar_import_retained(kind):
    calendar_kind(kind)
    as_of = current_snapshot_time()
    return _import_response(
        kind, retained_import_preview(PREVIEW_SCOPE, kind + ".import", _service(kind).preview_source), as_of
    )


@read_endpoint
def calendar_import_issues(kind):
    return import_issues_response(PREVIEW_SCOPE, calendar_kind(kind) + ".import", kind)


@api_endpoint
def calendar_import_confirm(kind):
    calendar_kind(kind)
    body = preview_confirm_body(BODY, stale_ref=STALE_REF_MESSAGE, mismatch=CONFIRM_MISMATCH_MESSAGE)
    ref, operation = body["input"]["preview_ref"], kind + ".import"
    preview = admit_action_preview_record(
        PREVIEW_SCOPE,
        ref,
        operation,
        stale_message=EXPIRED_MESSAGE,
        mismatch_message=IMPORT_MISMATCH_MESSAGE,
    )
    service = _service(kind)
    outcome = WorkbenchCommandService(g.db, current_app.logger).execute_prefetched(
        action=operation,
        prefetch=lambda: service.prepare_confirm(preview),
        confirm_in_lock=lambda _prepared: None,
        mutate=service.apply_confirm,
    )
    return json_response(outcome)


@read_endpoint
def calendar_export(kind):
    calendar_kind(kind)
    body = json_body({"format", "range"}, {"scope"})
    fmt = admit_export_format(body)
    start_date, end_date = _range_input(body)
    operator_args = _operator_refs(kind, body)
    as_of = current_snapshot_time()
    service = _service(kind)
    with TransactionManager(g.db).transaction():
        if isinstance(service, WorkbenchOperatorCalendarFileService):
            codes = service.export_codes(operator_args.get("selected_refs"))
            count = service.preview_export(start_date=start_date, end_date=end_date, codes=codes)
            check_capacity(count, fmt)
            rows = service.export_rows(start_date, end_date, codes=codes)
        else:
            count = service.preview_export(start_date=start_date, end_date=end_date)
            check_capacity(count, fmt)
            rows = service.export_rows(start_date=start_date, end_date=end_date)
    download = write_calendar_file(kind, rows, fmt)
    response = file_response(download)
    response.headers["X-Workbench-As-Of"] = as_of.isoformat(timespec="seconds")
    return response


@read_endpoint
def calendar_template(kind):
    calendar_kind(kind)
    return file_response(write_calendar_file(kind, [], download_args({"format"}), template=True))


def register_calendar_file_routes(bp):
    bp.add_url_rule(BASE + "/<kind>/preview", view_func=calendar_import_preview, methods=["POST"])
    bp.add_url_rule(BASE + "/<kind>/preview-retained", view_func=calendar_import_retained, methods=["POST"])
    bp.add_url_rule(BASE + "/<kind>/import-errors", view_func=calendar_import_issues, methods=["GET"])
    bp.add_url_rule(BASE + "/<kind>/confirm", view_func=calendar_import_confirm, methods=["POST"])
    bp.add_url_rule(BASE + "/<kind>/export", view_func=calendar_export, methods=["POST"])
    bp.add_url_rule(BASE + "/<kind>/template", view_func=calendar_template, methods=["GET"])
