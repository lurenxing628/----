"""Read API registration only. The workbench owner registers these routes.

GET /plans?collection=history&size=20[&cursor=version]
GET /plans/<plan_ref> is an alias of the workspace read, sharing its exact scope.
GET /plans/<plan_ref>/workspace[?range_start=local&range_end=local]
GET /plans/<plan_ref>/tasks[?range_start=local&range_end=local&page=1&size=5000]
GET /plans/<plan_ref>/gantt-graph[?range_start=local&range_end=local]
GET /plans/<plan_ref>/capacity[?range_start=local&range_end=local]
GET /plans/<plan_ref>/baseline[?range_start=local&range_end=local&page=1&size=5000]
GET /plans/<plan_ref>/export?format=csv|xlsx&as_of=local&source_stamp=stamp[&range_start=local&range_end=local]
The scope is exact; unknown parameters (including unsupported filters) are refused.
"""

from __future__ import annotations

import re
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Callable, Dict, FrozenSet, Hashable, List, Mapping, Optional, Tuple

from flask import current_app, g, request, send_file

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_WINDOW_RESPONSE_BYTES
from core.models.workbench_plan_scope import PlanCatalogScope, PlanReadScope
from core.services.workbench.facts.history_documents import group_frozen_segments
from core.services.workbench.facts.source_revisions import (
    PLAN_SOURCE_KEYS,
    read_source_revisions,
)
from core.services.workbench.plan.export import write_plan_export
from core.services.workbench.plan.queries import (
    PlanReadLoad,
    PlanWindowIndex,
    WorkbenchPlanQueryService,
    open_window_seed_snapshot,
    read_window_index_inputs,
    resolve_plan_version,
)
from core.services.workbench.plan.read_context import PlanReadContext
from core.shared.local_datetime import LocalWindow
from web.api_responses import (
    encode_json_bytes,
    query_success,
    query_success_bytes,
)
from web.read_cache import (
    CachedValue,
    OfficialVersionDeliveryCache,
    WorkbenchReadCache,
    get_read_cache,
)

from .api_responses import api_endpoint
from .read_budget import PLAN_READ_SLOTS
from .request_json import single_value_arguments
from .request_params import (
    current_snapshot_time,
    format_source_stamp,
    page_integer,
    parse_as_of,
    parse_source_stamp,
    verify_source_stamp,
)

_TOO_LARGE_MESSAGE = "当前范围的计划数据过多，请缩小日期范围后点「刷新」。"


@dataclass(frozen=True)
class _CachedPlanEntry:
    data_bytes: bytes
    source_stamp: str

    def encoded_byte_count(self) -> int:
        return len(self.data_bytes) + len(self.source_stamp.encode("utf-8"))


def _arguments(allowed):
    single_value_arguments(allowed, message="计划的筛选条件无效，请刷新页面后重新选择。")


def _response(data, as_of):
    return query_success(data, as_of, byte_limit=MAX_WINDOW_RESPONSE_BYTES, too_large_message=_TOO_LARGE_MESSAGE)


def _plan_version_key(state: Mapping[str, int]) -> Tuple[int, ...]:
    return tuple(state[key] for key in PLAN_SOURCE_KEYS)


def _plan_cache_key(projection_id: str, state: Mapping[str, int], params_key: Hashable) -> Tuple[Any, ...]:
    return ("plan", projection_id, _plan_version_key(state), params_key)


def _get_plan_window_index(
    cache: WorkbenchReadCache,
    conn: Any,
    version: int,
    window: LocalWindow,
) -> PlanWindowIndex:
    """槽外按 ``("plan_window_index", version, window.bounds_us)`` 缓存时间窗有序行锚点与全窗跨度。"""
    ver = int(version)
    key = ("plan_window_index", ver, window.bounds_us)

    def load(repo: Any) -> Tuple[List[Dict[str, Any]], FrozenSet[str], List[Dict[str, Any]]]:
        return read_window_index_inputs(repo, version=ver, window=window)

    def project(
        loaded: Tuple[List[Dict[str, Any]], FrozenSet[str], List[Dict[str, Any]]],
    ) -> PlanWindowIndex:
        seed_rows, extra_ops, frozen_rows = loaded
        anchors = tuple((row["start_us"], row["id"]) for row in seed_rows)
        task_span = PlanReadContext.rows_span(seed_rows, group_frozen_segments(frozen_rows))
        return PlanWindowIndex(anchors=anchors, task_span=task_span, extra_operation_refs=extra_ops)

    return cache.get_or_compute(
        key,
        slot_budget=PLAN_READ_SLOTS,
        open_snapshot=lambda: open_window_seed_snapshot(conn, logger=current_app.logger),
        read_actual_key=lambda _repo: key,
        load=load,
        project=project,
        encode=CachedValue.structured_snapshot,
    )


