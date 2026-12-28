"""Single-step scoped all/filtered/selected CSV/XLSX downloads, independent from list pagination.

POST /api/workbench/v1/exports/material accepts
{format:'csv'|'xlsx', selection:'all'|'filtered'|'selected', scope, refs?}.
refs is required only for selected; [] explicitly means an empty export.
"""

from __future__ import annotations

from flask import current_app, g

from core.models.workbench_material_file import normalize_refs
from core.models.workbench_material_query import MaterialPageRequest
from core.services.workbench.material.file_codec import check_export_capacity, write_material_file
from core.services.workbench.material.files import WorkbenchMaterialFileService
from core.services.workbench.material.queries import WorkbenchMaterialQueryService

from .material_actions_context import json_body, read_endpoint, scope_input
from .request_params import current_snapshot_time
from .resource_action_context import admit_export_format, admit_export_selection, download_args, file_response


def _selection(body, scope, request):
    """The export's arguments (a validated request or explicit refs) and row count."""
    selected = admit_export_selection(
        body,
        message="请先选好导出全部、当前筛选还是选中的物料，没有开始下载。选好后重新点「导出」。",
    )
    if selected == "selected":
        refs = normalize_refs(body["refs"], allow_empty=True)
        return {"selected_refs": refs}, len(refs)
    effective = MaterialPageRequest() if selected == "all" else request
    return {"request": effective}, scope.count(effective)


@read_endpoint
def material_export():
    body = json_body({"format", "selection", "scope"}, {"refs"})
    file_format = admit_export_format(body)
    page_request = scope_input(body)
    as_of = current_snapshot_time()
    reader = WorkbenchMaterialQueryService(g.db, current_app.logger)
    with reader.read_snapshot() as scope:
        arguments, count = _selection(body, scope, page_request)
        check_export_capacity(count, file_format)
        rows = WorkbenchMaterialFileService(g.db, current_app.logger).export_rows(scope, **arguments)
    # 读事务已结束：生成 CSV/XLSX 只用已读出的行，不再挡别人提交写入。
    response = file_response(write_material_file(rows, file_format))
    response.headers["X-Workbench-As-Of"] = as_of.isoformat(timespec="seconds")
    return response


@read_endpoint
def material_template():
    file_format = download_args({"format"})
    return file_response(write_material_file([], file_format, template=True))
