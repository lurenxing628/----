"""Material bulk/import HTTP entry points; register_material_action_routes(bp).

All paths start /api/workbench/v1. Previews are read-only QuerySuccess values:
  POST entities/material/bulk-preview:
    {action:'delete', refs:[EntityRef], scope:{query?,status?,sort?,direction?}}
  POST imports/material/preview: multipart file, format=csv|xlsx, mode=upsert.
  POST imports/material/preview-retained {preview_ref, action}: refresh or prune the retained source.
  GET imports/material/import-errors?preview_ref=: the preview's problem list as CSV.
  POST entities/material/bulk-confirm or imports/material/confirm:
    {request_key, input:{preview_ref}}

Confirmation accepts no client facts. It resolves the retained server preview
from PreviewRegistry and revalidates every original fact inside the command
transaction.
"""

from __future__ import annotations

from flask import current_app, g

from core.models.workbench_action_values import UPSERT_IMPORT_MODES
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_table_descriptor import FILE_FORMATS
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.material.bulk import WorkbenchMaterialBulkService
from core.services.workbench.material.files import WorkbenchMaterialFileService
from core.services.workbench.material.queries import WorkbenchMaterialQueryService
from web.api_responses import json_response, query_success

from .api_responses import api_endpoint
from .material_actions_context import (
    BODY,
    CONFIRM_MISMATCH_MESSAGE,
    PREVIEW_SCOPE,
    STALE_REF_MESSAGE,
    admit_material_preview,
    issue_preview,
    json_body,
    read_endpoint,
    scope_input,
)
from .material_actions_export import material_export, material_template
from .request_json import preview_confirm_body, read_upload_file, read_upload_form
from .request_params import current_snapshot_time
from .resource_action_context import import_issues_response, retained_import_preview


@read_endpoint
def material_bulk_preview():
    body = json_body({"action", "refs", "scope"})
    if body["action"] != "delete":
        raise WorkbenchCommandRejected(
            "invalid_input", "批量操作只支持删除选中的物料，这次没有改动任何物料。请先勾选要删除的物料。", 400
        )
    page_request = scope_input(body)
    as_of = current_snapshot_time()
    reader = WorkbenchMaterialQueryService(g.db, current_app.logger)
    with reader.read_snapshot():
        preview = WorkbenchMaterialBulkService(g.db, current_app.logger).preview_delete(
            body["refs"], scope=page_request
        )
        data = issue_preview(preview)
    return query_success(data, as_of)


def _upload():
    form = read_upload_form(
        {"format", "mode"},
        transport="没有收到上传的文件，物料没有改动。请重新选择文件后点「开始预检」。",
        shape="一次只能上传一个文件，并且要选好格式和导入方式；物料没有改动。请重新选择后点「开始预检」。",
    )
    file_format, mode = form["format"], form["mode"]
    if file_format not in FILE_FORMATS or mode not in UPSERT_IMPORT_MODES:
        raise WorkbenchCommandRejected(
            "invalid_input",
            "物料导入只支持 CSV 或 XLSX，并且按物料编号增量更新；物料没有改动。请换用正确的文件后点「开始预检」。",
            400,
        )
    content = read_upload_file("文件超过允许的大小，请缩小文件后重新点「开始预检」。")
    return content, file_format, mode


def _import_response(preview, as_of):
    return query_success(issue_preview(preview), as_of)


@read_endpoint
def material_import_preview():
    content, file_format, mode = _upload()
    as_of = current_snapshot_time()
    service = WorkbenchMaterialFileService(g.db, current_app.logger)
    return _import_response(service.preview_import(content, file_format=file_format, mode=mode), as_of)


@read_endpoint
def material_import_retained():
    as_of = current_snapshot_time()
    service = WorkbenchMaterialFileService(g.db, current_app.logger)
    return _import_response(retained_import_preview(PREVIEW_SCOPE, "material.import", service.preview_source), as_of)


@read_endpoint
def material_import_issues():
    return import_issues_response(PREVIEW_SCOPE, "material.import", "material")


def _apply_preview(action, preview):
    if action == "material.bulk_delete":
        return WorkbenchMaterialBulkService(g.db, current_app.logger).confirm_delete(preview)
    return WorkbenchMaterialFileService(g.db, current_app.logger).confirm_import(preview)


@api_endpoint
def material_action_confirm(action):
    body = preview_confirm_body(BODY, stale_ref=STALE_REF_MESSAGE, mismatch=CONFIRM_MISMATCH_MESSAGE)
    preview = admit_material_preview(body["input"]["preview_ref"], action)
    outcome = WorkbenchCommandService(g.db, current_app.logger).execute(
        action=action,
        guard=lambda: preview,
        mutate=lambda current_preview: _apply_preview(action, current_preview),
    )
    return json_response(outcome)


def register_material_action_routes(bp):
    base = "/api/workbench/v1"
    bp.add_url_rule(base + "/entities/material/bulk-preview", view_func=material_bulk_preview, methods=["POST"])
    bp.add_url_rule(base + "/imports/material/preview", view_func=material_import_preview, methods=["POST"])
    bp.add_url_rule(base + "/imports/material/preview-retained", view_func=material_import_retained, methods=["POST"])
    bp.add_url_rule(base + "/imports/material/import-errors", view_func=material_import_issues, methods=["GET"])
    for path, action in (
        ("/entities/material/bulk-confirm", "material.bulk_delete"),
        ("/imports/material/confirm", "material.import"),
    ):
        bp.add_url_rule(
            base + path,
            endpoint=action.replace(".", "_") + "_confirm",
            view_func=material_action_confirm,
            defaults={"action": action},
            methods=["POST"],
        )
    bp.add_url_rule(base + "/exports/material", view_func=material_export, methods=["POST"])
    bp.add_url_rule(base + "/templates/material", view_func=material_template, methods=["GET"])