def _cached_plan_read(
    projection_id: str,
    scope: PlanReadScope,
    params_key: Hashable,
    *,
    load_fn: Callable[[WorkbenchPlanQueryService, PlanReadContext, Optional[PlanWindowIndex]], PlanReadLoad],
    include_source_stamp: bool = False,
    preload_window_index: bool = False,
):
    as_of = current_snapshot_time()
    cache = get_read_cache(current_app)
    probe_state = read_source_revisions(g.db, PLAN_SOURCE_KEYS)
    probe_key = _plan_cache_key(projection_id, probe_state, params_key)
    cached_entry: Optional[_CachedPlanEntry] = cache.get_cached(probe_key)

    if cached_entry is not None:
        entry = cached_entry
    else:
        version = resolve_plan_version(g.db, scope.plan_ref, logger=current_app.logger)
        window_index: Optional[PlanWindowIndex] = (
            _get_plan_window_index(cache, g.db, version, scope.window)
            if preload_window_index and scope.window is not None
            else None
        )
        reader = WorkbenchPlanQueryService(g.db, current_app.logger, delivery_cache=OfficialVersionDeliveryCache(cache))

        def load(ctx: PlanReadContext) -> Tuple[PlanReadLoad, str]:
            return load_fn(reader, ctx, window_index), format_source_stamp(ctx.state, PLAN_SOURCE_KEYS)

        def project(loaded: Tuple[PlanReadLoad, str]) -> Tuple[Dict[str, Any], str]:
            facts, source_stamp = loaded
            return facts.project(), source_stamp

        def encode(raw: Tuple[Dict[str, Any], str]) -> CachedValue[_CachedPlanEntry]:
            data, source_stamp = raw
            return CachedValue.encoded_bytes(
                _CachedPlanEntry(data_bytes=encode_json_bytes(data), source_stamp=source_stamp)
            )

        entry = cache.get_or_compute(
            probe_key,
            slot_budget=PLAN_READ_SLOTS,
            open_snapshot=reader.read_snapshot,
            read_actual_key=lambda ctx: _plan_cache_key(projection_id, ctx.state, params_key),
            load=load,
            project=project,
            encode=encode,
        )

    return query_success_bytes(
        entry.data_bytes,
        as_of,
        source_stamp=entry.source_stamp if include_source_stamp else None,
        byte_limit=MAX_WINDOW_RESPONSE_BYTES,
        too_large_message=_TOO_LARGE_MESSAGE,
    )


@api_endpoint
def plan_list():
    _arguments(("collection", "size", "cursor"))
    size = request.args.get("size", "20")
    if re.fullmatch(r"[1-9][0-9]?", size) is None:
        raise WorkbenchCommandRejected("invalid_input", "每页数量请填写 1 至 50 的整数，然后重新查询。", 400)
    scope = PlanCatalogScope(request.args.get("collection", "history"), int(size))
    cursor_raw = request.args.get("cursor")
    seek = (
        None
        if cursor_raw is None
        else page_integer(cursor_raw, max_digits=12, message="翻页位置已失效，请回到第 1 页重新查询。")
    )
    as_of = current_snapshot_time()
    reader = WorkbenchPlanQueryService(g.db, current_app.logger)
    with reader.read_snapshot() as context:
        data, next_seek = reader.catalog_page(context, scope, seek)
        data["page"]["next_cursor"] = None if next_seek is None else str(next_seek)
    return _response(data, as_of)


@api_endpoint
def plan_workspace(plan_ref):
    _arguments(("range_start", "range_end"))
    scope = PlanReadScope(plan_ref, request.args.get("range_start"), request.args.get("range_end"))
    return _cached_plan_read(
        "plan_workspace",
        scope,
        (scope.plan_ref, scope.range_start, scope.range_end),
        load_fn=lambda reader, context, _window_index: reader.workspace(context, scope),
        include_source_stamp=True,
    )


