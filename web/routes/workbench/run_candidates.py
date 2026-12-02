"""Register permanent candidate GETs explicitly; no global initialization here."""

import re
from io import BytesIO

from flask import g, request, send_file

from core.models.workbench_run_candidate import (
    MAX_RESPONSE_BYTES,
    RunCandidateCatalogScope,
    RunCandidateReadScope,
    reject,
)
from core.services.workbench.run.candidate_analysis import read_candidate_analysis
from core.services.workbench.run.candidate_export import write_run_candidate_export
from core.services.workbench.run.candidate_history import read_candidate_history
from core.services.workbench.run.candidates import WorkbenchRunCandidateQueryService
from web.api_responses import encode_json_bytes, query_success_issued_bytes

from .api_responses import api_endpoint
from .read_context import (
    fact_value,
    issue_read_facts,
    read_snapshot_time,
    rebind_read_snapshot,
    snapshot_binder,
)
from .request_json import single_value_arguments
from .run_decision import register_run_decision_routes

WORKSPACE_ARGS = ("range_start", "range_end", "batch_ref", "sort", "order", "snapshot_ref")
ARGUMENTS_REJECTED = "候选方案的筛选条件有重复或不支持的项，当前筛选没有变化。请刷新页面后重新选择。"


def _integer(name, default: str):
    value = request.args.get(name, default)
    if re.fullmatch(r"[1-9][0-9]{0,5}", value) is None:
        reject("invalid_input", "页码或每页数量填写不对，列表没有变化。请回到第 1 页重新查询。", 400)
    return int(value)


def _scope(candidate_ref):
    return RunCandidateReadScope(candidate_ref, request.args.get("range_start"), request.args.get("range_end"),
                                 request.args.get("batch_ref"), request.args.get("sort", "sequence"), request.args.get("order", "asc"))


def candidate_response(token, run_read):
    """候选读取一族（列表、工作区、身份、分析、采用历史、基准对照）共用的延迟签票与 413 上限。"""
    as_of, binding = read_snapshot_time(token)
    bound = []

    def bind(scope, state):
        if token is not None:
            return rebind_read_snapshot(scope, state, token, binding=binding)
        bound.append((scope, state))
        return None

    data, snapshot = run_read(bind)
    as_of_text = as_of.isoformat(timespec="seconds")
    return query_success_issued_bytes(
        encode_json_bytes(data),
        snapshot=snapshot,
        as_of_text=as_of_text,
        issue_snapshot=lambda: issue_read_facts(bound[0][0], fact_value(bound[0][1]), as_of=as_of_text),
        byte_limit=MAX_RESPONSE_BYTES,
        too_large_code="candidate_capacity_exceeded",
        too_large_message="这次要读的候选方案数据太多，系统没有给出不完整结果。请缩小筛选范围后点「刷新」。",
    )


@api_endpoint
def run_candidate_list(run_ref):
    single_value_arguments(("status", "sort", "order", "page", "size", "snapshot_ref"), message=ARGUMENTS_REJECTED)
    scope = RunCandidateCatalogScope(run_ref, request.args.get("status", "all"), request.args.get("sort", "sequence"),
                                     request.args.get("order", "asc"), _integer("page", "1"), _integer("size", "20"))
    return candidate_response(
        request.args.get("snapshot_ref"),
        lambda bind: WorkbenchRunCandidateQueryService(g.db).catalog(scope, bind_snapshot=bind),
    )


@api_endpoint
def run_candidate_workspace(candidate_ref):
    single_value_arguments(WORKSPACE_ARGS, message=ARGUMENTS_REJECTED)
    scope = _scope(candidate_ref)
    token = request.args.get("snapshot_ref")
    return candidate_response(
        token,
        lambda bind: WorkbenchRunCandidateQueryService(g.db).workspace(
            scope, bind_snapshot=bind, continuation=token is not None
        ),
    )


@api_endpoint
def run_candidate_identity(candidate_ref):
    single_value_arguments(("snapshot_ref",), message=ARGUMENTS_REJECTED)
    return candidate_response(
        request.args.get("snapshot_ref"),
        lambda bind: WorkbenchRunCandidateQueryService(g.db).identity(candidate_ref, bind_snapshot=bind),
    )


@api_endpoint
def run_candidate_export(candidate_ref):
    single_value_arguments(WORKSPACE_ARGS + ("format",), message=ARGUMENTS_REJECTED)
    fmt, token = request.args.get("format"), request.args.get("snapshot_ref")
    if fmt not in ("csv", "xlsx") or not token:
        reject("invalid_input", "没有选好导出格式，或数据已更新，没有开始下载。请点「刷新」后重新点「导出」。", 400)
    scope = _scope(candidate_ref)
    data, snapshot = WorkbenchRunCandidateQueryService(g.db).export_workspace(scope, bind_snapshot=snapshot_binder(token))
    download = write_run_candidate_export(data, snapshot, fmt)
    response = send_file(BytesIO(download.content), mimetype=download.mime_type, as_attachment=True,
                         download_name=download.filename, max_age=0)
    response.headers["X-Workbench-Row-Count"] = str(download.row_count)
    response.headers["X-Workbench-Task-Count"] = str(data["task_count"])
    response.headers["X-Workbench-Candidate-Ref"] = candidate_ref
    response.headers["X-Workbench-Snapshot-Ref"] = snapshot["snapshot_ref"]
    return response


def _analysis_response(candidate_ref, reader):
    single_value_arguments(("snapshot_ref",), message=ARGUMENTS_REJECTED)
    return candidate_response(
        request.args.get("snapshot_ref"),
        lambda bind: reader(g.db, candidate_ref, bind_snapshot=bind),
    )


@api_endpoint
def run_candidate_analysis(candidate_ref):
    return _analysis_response(candidate_ref, read_candidate_analysis)


@api_endpoint
def run_candidate_adoptions(candidate_ref):
    return _analysis_response(candidate_ref, read_candidate_history)


def register_run_candidate_routes(bp):
    bp.add_url_rule("/api/workbench/v1/scheduling/runs/<run_ref>/candidates", view_func=run_candidate_list, methods=["GET"])
    base = "/api/workbench/v1/scheduling/candidates/<candidate_ref>"
    bp.add_url_rule(base, endpoint="run_candidate_detail", view_func=run_candidate_workspace, methods=["GET"])
    bp.add_url_rule(base + "/workspace", view_func=run_candidate_workspace, methods=["GET"])
    bp.add_url_rule(base + "/identity", view_func=run_candidate_identity, methods=["GET"])
    bp.add_url_rule(base + "/export", view_func=run_candidate_export, methods=["GET"])
    bp.add_url_rule(base + "/analysis", view_func=run_candidate_analysis, methods=["GET"])
    bp.add_url_rule(base + "/adoptions", view_func=run_candidate_adoptions, methods=["GET"])
    register_run_decision_routes(bp)
