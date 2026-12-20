"""Read API registration only. The workbench owner registers these routes.

GET /plans?collection=history&size=20[&cursor=opaque]
GET /plans/<plan_ref> is an alias of the workspace read, sharing its exact scope.
GET /plans/<plan_ref>/workspace[?range_start=local&range_end=local&snapshot_ref=opaque]
GET /plans/<plan_ref>/tasks?snapshot_ref=opaque[&range_start=local&range_end=local&page=1&size=5000]
GET /plans/<plan_ref>/gantt-graph?snapshot_ref=opaque[&range_start=local&range_end=local]
GET /plans/<plan_ref>/capacity?snapshot_ref=opaque[&range_start=local&range_end=local]
GET /plans/<plan_ref>/baseline?snapshot_ref=opaque[&range_start=local&range_end=local&page=1&size=5000]
GET /plans/<plan_ref>/export?format=csv|xlsx&snapshot_ref=opaque[&range_start=local&range_end=local]
The scope is exact; unknown parameters (including unsupported filters) are refused.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from io import BytesIO
from typing import Any, Callable, Dict, FrozenSet, Hashable, List, Mapping, Optional, Tuple

from flask import current_app, g, request, send_file

from core.errors import ValidationError
from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_WINDOW_RESPONSE_BYTES
from core.models.workbench_plan_scope import PLAN_READ_TTL_SECONDS, PlanCatalogScope, PlanReadScope
from core.services.workbench.facts.history_documents import OfficialVersionGraphArtifact
from core.services.workbench.facts.source_revisions import (
    PLAN_CATALOG_SOURCE_KEYS,
    PLAN_SOURCE_KEYS,
    read_source_revisions,
)
from core.services.workbench.plan.export import write_plan_export
from core.services.workbench.plan.queries import (
    PlanReadLoad,
    PlanWindowIndex,
    WorkbenchPlanQueryService,
    open_window_seed_snapshot,
    read_window_index_seed_rows,
    resolve_plan_versions,
)
from core.services.workbench.plan.read_context import PlanReadContext
from core.shared.local_datetime import LocalWindow
from web.api_responses import (
    encode_json_bytes,
    query_success,
    query_success_bytes,
    query_success_issued_bytes,
)
from web.public_token_registry import issue_public_token, resolve_public_token
from web.read_cache import CachedValue, PrivateRequestAbort, WorkbenchReadCache, get_read_cache

from .api_responses import api_endpoint
from .read_budget import PLAN_READ_SLOTS
from .read_context import (
    bind_read_snapshot,
    current_snapshot_time,
    fact_value,
    issue_read_facts_text,
    read_snapshot_time,
    rebind_read_facts_text,
    resolve_read_snapshot,
)
from .request_json import single_value_arguments
from .version_graph_cache import get_official_version_graph

_CURSOR_SCOPE = "workbench-plan-catalog-cursor-v1"
_TOO_LARGE_MESSAGE = "这次要读的计划数据太多，系统没有给出不完整结果。请缩小日期范围后点「刷新」。"


@dataclass(frozen=True)
class _CachedPlanEntry:
    data_bytes: bytes
    scope_text: str
    state_fingerprint: Tuple[str, bytes]


def _arguments(allowed):
    single_value_arguments(allowed, message="计划的筛选条件有重复或不支持的项，当前筛选没有变化。请刷新页面后重新选择。")


def _response(data, snapshot):
    return query_success(data, snapshot, byte_limit=MAX_WINDOW_RESPONSE_BYTES,
        too_large_message=_TOO_LARGE_MESSAGE)


def _response_bytes(data_bytes: bytes, snapshot):
    return query_success_bytes(data_bytes, snapshot, byte_limit=MAX_WINDOW_RESPONSE_BYTES,
        too_large_message=_TOO_LARGE_MESSAGE)


def _plan_version_key(state: Mapping[str, int]) -> Tuple[int, ...]:
    return tuple(state[key] for key in PLAN_SOURCE_KEYS)


def _plan_cache_key(projection_id: str, state: Mapping[str, int], params_key: Hashable) -> Tuple[Any, ...]:
    return ("plan", projection_id, _plan_version_key(state), params_key)


def _get_plan_window_index(
    cache: WorkbenchReadCache,
    conn: Any,
    version: int,
    window: LocalWindow,
    artifact: OfficialVersionGraphArtifact,
) -> PlanWindowIndex:
    """槽外按 ``("plan_window_index", version, window.bounds_us)`` 缓存时间窗有序行锚点与全窗跨度。"""
    ver = int(version)
    key = ("plan_window_index", ver, window.bounds_us)

    def load(repo: Any, _publish_binding: Any) -> Tuple[List[Dict[str, Any]], FrozenSet[str]]:
        extra_ops = artifact.frozen_segment_window_ops(window.start, window.end)
        seed_rows = read_window_index_seed_rows(
            repo,
            version=ver,
            window=window,
            extra_operation_refs=extra_ops,
        )
        return seed_rows, extra_ops

    def project(loaded: Tuple[List[Dict[str, Any]], FrozenSet[str]]) -> PlanWindowIndex:
        seed_rows, extra_ops = loaded
        anchors = tuple((row["start_us"], row["id"]) for row in seed_rows)
        task_span = PlanReadContext.rows_span(seed_rows, artifact.parsed_frozen_segments)
        return PlanWindowIndex(anchors=anchors, task_span=task_span, extra_operation_refs=extra_ops)

    return cache.get_or_compute(
        key,
        slot_budget=PLAN_READ_SLOTS,
        open_snapshot=lambda: open_window_seed_snapshot(conn, logger=current_app.logger),
        read_actual_key=lambda _repo: key,
        load=load,
        project=project,
        encode=CachedValue,
    )


def _cached_plan_read(
    projection_id: str,
    scope: PlanReadScope,
    params_key: Hashable,
    *,
    token: Optional[str],
    load_fn: Callable[[WorkbenchPlanQueryService, PlanReadContext, Optional[PlanWindowIndex]], PlanReadLoad],
    preload_baseline: bool = False,
    preload_window_index: bool = False,
):
    as_of_text = current_snapshot_time().isoformat(timespec="seconds") if token is None else ""
    cache = get_read_cache(current_app)
    probe_state = read_source_revisions(g.db, PLAN_SOURCE_KEYS)
    probe_key = _plan_cache_key(projection_id, probe_state, params_key)
    binding = None
    cached_entry: Optional[_CachedPlanEntry] = cache.get_cached(probe_key)

    if cached_entry is not None:
        entry = cached_entry
    else:
        version, baseline_version = resolve_plan_versions(g.db, scope.plan_ref, logger=current_app.logger)
        if token is not None:
            binding = resolve_read_snapshot(token)
            rebind_read_facts_text(content_text(scope.scope()), fact_value(probe_state), token, binding=binding)
        artifact = get_official_version_graph(
            cache, g.db, version, slot_budget=PLAN_READ_SLOTS, logger=current_app.logger
        )
        version_graphs: Dict[int, OfficialVersionGraphArtifact] = {version: artifact}
        if preload_baseline and baseline_version is not None:
            version_graphs[baseline_version] = get_official_version_graph(
                cache, g.db, baseline_version, slot_budget=PLAN_READ_SLOTS, logger=current_app.logger
            )
        window_index: Optional[PlanWindowIndex] = (
            _get_plan_window_index(cache, g.db, version, scope.window, artifact)
            if preload_window_index and scope.window is not None
            else None
        )
        reader = WorkbenchPlanQueryService(g.db, current_app.logger, version_graphs=version_graphs)

        admit_binding: Optional[Callable[[Tuple[str, Tuple[str, bytes]]], None]] = None
        if token is not None:
            req_token = token

            def _admit_binding(binding_fact: Tuple[str, Tuple[str, bytes]]) -> None:
                fact_scope_text, fact_fp = binding_fact
                rebind_read_facts_text(fact_scope_text, fact_fp, req_token, binding=binding)

            admit_binding = _admit_binding

        def load(
            ctx: PlanReadContext,
            publish_binding: Callable[[Tuple[str, Tuple[str, bytes]]], None],
        ) -> Tuple[PlanReadLoad, str, Tuple[str, bytes]]:
            scope_text = content_text(scope.scope())
            state_fp = fact_value(ctx.state)
            binding_fact = (scope_text, state_fp)
            if token is not None:
                ctx.resolve(scope.plan_ref)
                publish_binding(binding_fact)
                try:
                    rebind_read_facts_text(scope_text, state_fp, token, binding=binding)
                except WorkbenchCommandRejected as exc:
                    raise PrivateRequestAbort(exc) from None
                return load_fn(reader, ctx, window_index), scope_text, state_fp
            loaded = load_fn(reader, ctx, window_index)
            publish_binding(binding_fact)
            return loaded, scope_text, state_fp

        def project(
            loaded: Tuple[PlanReadLoad, str, Tuple[str, bytes]],
        ) -> Tuple[Dict[str, Any], str, Tuple[str, bytes]]:
            facts, scope_text, state_fp = loaded
            return facts.project(), scope_text, state_fp

        def encode(raw: Tuple[Dict[str, Any], str, Tuple[str, bytes]]) -> CachedValue[_CachedPlanEntry]:
            data, scope_text, state_fp = raw
            data_bytes = encode_json_bytes(data)
            cached = _CachedPlanEntry(
                data_bytes=data_bytes,
                scope_text=scope_text,
                state_fingerprint=state_fp,
            )
            return CachedValue(payload=cached)

        entry = cache.get_or_compute(
            probe_key,
            slot_budget=PLAN_READ_SLOTS,
            open_snapshot=reader.read_snapshot,
            read_actual_key=lambda ctx: _plan_cache_key(projection_id, ctx.state, params_key),
            load=load,
            project=project,
            encode=encode,
            admit_binding=admit_binding,
        )

    if token is not None:
        snapshot = rebind_read_facts_text(entry.scope_text, entry.state_fingerprint, token, binding=binding)
        return _response_bytes(entry.data_bytes, snapshot)
    return query_success_issued_bytes(
        entry.data_bytes,
        snapshot=None,
        as_of_text=as_of_text,
        issue_snapshot=lambda: issue_read_facts_text(
            entry.scope_text, entry.state_fingerprint, as_of=as_of_text
        ),
        byte_limit=MAX_WINDOW_RESPONSE_BYTES,
        too_large_message=_TOO_LARGE_MESSAGE,
    )


def _cursor(scope_dict):
    token = request.args.get("cursor")
    snapshot = request.args.get("snapshot_ref")
    if token is None:
        return None, snapshot
    try:
        payload = resolve_public_token(_CURSOR_SCOPE, token, message="翻页位置已失效，请回到第 1 页重新查询。", field="cursor")
    except ValidationError as exc:
        raise WorkbenchCommandRejected("snapshot_stale", "翻页位置已失效，请回到第 1 页重新查询。") from exc
    if payload["scope"] != scope_dict or (snapshot is not None and snapshot != payload["snapshot_ref"]):
        raise WorkbenchCommandRejected("snapshot_stale", "翻页位置已失效，请回到第 1 页重新查询。")
    return payload["seek"], payload["snapshot_ref"]


@api_endpoint
def plan_list():
    _arguments(("collection", "size", "cursor", "snapshot_ref"))
    size = request.args.get("size", "20")
    if re.fullmatch(r"[1-9][0-9]?", size) is None:
        raise WorkbenchCommandRejected("invalid_input", "每页数量要填 1 至 50 的整数，列表没有变化。请回到第 1 页重新查询。", 400)
    scope = PlanCatalogScope(request.args.get("collection", "history"), int(size))
    scope_dict = scope.scope()
    seek, token = _cursor(scope_dict)
    as_of, binding = read_snapshot_time(token)
    reader = WorkbenchPlanQueryService(g.db, current_app.logger)
    with reader.read_snapshot() as context:
        snapshot = bind_read_snapshot(
            scope_dict,
            read_source_revisions(context.conn, PLAN_CATALOG_SOURCE_KEYS),
            token,
            as_of=as_of,
            binding=binding,
        )
        data, next_seek = reader.catalog_page(context, scope, seek)
        data["page"]["next_cursor"] = None
        if next_seek is not None:
            binding = {"scope": scope_dict, "snapshot_ref": snapshot["snapshot_ref"], "seek": next_seek}
            data["page"]["next_cursor"] = issue_public_token(_CURSOR_SCOPE, binding, key=(snapshot["snapshot_ref"], next_seek), ttl_seconds=PLAN_READ_TTL_SECONDS)
    return _response(data, snapshot)


@api_endpoint
def plan_workspace(plan_ref):
    _arguments(("range_start", "range_end", "snapshot_ref"))
    scope = PlanReadScope(plan_ref, request.args.get("range_start"), request.args.get("range_end"))
    token = request.args.get("snapshot_ref")
    return _cached_plan_read(
        "plan_workspace",
        scope,
        (scope.plan_ref, scope.range_start, scope.range_end),
        token=token,
        load_fn=lambda reader, context, _window_index: reader.workspace(context, scope),
        preload_baseline=scope.window is not None,
    )


@api_endpoint
def plan_baseline(plan_ref):
    _arguments(("range_start", "range_end", "snapshot_ref", "page", "size"))
    token = request.args.get("snapshot_ref")
    if not token:
        raise WorkbenchCommandRejected("invalid_input", "缺少当前计划的数据版本编号，请刷新页面后重试。", 400)
    page_raw, size_raw = request.args.get("page", "1"), request.args.get("size", "5000")
    if re.fullmatch(r"[1-9][0-9]{0,5}", page_raw) is None or re.fullmatch(r"[1-9][0-9]{0,3}", size_raw) is None:
        raise WorkbenchCommandRejected("invalid_input", "原安排对比的分页参数不正确，请刷新页面后重试。", 400)
    page, size = int(page_raw), int(size_raw)
    if size > 5000:
        raise WorkbenchCommandRejected("invalid_input", "原安排对比每页最多读取 5000 条，请缩小每页数量后重试。", 400)
    scope = PlanReadScope(plan_ref, request.args.get("range_start"), request.args.get("range_end"))
    return _cached_plan_read(
        "plan_baseline",
        scope,
        (scope.plan_ref, scope.range_start, scope.range_end, page, size),
        token=token,
        load_fn=lambda reader, context, _window_index: reader.baseline_comparison(
            context, scope, page=page, size=size
        ),
        preload_baseline=True,
    )


@api_endpoint
def plan_tasks(plan_ref):
    _arguments(("range_start", "range_end", "snapshot_ref", "page", "size"))
    token = request.args.get("snapshot_ref")
    if not token:
        raise WorkbenchCommandRejected("invalid_input", "缺少当前计划的数据版本编号，请刷新页面后重试。", 400)
    page_raw, size_raw = request.args.get("page", "1"), request.args.get("size", "5000")
    if re.fullmatch(r"[1-9][0-9]{0,5}", page_raw) is None or re.fullmatch(r"[1-9][0-9]{0,3}", size_raw) is None:
        raise WorkbenchCommandRejected("invalid_input", "工序安排的分页参数不正确，请刷新页面后重试。", 400)
    page, size = int(page_raw), int(size_raw)
    if size > 5000:
        raise WorkbenchCommandRejected("invalid_input", "工序安排每页最多读取 5000 条，请缩小每页数量后重试。", 400)
    scope = PlanReadScope(plan_ref, request.args.get("range_start"), request.args.get("range_end"))
    return _cached_plan_read(
        "plan_tasks",
        scope,
        (scope.plan_ref, scope.range_start, scope.range_end, page, size),
        token=token,
        load_fn=lambda reader, context, window_index: reader.tasks_page(
            context, scope, page=page, size=size, window_index=window_index
        ),
        preload_window_index=scope.window is not None,
    )


@api_endpoint
def plan_gantt_graph(plan_ref):
    _arguments(("range_start", "range_end", "snapshot_ref"))
    token = request.args.get("snapshot_ref")
    if not token:
        raise WorkbenchCommandRejected("invalid_input", "缺少当前计划的数据版本编号，请刷新页面后重试。", 400)
    scope = PlanReadScope(plan_ref, request.args.get("range_start"), request.args.get("range_end"))
    return _cached_plan_read(
        "plan_gantt_graph",
        scope,
        (scope.plan_ref, scope.range_start, scope.range_end),
        token=token,
        load_fn=lambda reader, context, _window_index: reader.gantt_graph(context, scope),
    )


@api_endpoint
def plan_capacity(plan_ref):
    _arguments(("range_start", "range_end", "snapshot_ref"))
    token = request.args.get("snapshot_ref")
    if not token:
        raise WorkbenchCommandRejected("invalid_input", "缺少当前计划的数据版本编号，请刷新页面后重试。", 400)
    scope = PlanReadScope(plan_ref, request.args.get("range_start"), request.args.get("range_end"))
    return _cached_plan_read(
        "plan_capacity",
        scope,
        (scope.plan_ref, scope.range_start, scope.range_end),
        token=token,
        load_fn=lambda reader, context, _window_index: reader.capacity_projections(context, scope),
    )


@api_endpoint
def plan_export(plan_ref):
    _arguments(("format", "range_start", "range_end", "snapshot_ref"))
    fmt, token = request.args.get("format"), request.args.get("snapshot_ref")
    if fmt not in ("csv", "xlsx") or not token:
        raise WorkbenchCommandRejected("invalid_input", "没有选好导出格式，或数据已更新，没有开始下载。请点「刷新」后重新点「导出计划」。", 400)
    scope = PlanReadScope(plan_ref, request.args.get("range_start"), request.args.get("range_end"))
    version, _ = resolve_plan_versions(g.db, scope.plan_ref, logger=current_app.logger)
    scope_text = content_text(scope.scope())
    binding = resolve_read_snapshot(token)
    probe_state = read_source_revisions(g.db, PLAN_SOURCE_KEYS)
    rebind_read_facts_text(scope_text, fact_value(probe_state), token, binding=binding)
    artifact = get_official_version_graph(
        get_read_cache(current_app),
        g.db,
        version,
        slot_budget=PLAN_READ_SLOTS,
        logger=current_app.logger,
    )
    reader = WorkbenchPlanQueryService(g.db, current_app.logger)
    with PLAN_READ_SLOTS.slot():
        with reader.read_snapshot(version_graphs={version: artifact}) as context:
            context.resolve(scope.plan_ref)
            snapshot = rebind_read_facts_text(scope_text, fact_value(context.state), token, binding=binding)
            loaded = reader.export_workspace(context, scope)
        data = loaded.project()
    download = write_plan_export(data, snapshot, fmt)
    response = send_file(BytesIO(download.content), mimetype=download.mime_type, as_attachment=True,
                         download_name=download.filename, max_age=0)
    response.headers["X-Workbench-Row-Count"] = str(download.row_count)
    response.headers["X-Workbench-Snapshot-Ref"] = snapshot["snapshot_ref"]
    response.headers["X-Workbench-Plan-Ref"] = scope.plan_ref
    return response


def register_plan_read_routes(bp):
    bp.add_url_rule("/api/workbench/v1/plans", view_func=plan_list, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/plans/<plan_ref>", endpoint="plan_detail", view_func=plan_workspace, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/plans/<plan_ref>/workspace", view_func=plan_workspace, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/plans/<plan_ref>/tasks", view_func=plan_tasks, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/plans/<plan_ref>/gantt-graph", view_func=plan_gantt_graph, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/plans/<plan_ref>/capacity", view_func=plan_capacity, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/plans/<plan_ref>/baseline", view_func=plan_baseline, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/plans/<plan_ref>/export", view_func=plan_export, methods=["GET"])