@api_endpoint
def plan_baseline(plan_ref):
    _arguments(("range_start", "range_end", "page", "size"))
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
        load_fn=lambda reader, context, _window_index: reader.baseline_comparison(context, scope, page=page, size=size),
    )


@api_endpoint
def plan_tasks(plan_ref):
    _arguments(("range_start", "range_end", "page", "size"))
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
        load_fn=lambda reader, context, window_index: reader.tasks_page(
            context, scope, page=page, size=size, window_index=window_index
        ),
        preload_window_index=scope.window is not None,
    )


@api_endpoint
def plan_gantt_graph(plan_ref):
    _arguments(("range_start", "range_end"))
    scope = PlanReadScope(plan_ref, request.args.get("range_start"), request.args.get("range_end"))
    return _cached_plan_read(
        "plan_gantt_graph",
        scope,
        (scope.plan_ref, scope.range_start, scope.range_end),
        load_fn=lambda reader, context, _window_index: reader.gantt_graph(context, scope),
    )


@api_endpoint
def plan_capacity(plan_ref):
    _arguments(("range_start", "range_end"))
    scope = PlanReadScope(plan_ref, request.args.get("range_start"), request.args.get("range_end"))
    return _cached_plan_read(
        "plan_capacity",
        scope,
        (scope.plan_ref, scope.range_start, scope.range_end),
        load_fn=lambda reader, context, _window_index: reader.capacity_projections(context, scope),
        include_source_stamp=True,
    )


@api_endpoint
def plan_export(plan_ref):
    _arguments(("format", "range_start", "range_end", "as_of", "source_stamp"))
    fmt = request.args.get("format")
    if fmt not in ("csv", "xlsx"):
        raise WorkbenchCommandRejected("invalid_input", "请选择导出格式，或点「刷新」后重新点「导出」。", 400)
    _, as_of_text = parse_as_of(request.args.get("as_of"))
    provided_stamp = parse_source_stamp(
        request.args.get("source_stamp"),
        missing_message="当前计划数据已过期，请点「刷新」后重新点「导出」。",
    )
    scope = PlanReadScope(plan_ref, request.args.get("range_start"), request.args.get("range_end"))
    resolve_plan_version(g.db, scope.plan_ref, logger=current_app.logger)
    verify_source_stamp(read_source_revisions(g.db, PLAN_SOURCE_KEYS), PLAN_SOURCE_KEYS, provided_stamp)
    reader = WorkbenchPlanQueryService(
        g.db,
        current_app.logger,
        delivery_cache=OfficialVersionDeliveryCache(get_read_cache(current_app)),
    )
    with PLAN_READ_SLOTS.slot():
        with reader.read_snapshot() as context:
            context.resolve(scope.plan_ref)
            verify_source_stamp(context.state, PLAN_SOURCE_KEYS, provided_stamp)
            loaded = reader.export_workspace(context, scope)
        data = loaded.project()
    download = write_plan_export(data, as_of_text, fmt)
    try:
        response = send_file(
            download.stream,
            mimetype=download.mime_type,
            as_attachment=True,
            download_name=download.filename,
            max_age=0,
        )
        response.headers["X-Workbench-Row-Count"] = str(download.row_count)
        response.headers["X-Workbench-As-Of"] = as_of_text
        response.headers["X-Workbench-Plan-Ref"] = scope.plan_ref
        return response
    except BaseException:
        with suppress(OSError):
            download.stream.close()
        raise


def register_plan_read_routes(bp):
    bp.add_url_rule("/api/workbench/v1/plans", view_func=plan_list, methods=["GET"])
    bp.add_url_rule(
        "/api/workbench/v1/plans/<plan_ref>", endpoint="plan_detail", view_func=plan_workspace, methods=["GET"]
    )
    bp.add_url_rule("/api/workbench/v1/plans/<plan_ref>/workspace", view_func=plan_workspace, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/plans/<plan_ref>/tasks", view_func=plan_tasks, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/plans/<plan_ref>/gantt-graph", view_func=plan_gantt_graph, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/plans/<plan_ref>/capacity", view_func=plan_capacity, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/plans/<plan_ref>/baseline", view_func=plan_baseline, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/plans/<plan_ref>/export", view_func=plan_export, methods=["GET"])
