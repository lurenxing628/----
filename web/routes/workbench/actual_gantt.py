"""The shell owner calls register_actual_gantt_routes(bp); no write endpoints."""

from contextlib import suppress
from typing import Any, Optional

from flask import current_app, g, send_file

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.execution.actual_gantt import (
    MAX_ACTUAL_RESPONSE_BYTES,
    ActualGanttService,
    bind_axis_time,
    bind_item_deviations,
)
from core.services.workbench.execution.actual_gantt_export import actual_gantt_csv
from core.services.workbench.execution.actual_gantt_scope import (
    COHORT_KEYS,
    VIEW_KEYS,
    ActualGanttScope,
    admit_actual_gantt_view,
)
from core.services.workbench.facts.source_revisions import ACTUAL_GANTT_SOURCE_KEYS, read_source_revisions
from core.services.workbench.plan.queries import (
    OfficialGanttGraphInputs,
    open_window_seed_snapshot,
    read_official_gantt_graph_inputs,
    resolve_plan_version,
)
from core.shared.key_sets import keys_conform
from web.api_responses import (
    encode_json_bytes,
    encode_object_with_preencoded_field,
    query_success_bytes,
    query_success_chunks,
)
from web.read_cache import CachedValue, WorkbenchReadCache, get_read_cache

from .api_responses import api_endpoint
from .read_budget import PLAN_READ_SLOTS
from .request_json import BodyTexts, read_json_body, rejecter
from .request_params import (
    current_snapshot_time,
    format_source_stamp,
    parse_as_of,
    parse_source_stamp,
    verify_source_stamp,
)

_REJECTED = "现场甘特的筛选条件有重复或不支持的项，请刷新页面后重新选择。"
_TOO_LARGE_MESSAGE = "这次要读的现场甘特数据太多，请缩小日期范围或减少所选批次后点「刷新」。"
_BODY = BodyTexts(transport=_REJECTED, malformed=_REJECTED, incomplete=_REJECTED)


def _request(export=False):
    """The read scope travels in the POST body: a batch list can be longer than a request line allows."""
    allowed = COHORT_KEYS + (VIEW_KEYS + ("format", "as_of", "source_stamp") if export else ())
    body = read_json_body(_BODY)
    if not keys_conform(body, (), allowed):
        rejecter(_REJECTED)()
    return body, ActualGanttScope.parse({key: body[key] for key in COHORT_KEYS if key in body})


def _get_actual_version_gantt_bytes(
    cache: WorkbenchReadCache,
    conn: Any,
    version: int,
    *,
    logger: Any,
) -> bytes:
    """槽外按 ``("actual_version_gantt_bytes", version)`` 缓存已合成正时长预约的全版静态甘特图 JSON 字节。"""
    key = ("actual_version_gantt_bytes", version)

    def load(repo: Any) -> OfficialGanttGraphInputs:
        return read_official_gantt_graph_inputs(repo, version, include_reservations=True)

    return cache.get_or_compute(
        key,
        slot_budget=PLAN_READ_SLOTS,
        open_snapshot=lambda: open_window_seed_snapshot(conn, logger=logger),
        read_actual_key=lambda _repo: key,
        load=load,
        project=lambda inputs: inputs.project(),
        encode=lambda graph: CachedValue.encoded_bytes(encode_json_bytes(graph)),
    )


