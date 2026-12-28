"""Single-step process file exports and templates."""

from flask import current_app, g, request

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_process_actions import process_part_refs
from core.models.workbench_process_file import check_format, file_columns
from core.models.workbench_process_table_query import ProcessTablePageRequest, process_scope_request
from core.services.workbench.process import scope as process_scope
from core.services.workbench.process.file_codec import encode_process_file
from core.services.workbench.process.file_export import process_export_rows, select_export_parts
from core.services.workbench.process.queries import WorkbenchProcessQueryService
from core.shared.key_sets import keys_conform

from .process_json import read_process_json
from .request_params import current_snapshot_time
from .resource_action_context import admit_export_selection, download_query, file_response, read_endpoint


def _query_scope(body):
    page_request = process_scope_request(body["scope"])
    if "target_ref" in body:
        if type(body["target_ref"]) is not str:
            raise WorkbenchCommandRejected(
                "invalid_input", "当前零件编号不对，没有开始下载。请刷新详情后重新点「导出」。", 400
            )
        if body["scope"]:
            raise WorkbenchCommandRejected(
                "invalid_input", "当前详情导出不需要其他筛选条件，没有开始下载。请直接点「导出」。", 400
            )
        process_scope.check_part_ref(body["target_ref"])
    return page_request


def _export_selection(body, page_request):
    """The export's admitted refs (None unless explicit) and its effective list request."""
    selection = admit_export_selection(
        body,
        explicit_value="explicit",
        message="请选择全部、全部筛选结果，或者勾选具体记录；只有勾选方式才认记录编号。",
    )
    refs, target_ref = body.get("refs"), body.get("target_ref")
    if target_ref is not None and (selection != "explicit" or refs != [target_ref]):
        raise WorkbenchCommandRejected("invalid_input", "详情只能导出当前零件，不能切换为其他范围。", 400)
    if selection == "explicit":
        return [target_ref] if target_ref is not None else process_part_refs(refs, allow_empty=True), page_request
    return None, ProcessTablePageRequest() if selection == "all" else page_request


@read_endpoint
def process_file_export(kind):
    file_columns(kind)
    body = read_process_json("工艺文件导出", 16 * 1024 * 1024)
    if not keys_conform(body, ("format", "selection", "scope"), ("refs", "target_ref")):
        raise WorkbenchCommandRejected(
            "invalid_input", "导出范围不完整或有多余项，没有开始下载。请刷新页面后重新点「导出」。", 400
        )
    check_format(body["format"])
    page_request = _query_scope(body)
    target_ref = body.get("target_ref")
    refs, effective = _export_selection(body, page_request)
    as_of = current_snapshot_time()
    reader = WorkbenchProcessQueryService(g.db, current_app.logger, part_ref=target_ref)
    with reader.read_snapshot() as fact_scope:
        parts, facts = select_export_parts(fact_scope, body["selection"], refs, effective)
        op_type_names = fact_scope.hours_op_type_names(facts) if kind == "hours" else None
    # 读事务已结束：文件只用读快照里的工艺资料生成，编码再久也不挡别人提交写入。
    download = encode_process_file(
        kind, process_export_rows(kind, parts, facts, op_type_names=op_type_names), body["format"]
    )
    response = file_response(download)
    response.headers["X-Workbench-As-Of"] = as_of.isoformat(timespec="seconds")
    return response


@read_endpoint
def process_file_template(kind):
    file_columns(kind)
    download_query({"format"})
    check_format(request.args["format"])
    return file_response(encode_process_file(kind, [], request.args["format"], template=True))
