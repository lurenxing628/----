"""可操作设备关系的文件路由。形状与资源文件家族一致，只是列目录和服务不同。"""

from __future__ import annotations

from flask import current_app, g

from core.models.workbench_relation_file import INSTRUCTIONS, public_columns, relation_kind
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.file_writer import check_capacity
from core.services.workbench.resource.queries import WorkbenchResourceQueryService
from core.services.workbench.resource.relation_files.file_writer import write_relation_file
from core.services.workbench.resource.relation_files.files import WorkbenchRelationFileService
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
    admit_export_selection,
    download_args,
    file_response,
    import_issues_response,
    issue_file_preview,
    json_body,
    read_endpoint,
    retained_import_preview,
    scope_input,
    upload_body,
)

BASE = "/api/workbench/v1/relation-files"


def _reader():
    return WorkbenchResourceQueryService(g.db, "operator", current_app.logger)


def _service(kind):
    return WorkbenchRelationFileService(g.db, kind, current_app.logger)


def _import_response(kind, preview, as_of):
    data = issue_file_preview(preview, columns=public_columns(kind), instructions=INSTRUCTIONS)
    return query_success(data, as_of)


@read_endpoint
def relation_import_preview(kind):
    relation_kind(kind)
    content, fmt, mode = upload_body()
    as_of = current_snapshot_time()
    return _import_response(kind, _service(kind).preview_import(content, file_format=fmt, mode=mode), as_of)


@read_endpoint
def relation_import_retained(kind):
    relation_kind(kind)
    as_of = current_snapshot_time()
    return _import_response(
        kind, retained_import_preview(PREVIEW_SCOPE, kind + ".import", _service(kind).preview_source), as_of
    )


@read_endpoint
def relation_import_issues(kind):
    return import_issues_response(PREVIEW_SCOPE, relation_kind(kind) + ".import", kind)


@api_endpoint
def relation_import_confirm(kind):
    relation_kind(kind)
    body = preview_confirm_body(BODY, stale_ref=STALE_REF_MESSAGE, mismatch=CONFIRM_MISMATCH_MESSAGE)
    ref, operation = body["input"]["preview_ref"], kind + ".import"
    preview = admit_action_preview_record(
        PREVIEW_SCOPE,
        ref,
        operation,
        stale_message=EXPIRED_MESSAGE,
        mismatch_message=IMPORT_MISMATCH_MESSAGE,
    )
    outcome = WorkbenchCommandService(g.db, current_app.logger).execute(
        action=operation,
        guard=lambda: preview,
        mutate=lambda current_preview: _service(kind).confirm_import(current_preview),
    )
    return json_response(outcome)


@read_endpoint
def relation_export(kind):
    relation_kind(kind)
    body = json_body({"format", "selection", "scope"}, {"refs"})
    fmt = admit_export_format(body)
    selection = admit_export_selection(
        body,
        message="请先选好导出全部、当前筛选还是选中的人员，没有开始下载。选好后重新点「导出」。",
    )
    page_request = scope_input("operator", body)
    as_of = current_snapshot_time()
    reader = _reader()
    service = WorkbenchRelationFileService(g.db, kind, current_app.logger, reader=reader)
    with reader.read_snapshot() as scope:
        arguments, count = service.preview_export(
            scope, selection, request=page_request, selected_refs=body.get("refs")
        )
        check_capacity(count, fmt)
        rows = service.export_rows(scope, **arguments)
    # 读事务已结束：生成 CSV/XLSX 只用已读出的行，不再挡别人提交写入。
    response = file_response(write_relation_file(kind, rows, fmt))
    response.headers["X-Workbench-As-Of"] = as_of.isoformat(timespec="seconds")
    return response


@read_endpoint
def relation_template(kind):
    relation_kind(kind)
    return file_response(write_relation_file(kind, [], download_args({"format"}), template=True))


def register_relation_file_routes(bp):
    bp.add_url_rule(BASE + "/<kind>/preview", view_func=relation_import_preview, methods=["POST"])
    bp.add_url_rule(BASE + "/<kind>/preview-retained", view_func=relation_import_retained, methods=["POST"])
    bp.add_url_rule(BASE + "/<kind>/import-errors", view_func=relation_import_issues, methods=["GET"])
    bp.add_url_rule(BASE + "/<kind>/confirm", view_func=relation_import_confirm, methods=["POST"])
    bp.add_url_rule(BASE + "/<kind>/export", view_func=relation_export, methods=["POST"])
    bp.add_url_rule(BASE + "/<kind>/template", view_func=relation_template, methods=["GET"])
