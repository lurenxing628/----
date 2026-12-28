"""Single-step scoped all/filtered/selected exports, independent from list pagination."""

from flask import current_app, g, request

from core.errors import ValidationError
from core.models.workbench_resource_action import action_kind
from core.services.workbench.facts.file_writer import check_capacity, write_resource_file
from core.services.workbench.resource.files import WorkbenchResourceFileService
from core.services.workbench.resource.queries import WorkbenchResourceQueryService

from .request_params import current_snapshot_time
from .resource_action_context import (
    admit_export_format,
    admit_export_selection,
    download_args,
    file_response,
    json_body,
    read_endpoint,
    scope_input,
)


@read_endpoint
def resource_export(kind):
    action_kind(kind)
    body = json_body({"format", "selection", "scope"}, {"refs"})
    fmt = admit_export_format(body)
    selection = admit_export_selection(
        body,
        message="请先选好导出全部、当前筛选还是选中的记录，没有开始下载。选好后重新点「导出」。",
    )
    page_request = scope_input(kind, body)
    as_of = current_snapshot_time()
    reader = WorkbenchResourceQueryService(g.db, kind, current_app.logger)
    service = WorkbenchResourceFileService(g.db, kind, current_app.logger, reader=reader)
    with reader.read_snapshot() as scope:
        arguments, count = service.preview_export(
            scope, selection, request=page_request, selected_refs=body.get("refs")
        )
        check_capacity(count, fmt)
        rows = service.export_rows(scope, **arguments)
    # 读事务已结束：生成 CSV/XLSX 只用已读出的行，不再挡别人提交写入。
    response = file_response(write_resource_file(kind, rows, fmt, category=arguments["request"].category))
    response.headers["X-Workbench-As-Of"] = as_of.isoformat(timespec="seconds")
    return response


@read_endpoint
def resource_template(kind):
    action_kind(kind)
    if kind != "op_type":
        return file_response(write_resource_file(kind, [], download_args({"format"}), template=True, category=None))
    fmt = download_args({"format", "category"})
    category = request.args["category"]
    if category not in ("internal", "external"):
        raise ValidationError("下载工种模板要先选自制还是外协，没有开始下载。请选好归属后重试。", field="category")
    return file_response(write_resource_file(kind, [], fmt, template=True, category=category))
