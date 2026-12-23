"""全局工作日历的文件路由。

导出范围是日期区间，不是列表筛选：日历页没有列表也没有勾选，三档范围在这里没有意义。
区间的读快照要现算（`range_snapshot`），月视图的快照绑的是一个月，覆盖不了任意区间。
"""

from flask import current_app, g, request

from core.infrastructure.transaction import TransactionManager
from core.models.content import content_text
from core.models.workbench_calendar_file import (
    INSTRUCTIONS,
    calendar_kind,
    public_columns,
)
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_resource_action import resource_refs
from core.models.workbench_table_descriptor import FILE_FORMATS
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.file_writer import check_capacity
from core.services.workbench.facts.source_revisions import (
    CALENDAR_EXPORT_SOURCE_KEYS,
    OPERATOR_CALENDAR_EXPORT_SOURCE_KEYS,
    read_source_revisions,
)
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
from .read_context import (
    bind_read_snapshot,
    current_snapshot_time,
    fact_value,
    read_snapshot_time,
    rebind_bound_facts,
    rebind_read_snapshot,
    resolve_read_snapshot,
    unbound_snapshot,
)
from .request_json import opaque_ref, preview_confirm_body
from .resource_action_context import (
    BODY,
    CONFIRM_MISMATCH_MESSAGE,
    EXPIRED_MESSAGE,
    IMPORT_MISMATCH_MESSAGE,
    PREVIEW_SCOPE,
    STALE_REF_MESSAGE,
    download_args,
    file_response,
    import_issues_response,
    issue_file_preview,
    json_body,
    prune_import_preview,
    read_endpoint,
    resolve_export,
    retain_export,
    upload_body,
)
from .write_context import admit_action_preview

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
    return query_success(data, unbound_snapshot(as_of), preview.as_dict()["notices"])


@read_endpoint
def calendar_import_preview(kind):
    calendar_kind(kind)
    content, fmt, mode = upload_body()
    as_of = current_snapshot_time()
    return _import_response(kind, _service(kind).preview_import(content, file_format=fmt, mode=mode), as_of)


@read_endpoint
def calendar_import_prune(kind):
    calendar_kind(kind)
    as_of = current_snapshot_time()
    return _import_response(
        kind, prune_import_preview(PREVIEW_SCOPE, kind + ".import", _service(kind).preview_source), as_of
    )


@read_endpoint
def calendar_import_issues(kind):
    return import_issues_response(PREVIEW_SCOPE, calendar_kind(kind) + ".import", kind)


@api_endpoint
def calendar_import_confirm(kind):
    calendar_kind(kind)
    body = preview_confirm_body(BODY, stale_ref=STALE_REF_MESSAGE, mismatch=CONFIRM_MISMATCH_MESSAGE)
    ref, operation = body["input"]["preview_ref"], kind + ".import"
    service = _service(kind)
    outcome = WorkbenchCommandService(g.db, current_app.logger).execute_prefetched(
        request_key=body["request_key"],
        action=operation,
        context_ref=ref,
        normalized_input={"preview_ref": ref},
        admit_ticket=lambda: admit_action_preview(
            PREVIEW_SCOPE,
            ref,
            operation,
            body["write_token"],
            expired_message=EXPIRED_MESSAGE,
            mismatch_message=IMPORT_MISMATCH_MESSAGE,
        ),
        prefetch=lambda ticket: service.prepare_confirm(ticket.value),
        confirm_in_lock=lambda ticket, _facts_changed: ticket.confirm_live(),
        mutate=service.apply_confirm,
    )
    return json_response(outcome)


def _source_revisions(kind):
    return read_source_revisions(
        g.db, OPERATOR_CALENDAR_EXPORT_SOURCE_KEYS if kind == OPERATOR_KIND else CALENDAR_EXPORT_SOURCE_KEYS
    )


