"""Register resource batch routes only; global blueprint mounting belongs to the host."""

from flask import current_app, g

from core.models.workbench_action_values import UPSERT_IMPORT_MODES
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_resource_action import action_kind
from core.models.workbench_table_descriptor import FILE_FORMATS
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.resource.bulk import WorkbenchResourceBulkService
from core.services.workbench.resource.files import WorkbenchResourceFileService
from core.services.workbench.resource.queries import WorkbenchResourceQueryService
from web.api_responses import json_response, query_success
from web.runtime_host import wall_clock

from .api_responses import api_endpoint
from .operator_machine_permissions import register_operator_machine_routes
from .read_context import current_snapshot_time, rebind_read_snapshot, unbound_snapshot
from .request_json import preview_confirm_body, read_upload_file, read_upload_form
from .resource_action_context import (
    BODY,
    CONFIRM_MISMATCH_MESSAGE,
    EXPIRED_MESSAGE,
    PREVIEW_SCOPE,
    STALE_REF_MESSAGE,
    import_issues_response,
    issue_preview,
    json_body,
    read_endpoint,
    retained_import_preview,
    scope_input,
)
from .resource_file_exports import resource_export, resource_export_preview, resource_template
from .write_context import admit_action_preview

_MISMATCH_MESSAGE = "预检结果和这次操作或这条记录对不上，数据没有改动。请点「重新预检」。"


@read_endpoint
def resource_bulk_preview(kind):
    action_kind(kind)
    body = json_body({"action", "refs", "scope", "snapshot_ref"}, {"page_size"})
    if body["action"] != "delete":
        raise WorkbenchCommandRejected(
            "invalid_input", "批量操作只支持删除选中的记录，这次没有改动任何记录。请先勾选要删除的记录。", 400
        )
    page_request, query_scope, token = scope_input(kind, body)
    reader = WorkbenchResourceQueryService(g.db, kind, current_app.logger)
    with reader.read_snapshot() as scope:
        snapshot = rebind_read_snapshot(query_scope, scope.state_fingerprint(), token)
        preview = WorkbenchResourceBulkService(g.db, kind, current_app.logger, reader=reader).preview_delete(
            body["refs"], scope=page_request
        )
        data = issue_preview(kind, preview)
    return query_success(data, snapshot)


def _upload(kind):
    shape = "请上传一个文件并选好格式和导入方式，工种还要选自制或外协；数据没有改动。选好后点「开始预检」。"
    form = read_upload_form(
        {"format", "mode"} | ({"category"} if kind == "op_type" else set()), transport=shape, shape=shape
    )
    fmt, mode = form["format"], form["mode"]
    category = form.get("category")
    if (
        fmt not in FILE_FORMATS
        or mode not in UPSERT_IMPORT_MODES
        or (kind == "op_type" and category not in ("internal", "external"))
    ):
        raise WorkbenchCommandRejected(
            "invalid_input",
            "只支持 CSV 或 XLSX 按编号增量导入，工种还要选自制或外协；数据没有改动。请换用正确的文件后点「开始预检」。",
            400,
        )
    content = read_upload_file("文件超过允许的大小，请缩小文件后重新点「开始预检」。")
    return content, fmt, mode, category


def _import_response(kind, preview, as_of):
    return query_success(issue_preview(kind, preview), unbound_snapshot(as_of), preview.as_dict()["notices"])


@read_endpoint
def resource_import_preview(kind):
    action_kind(kind)
    content, fmt, mode, category = _upload(kind)
    as_of = current_snapshot_time()
    service = WorkbenchResourceFileService(g.db, kind, current_app.logger)
    return _import_response(kind, service.preview_import(content, file_format=fmt, mode=mode, category=category), as_of)


@read_endpoint
def resource_import_retained(kind):
    action_kind(kind)
    as_of = current_snapshot_time()
    service = WorkbenchResourceFileService(g.db, kind, current_app.logger)
    return _import_response(
        kind, retained_import_preview(PREVIEW_SCOPE, kind + ".import", service.preview_source), as_of
    )


@read_endpoint
def resource_import_issues(kind):
    return import_issues_response(PREVIEW_SCOPE, action_kind(kind) + ".import", kind)


def _apply(kind, action, preview):
    now = wall_clock(current_app)()
    if action == "bulk_delete":
        return WorkbenchResourceBulkService(g.db, kind, current_app.logger).confirm_delete(preview, now=now)
    return WorkbenchResourceFileService(g.db, kind, current_app.logger).confirm_import(preview, now=now)


@api_endpoint
def resource_action_confirm(kind, action):
    action_kind(kind)
    body = preview_confirm_body(BODY, stale_ref=STALE_REF_MESSAGE, mismatch=CONFIRM_MISMATCH_MESSAGE)
    ref, operation = body["input"]["preview_ref"], kind + "." + action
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
            mismatch_message=_MISMATCH_MESSAGE,
        ),
        guard=lambda ticket: ticket.confirm_live(),
        mutate=lambda preview: _apply(kind, action, preview),
    )
    return json_response(outcome)


def register_resource_action_routes(bp):
    register_operator_machine_routes(bp)

    base = "/api/workbench/v1"
    bp.add_url_rule(base + "/entities/<kind>/bulk-preview", view_func=resource_bulk_preview, methods=["POST"])
    bp.add_url_rule(base + "/imports/<kind>/preview", view_func=resource_import_preview, methods=["POST"])
    bp.add_url_rule(base + "/imports/<kind>/preview-retained", view_func=resource_import_retained, methods=["POST"])
    bp.add_url_rule(base + "/imports/<kind>/import-errors", view_func=resource_import_issues, methods=["GET"])
    for path, action in (("/entities/<kind>/bulk-confirm", "bulk_delete"), ("/imports/<kind>/confirm", "import")):
        bp.add_url_rule(
            base + path,
            endpoint="resource_" + action + "_confirm",
            view_func=resource_action_confirm,
            defaults={"action": action},
            methods=["POST"],
        )
    bp.add_url_rule(base + "/exports/<kind>/preview", view_func=resource_export_preview, methods=["POST"])
    bp.add_url_rule(base + "/exports/<kind>", view_func=resource_export, methods=["GET"])
    bp.add_url_rule(base + "/templates/<kind>", view_func=resource_template, methods=["GET"])