@api_endpoint
def actual_gantt_workspace():
    _body, scope = _request()
    as_of_text = current_snapshot_time().isoformat(timespec="seconds")
    version = resolve_plan_version(g.db, scope.plan_ref, logger=current_app.logger)
    use_full_graph_cache = scope.task_ref is None and not scope.batch_ids
    gantt_graph_bytes: Optional[bytes] = (
        _get_actual_version_gantt_bytes(
            get_read_cache(current_app),
            g.db,
            version,
            logger=current_app.logger,
        )
        if use_full_graph_cache
        else None
    )
    reader = ActualGanttService(g.db, current_app.logger)
    with PLAN_READ_SLOTS.slot():
        with reader.read_snapshot() as gantt_scope:
            data, plan_end_us_by_ref = reader.workspace(
                gantt_scope, scope, include_gantt_graph=not use_full_graph_cache
            )
            source_stamp = format_source_stamp(
                read_source_revisions(g.db, ACTUAL_GANTT_SOURCE_KEYS), ACTUAL_GANTT_SOURCE_KEYS
            )
    data = bind_axis_time(data, as_of_text, plan_end_us_by_ref=plan_end_us_by_ref)
    if gantt_graph_bytes is not None:
        chunks = encode_object_with_preencoded_field(data, "gantt_graph", gantt_graph_bytes)
        return query_success_chunks(
            chunks,
            as_of_text,
            source_stamp=source_stamp,
            byte_limit=MAX_ACTUAL_RESPONSE_BYTES,
            too_large_message=_TOO_LARGE_MESSAGE,
        )
    return query_success_bytes(
        encode_json_bytes(data),
        as_of_text,
        source_stamp=source_stamp,
        byte_limit=MAX_ACTUAL_RESPONSE_BYTES,
        too_large_message=_TOO_LARGE_MESSAGE,
    )


@api_endpoint
def actual_gantt_export():
    body, scope = _request(export=True)
    if body.get("format") != "csv":
        raise WorkbenchCommandRejected("invalid_input", "现场实际甘特只支持导出 CSV 格式。", 400)
    _, as_of_text = parse_as_of(body.get("as_of"))
    provided_stamp = parse_source_stamp(
        body.get("source_stamp"),
        missing_message="本页数据已过期，请点「刷新」后重新点「导出」，再点「下载 CSV」。",
    )
    resolve_plan_version(g.db, scope.plan_ref, logger=current_app.logger)
    verify_source_stamp(read_source_revisions(g.db, ACTUAL_GANTT_SOURCE_KEYS), ACTUAL_GANTT_SOURCE_KEYS, provided_stamp)
    reader = ActualGanttService(g.db, current_app.logger)
    with PLAN_READ_SLOTS.slot():
        with reader.read_snapshot() as gantt_scope:
            gantt_scope.plan_context.resolve(scope.plan_ref)
            verify_source_stamp(
                read_source_revisions(g.db, ACTUAL_GANTT_SOURCE_KEYS), ACTUAL_GANTT_SOURCE_KEYS, provided_stamp
            )
            view = admit_actual_gantt_view({key: body[key] for key in VIEW_KEYS if key in body})
            need_deviations = view.late in ("finishLate", "unclosed")
            data, plan_end_us_by_ref = reader.export_workspace(gantt_scope, scope, include_plan_ends=need_deviations)
    if plan_end_us_by_ref is not None:
        bind_item_deviations(data, as_of_text, plan_end_us_by_ref=plan_end_us_by_ref)
    stream, rows, operations = actual_gantt_csv(
        data,
        as_of_text,
        view,
        byte_limit=MAX_ACTUAL_RESPONSE_BYTES,
    )
    try:
        response = send_file(
            stream,
            mimetype="text/csv;charset=utf-8",
            as_attachment=True,
            download_name="现场实际甘特-" + as_of_text.replace(":", "") + ".csv",
            max_age=0,
        )
        response.headers["X-Workbench-As-Of"] = as_of_text
        response.headers["X-Workbench-Row-Count"] = str(rows)
        response.headers["X-Workbench-Operation-Count"] = str(operations)
        return response
    except BaseException:
        with suppress(OSError):
            stream.close()
        raise


def register_actual_gantt_routes(bp):
    bp.add_url_rule("/api/workbench/v1/actual-gantt", view_func=actual_gantt_workspace, methods=["POST"])
    bp.add_url_rule("/api/workbench/v1/actual-gantt/export", view_func=actual_gantt_export, methods=["POST"])
