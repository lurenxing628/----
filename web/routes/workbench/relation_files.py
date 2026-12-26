"""可操作设备关系的文件路由。形状与资源文件家族一致，只是列目录和服务不同。"""

from __future__ import annotations

from flask import current_app, g, request

from core.models.content import content_text
from core.models.workbench_relation_file import INSTRUCTIONS, public_columns, relation_kind
from core.models.workbench_table_descriptor import FILE_FORMATS
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.file_writer import check_capacity
from core.services.workbench.resource.queries import WorkbenchResourceQueryService
from core.services.workbench.resource.relation_files.file_writer import write_relation_file
from core.services.workbench.resource.relation_files.files import WorkbenchRelationFileService
from web.api_responses import json_response, query_success

from .api_responses import api_endpoint
from .read_context import (
    current_snapshot_time,
    fact_value,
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
    admit_export_selection,
    download_args,
    export_identity,
    file_response,
    import_issues_response,
    issue_file_preview,
    json_body,
    read_endpoint,
    resolve_export,
    retain_export,
    retained_import_preview,
    scope_input,
    upload_body,
)
from .write_context import admit_action_preview

BASE = "/api/workbench/v1/relation-files"


def _reader():
    return WorkbenchResourceQueryService(g.db, "operator", current_app.logger)


def _service(kind):
    return WorkbenchRelationFileService(g.db, kind, current_app.logger)


def _import_response(kind, preview, as_of):
    data = issue_file_preview(preview, columns=public_columns(kind), instructions=INSTRUCTIONS)
    return query_success(data, unbound_snapshot(as_of), preview.as_dict()["notices"])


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
    outcome = WorkbenchCommandService(g.db, current_app.logger).execute(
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
        guard=lambda ticket: ticket.confirm_live(),
        mutate=lambda preview: _service(kind).confirm_import(preview),
    )
    return json_response(outcome)


@read_endpoint
def relation_export_preview(kind):
    relation_kind(kind)
    body = json_body({"selection", "scope", "snapshot_ref"}, {"refs", "page_size"})
    selection = admit_export_selection(
        body,
        message="请先选好导出全部、当前筛选还是选中的人员，没有开始下载。选好后重新点「导出」。",
    )
    page_request, query_scope, snapshot_ref = scope_input("operator", body)
    reader = _reader()
    with reader.read_snapshot() as scope:
        read_binding = resolve_read_snapshot(snapshot_ref)
        snapshot = rebind_read_snapshot(query_scope, scope.state_fingerprint(), snapshot_ref, binding=read_binding)
        service = WorkbenchRelationFileService(g.db, kind, current_app.logger, reader=reader)
        arguments, count = service.preview_export(
            scope, selection, request=page_request, selected_refs=body.get("refs")
        )
        identity = export_identity(arguments)
        document = {"snapshot_ref": snapshot_ref, "arguments": arguments, "row_count": count}
        ref, expires_at = retain_export(
            kind, document, read_binding, key=(read_binding.scope, snapshot_ref, content_text(identity))
        )
    return query_success(
        {
            "export_ref": ref,
            "expires_at": expires_at,
            "selection": selection,
            "row_count": count,
            "scope": identity["scope"],
            "formats": FILE_FORMATS,
        },
        snapshot,
    )


@read_endpoint
def relation_export(kind):
    relation_kind(kind)
    fmt = download_args({"export_ref", "format"})
    document, read_binding = resolve_export(opaque_ref(request.args["export_ref"], STALE_REF_MESSAGE), kind)
    reader = _reader()
    service = WorkbenchRelationFileService(g.db, kind, current_app.logger, reader=reader)
    with reader.read_snapshot() as scope:
        # 读票的范围在预检时已核对并随凭据冻结，这里只核事实。
        snapshot = rebind_bound_facts(fact_value(scope.state_fingerprint()), document["snapshot_ref"], read_binding)
        check_capacity(document["row_count"], fmt)
        rows = service.export_rows(scope, **document["arguments"])
    # 读事务已结束：生成 CSV/XLSX 只用已读出的行，不再挡别人提交写入。
    response = file_response(write_relation_file(kind, rows, fmt))
    response.headers["X-Workbench-Snapshot-Ref"] = snapshot["snapshot_ref"]
    response.headers["X-Workbench-As-Of"] = snapshot["as_of"]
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
    bp.add_url_rule(BASE + "/<kind>/export-preview", view_func=relation_export_preview, methods=["POST"])
    bp.add_url_rule(BASE + "/<kind>/export", view_func=relation_export, methods=["GET"])
    bp.add_url_rule(BASE + "/<kind>/template", view_func=relation_template, methods=["GET"])
