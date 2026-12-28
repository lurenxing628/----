"""Register permanent candidate GETs explicitly; no global initialization here."""

import re
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from flask import current_app, g, request, send_file

from core.models.workbench_run_baseline import RunCandidateBaselineScope
from core.models.workbench_run_candidate import (
    MAX_RESPONSE_BYTES,
    RunCandidateCatalogScope,
    RunCandidateReadScope,
    reject,
)
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.run.candidate_analysis import read_candidate_analysis
from core.services.workbench.run.candidate_baseline import WorkbenchRunCandidateBaselineQueryService
from core.services.workbench.run.candidate_export import write_run_candidate_export
from core.services.workbench.run.candidate_history import read_candidate_history
from core.services.workbench.run.candidates import (
    CandidateWorkspaceBase,
    CandidateWorkspaceSource,
    WorkbenchRunCandidateQueryService,
    build_candidate_workspace_base,
    project_candidate_workspace_from_base,
)
from web.api_responses import (
    encode_json_bytes,
    encode_object_with_preencoded_field,
    query_success_bytes,
    query_success_chunks,
)
from web.read_cache import CachedValue, get_read_cache

from .api_responses import api_endpoint
from .read_budget import PLAN_READ_SLOTS
from .request_json import single_value_arguments
from .request_params import current_snapshot_time, parse_as_of
from .run_decision import register_run_decision_routes

WORKSPACE_ARGS = ("range_start", "range_end", "batch_ref", "sort", "order")
ARGUMENTS_REJECTED = "候选方案的筛选条件有重复或不支持的项，当前筛选没有变化。请刷新页面后重新选择。"


@dataclass(frozen=True)
class _CachedCandidateWorkspaceBase:
    base: CandidateWorkspaceBase
    gantt_graph_bytes: bytes


def _integer(name, default: str):
    value = request.args.get(name, default)
    if re.fullmatch(r"[1-9][0-9]{0,5}", value) is None:
        reject("invalid_input", "页码或每页数量填写不对，列表没有变化。请回到第 1 页重新查询。", 400)
    return int(value)


def _scope(candidate_ref, scope_type=RunCandidateReadScope):
    return scope_type(
        candidate_ref,
        request.args.get("range_start"),
        request.args.get("range_end"),
        request.args.get("batch_ref"),
        request.args.get("sort", "sequence"),
        request.args.get("order", "asc"),
    )


def candidate_response(run_read):
    as_of = current_snapshot_time()
    data = run_read()
    return query_success_bytes(
        encode_json_bytes(data),
        as_of,
        byte_limit=MAX_RESPONSE_BYTES,
        too_large_code="candidate_capacity_exceeded",
        too_large_message="这次要读的候选方案数据太多，请缩小筛选范围后点「刷新」。",
    )


@api_endpoint
def run_candidate_list(run_ref):
    single_value_arguments(("status", "sort", "order", "page", "size"), message=ARGUMENTS_REJECTED)
    scope = RunCandidateCatalogScope(
        run_ref,
        request.args.get("status", "all"),
        request.args.get("sort", "sequence"),
        request.args.get("order", "asc"),
        _integer("page", "1"),
        _integer("size", "20"),
    )
    return candidate_response(lambda: WorkbenchRunCandidateQueryService(g.db).catalog(scope))


@api_endpoint
def run_candidate_workspace(candidate_ref):
    single_value_arguments(WORKSPACE_ARGS, message=ARGUMENTS_REJECTED)
    as_of = current_snapshot_time()
    scope = _scope(candidate_ref)
    store = CandidateStore(g.db)
    run_ref = store.candidate_run(candidate_ref)

    cache = get_read_cache(current_app)
    base_key = ("candidate_workspace_base", run_ref, candidate_ref)
    cached: Optional[_CachedCandidateWorkspaceBase] = cache.get_cached(base_key)
    if cached is None:
        if scope.batch_ref is not None and not store.has_admitted_batch(run_ref, scope.batch_ref):
            reject("entity_not_found", "该批次不在候选方案中，请重新选择。", 404)

        def _load_base(_ctx: Any) -> Tuple[CandidateWorkspaceSource, Dict[str, Any]]:
            return WorkbenchRunCandidateQueryService(g.db).load_workspace_source(candidate_ref)

        def _project_base(
            loaded: Tuple[CandidateWorkspaceSource, Dict[str, Any]],
        ) -> Tuple[CandidateWorkspaceBase, Dict[str, Any]]:
            source, candidate_dto = loaded
            return build_candidate_workspace_base(source, candidate_dto=candidate_dto)

        def _encode_base(
            raw: Tuple[CandidateWorkspaceBase, Dict[str, Any]],
        ) -> CachedValue[_CachedCandidateWorkspaceBase]:
            compact_base, raw_gantt_graph = raw
            graph_bytes = encode_json_bytes(raw_gantt_graph)
            return CachedValue.structured_snapshot(
                _CachedCandidateWorkspaceBase(
                    base=compact_base,
                    gantt_graph_bytes=graph_bytes,
                )
            )

        cached = cache.get_or_compute(
            base_key,
            slot_budget=PLAN_READ_SLOTS,
            open_snapshot=lambda: candidate_read_snapshot(g.db),
            read_actual_key=lambda _ctx: base_key,
            load=_load_base,
            project=_project_base,
            encode=_encode_base,
        )

    base = cached.base
    data_without_graph = project_candidate_workspace_from_base(base, scope)
    chunks = encode_object_with_preencoded_field(data_without_graph, "gantt_graph", cached.gantt_graph_bytes)
    return query_success_chunks(
        chunks,
        as_of,
        byte_limit=MAX_RESPONSE_BYTES,
        too_large_code="candidate_capacity_exceeded",
        too_large_message="这次要读的候选方案数据太多，请缩小筛选范围后点「刷新」。",
    )


