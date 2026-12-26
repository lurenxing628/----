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
from core.services.workbench.facts.candidate_read_source import candidate_snapshot_identity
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
    query_success_issued_bytes,
    query_success_issued_chunks,
)
from web.read_cache import CachedValue, get_read_cache

from .api_responses import api_endpoint
from .read_budget import PLAN_READ_SLOTS
from .read_context import DeferredReadSnapshot, snapshot_binder
from .request_json import single_value_arguments
from .run_decision import register_run_decision_routes

WORKSPACE_ARGS = ("range_start", "range_end", "batch_ref", "sort", "order", "snapshot_ref")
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


def candidate_response(token, run_read):
    """候选读取一族（列表、工作区、身份、分析、采用历史、基准对照）共用一次解票的延迟快照。续读在读事务里查到永久对象后
    即核票：列表在运行头后、工作区与基准对照在归属标量后直接做完整 ``bind``（范围全由请求给定），身份、分析与采用历史
    先按已知范围早拒（``DeferredReadSnapshot.require_scope``）再核事实；首读过了 413 上限才签票。"""
    snap = DeferredReadSnapshot(token)
    data, snapshot = run_read(snap)
    return query_success_issued_bytes(
        encode_json_bytes(data),
        snapshot=snapshot,
        as_of_text=snap.as_of_text,
        issue_snapshot=snap.issue,
        byte_limit=MAX_RESPONSE_BYTES,
        too_large_code="candidate_capacity_exceeded",
        too_large_message="这次要读的候选方案数据太多，请缩小筛选范围后点「刷新」。",
    )


@api_endpoint
def run_candidate_list(run_ref):
    single_value_arguments(("status", "sort", "order", "page", "size", "snapshot_ref"), message=ARGUMENTS_REJECTED)
    scope = RunCandidateCatalogScope(
        run_ref,
        request.args.get("status", "all"),
        request.args.get("sort", "sequence"),
        request.args.get("order", "asc"),
        _integer("page", "1"),
        _integer("size", "20"),
    )
    return candidate_response(
        request.args.get("snapshot_ref"),
        lambda snap: WorkbenchRunCandidateQueryService(g.db).catalog(scope, bind_snapshot=snap.bind),
    )


@api_endpoint
def run_candidate_workspace(candidate_ref):
    single_value_arguments(WORKSPACE_ARGS, message=ARGUMENTS_REJECTED)
    scope = _scope(candidate_ref)
    token = request.args.get("snapshot_ref")
    snap = DeferredReadSnapshot(token)
    store = CandidateStore(g.db)
    run_ref = store.candidate_run(candidate_ref)
    identity = candidate_snapshot_identity(run_ref, candidate_ref)
    # 永久候选归属不可变：一次完成续读范围与身份核验（409 先于 404），首读仅挂起待出口过字节上限后签票。
    snap.bind(scope.scope(), identity)

    cache = get_read_cache(current_app)
    base_key = ("candidate_workspace_base", run_ref, candidate_ref)
    cached: Optional[_CachedCandidateWorkspaceBase] = cache.get_cached(base_key)
    if cached is None:
        if scope.batch_ref is not None and not store.has_admitted_batch(run_ref, scope.batch_ref):
            reject("entity_not_found", "该批次不在候选方案中，请重新选择。", 404)

        def _load_base(
            _ctx: Any,
            _publish_binding: Any,
        ) -> Tuple[CandidateWorkspaceSource, Dict[str, Any]]:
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
    return query_success_issued_chunks(
        chunks,
        snapshot=snap.rebound,
        as_of_text=snap.as_of_text,
        issue_snapshot=snap.issue,
        byte_limit=MAX_RESPONSE_BYTES,
        too_large_code="candidate_capacity_exceeded",
        too_large_message="这次要读的候选方案数据太多，请缩小筛选范围后点「刷新」。",
    )


@api_endpoint
def run_candidate_baseline(candidate_ref):
    single_value_arguments(WORKSPACE_ARGS, message=ARGUMENTS_REJECTED)
    scope = _scope(candidate_ref, RunCandidateBaselineScope)
    token = request.args.get("snapshot_ref")
    return candidate_response(
        token,
        lambda snap: WorkbenchRunCandidateBaselineQueryService(g.db).baseline(
            scope, bind_snapshot=snap.bind, continuation=token is not None
        ),
    )


@api_endpoint
def run_candidate_identity(candidate_ref):
    single_value_arguments(("snapshot_ref",), message=ARGUMENTS_REJECTED)
    token = request.args.get("snapshot_ref")
    return candidate_response(
        token,
        lambda snap: WorkbenchRunCandidateQueryService(g.db).identity(
            candidate_ref, bind_snapshot=snap.bind, require_scope=snap.require_scope, continuation=token is not None
        ),
    )


@api_endpoint
def run_candidate_export(candidate_ref):
    single_value_arguments(WORKSPACE_ARGS + ("format",), message=ARGUMENTS_REJECTED)
    fmt, token = request.args.get("format"), request.args.get("snapshot_ref")
    if fmt not in ("csv", "xlsx") or not token:
        reject("invalid_input", "没有选好导出格式，或数据已更新，没有开始下载。请点「刷新」后重新点「导出」。", 400)
    scope = _scope(candidate_ref)
    data, snapshot = WorkbenchRunCandidateQueryService(g.db).export_workspace(
        scope, bind_snapshot=snapshot_binder(token)
    )
    download = write_run_candidate_export(data, snapshot, fmt)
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
        response.headers["X-Workbench-Snapshot-Ref"] = snapshot["snapshot_ref"]
        return response
    except BaseException:
        with suppress(OSError):
            download.stream.close()
        raise


def _analysis_response(candidate_ref, reader):
    single_value_arguments(("snapshot_ref",), message=ARGUMENTS_REJECTED)
    return candidate_response(
        request.args.get("snapshot_ref"),
        lambda snap: reader(g.db, candidate_ref, bind_snapshot=snap.bind, require_scope=snap.require_scope),
    )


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