@read_endpoint
def calendar_export_preview(kind):
    calendar_kind(kind)
    body = json_body({"range"}, {"snapshot_ref", "scope"})
    start_date, end_date = _range_input(body)
    arguments = {"start_date": start_date, "end_date": end_date, **_operator_refs(kind, body)}
    provided = opaque_ref(body["snapshot_ref"], STALE_REF_MESSAGE) if "snapshot_ref" in body else None
    service = _service(kind)
    query_scope = {"kind": kind, **arguments}
    as_of, read_binding = read_snapshot_time(provided)
    with TransactionManager(g.db).transaction():
        revisions = _source_revisions(kind)
        if provided is not None:
            snapshot = rebind_read_snapshot(query_scope, revisions, provided, binding=read_binding)
        if isinstance(service, WorkbenchOperatorCalendarFileService):
            codes = service.export_codes(arguments.get("selected_refs"))
            count = service.preview_export(start_date=start_date, end_date=end_date, codes=codes)
        else:
            count = service.preview_export(start_date=start_date, end_date=end_date)
        if provided is None:
            snapshot = bind_read_snapshot(query_scope, revisions, as_of=as_of)
        # 凭据只记读票编号：读票由这次预检签发，或已核过它的范围；下载凭原读票解析到期并核事实。
        document = {"arguments": arguments, "snapshot_ref": snapshot["snapshot_ref"], "row_count": count}
        ref, expires_at = retain_export(kind, document, None, key=(document["snapshot_ref"], content_text(arguments)))
    return query_success(
        {"export_ref": ref, "expires_at": expires_at, "range": arguments, "row_count": count, "formats": FILE_FORMATS},
        snapshot,
    )


@read_endpoint
def calendar_export(kind):
    calendar_kind(kind)
    fmt = download_args({"export_ref", "format"})
    document, _ = resolve_export(opaque_ref(request.args["export_ref"], STALE_REF_MESSAGE), kind)
    # 读票的范围在预检时已核对：凭原读票解析到期，读事务里只核事实。
    read_binding = resolve_read_snapshot(document["snapshot_ref"])
    arguments = document["arguments"]
    service = _service(kind)
    with TransactionManager(g.db).transaction():
        snapshot = rebind_bound_facts(fact_value(_source_revisions(kind)), document["snapshot_ref"], read_binding)
        check_capacity(document["row_count"], fmt)
        if isinstance(service, WorkbenchOperatorCalendarFileService):
            codes = service.export_codes(arguments.get("selected_refs"))
            rows = service.export_rows(arguments["start_date"], arguments["end_date"], codes=codes)
        else:
            rows = service.export_rows(start_date=arguments["start_date"], end_date=arguments["end_date"])
    download = write_calendar_file(kind, rows, fmt)
    response = file_response(download)
    response.headers["X-Workbench-Snapshot-Ref"] = snapshot["snapshot_ref"]
    response.headers["X-Workbench-As-Of"] = snapshot["as_of"]
    return response


@read_endpoint
def calendar_template(kind):
    calendar_kind(kind)
    return file_response(write_calendar_file(kind, [], download_args({"format"}), template=True))


def register_calendar_file_routes(bp):
    bp.add_url_rule(BASE + "/<kind>/preview", view_func=calendar_import_preview, methods=["POST"])
    bp.add_url_rule(BASE + "/<kind>/preview-prune", view_func=calendar_import_prune, methods=["POST"])
    bp.add_url_rule(BASE + "/<kind>/import-errors", view_func=calendar_import_issues, methods=["GET"])
    bp.add_url_rule(BASE + "/<kind>/confirm", view_func=calendar_import_confirm, methods=["POST"])
    bp.add_url_rule(BASE + "/<kind>/export-preview", view_func=calendar_export_preview, methods=["POST"])
    bp.add_url_rule(BASE + "/<kind>/export", view_func=calendar_export, methods=["GET"])
    bp.add_url_rule(BASE + "/<kind>/template", view_func=calendar_template, methods=["GET"])