@api_endpoint
def run_candidate_baseline(candidate_ref):
    single_value_arguments(WORKSPACE_ARGS, message=ARGUMENTS_REJECTED)
    scope = _scope(candidate_ref, RunCandidateBaselineScope)
    return candidate_response(lambda: WorkbenchRunCandidateBaselineQueryService(g.db).baseline(scope))


@api_endpoint
def run_candidate_identity(candidate_ref):
    single_value_arguments((), message=ARGUMENTS_REJECTED)
    return candidate_response(lambda: WorkbenchRunCandidateQueryService(g.db).identity(candidate_ref))


@api_endpoint
def run_candidate_export(candidate_ref):
    single_value_arguments(WORKSPACE_ARGS + ("format", "as_of"), message=ARGUMENTS_REJECTED)
    fmt = request.args.get("format")
    if fmt not in ("csv", "xlsx"):
        reject("invalid_input", "没有选好导出格式，没有开始下载。请重新点「导出」。", 400)
    raw_as_of = request.args.get("as_of")
    _, as_of_text = (
        parse_as_of(raw_as_of)
        if raw_as_of is not None
        else (None, current_snapshot_time().isoformat(timespec="seconds"))
    )
    scope = _scope(candidate_ref)
    data = WorkbenchRunCandidateQueryService(g.db).export_workspace(scope)
    download = write_run_candidate_export(data, as_of_text, fmt)
    try:
        response = send_file(
            download.stream,
            mimetype=download.mime_type,
            as_attachment=True,
            download_name=download.filename,
            max_age=0,
        )
        response.headers["X-Workbench-Row-Count"] = str(download.row_count)
        response.headers["X-Workbench-Task-Count"] = str(data["task_count"])
        response.headers["X-Workbench-Candidate-Ref"] = candidate_ref
        response.headers["X-Workbench-As-Of"] = as_of_text
        return response
    except BaseException:
        with suppress(OSError):
            download.stream.close()
        raise


def _analysis_response(candidate_ref, reader):
    single_value_arguments((), message=ARGUMENTS_REJECTED)
    return candidate_response(lambda: reader(g.db, candidate_ref))


@api_endpoint
def run_candidate_analysis(candidate_ref):
    return _analysis_response(candidate_ref, read_candidate_analysis)


@api_endpoint
def run_candidate_adoptions(candidate_ref):
    return _analysis_response(candidate_ref, read_candidate_history)


def register_run_candidate_routes(bp):
    bp.add_url_rule(
        "/api/workbench/v1/scheduling/runs/<run_ref>/candidates", view_func=run_candidate_list, methods=["GET"]
    )
    base = "/api/workbench/v1/scheduling/candidates/<candidate_ref>"
    bp.add_url_rule(base, endpoint="run_candidate_detail", view_func=run_candidate_workspace, methods=["GET"])
    bp.add_url_rule(base + "/workspace", view_func=run_candidate_workspace, methods=["GET"])
    bp.add_url_rule(base + "/baseline", view_func=run_candidate_baseline, methods=["GET"])
    bp.add_url_rule(base + "/identity", view_func=run_candidate_identity, methods=["GET"])
    bp.add_url_rule(base + "/export", view_func=run_candidate_export, methods=["GET"])
    bp.add_url_rule(base + "/analysis", view_func=run_candidate_analysis, methods=["GET"])
    bp.add_url_rule(base + "/adoptions", view_func=run_candidate_adoptions, methods=["GET"])
    register_run_decision_routes(bp)
