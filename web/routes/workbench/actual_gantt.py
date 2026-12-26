"""The shell owner calls register_actual_gantt_routes(bp); no write endpoints."""

from contextlib import suppress
from typing import Any, Callable, Mapping, Optional

from flask import current_app, g, send_file

from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench import messages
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
    query_success_issued_bytes,
    query_success_issued_chunks,
)
from web.read_cache import CachedValue, PrivateRequestAbort, WorkbenchReadCache, get_read_cache

from .api_responses import api_endpoint
from .read_budget import PLAN_READ_SLOTS
from .read_context import (
    fact_value,
    issue_read_facts,
    read_snapshot_time,
    rebind_read_snapshot,
)
from .request_json import BodyTexts, read_json_body, rejecter

_REJECTED = "现场甘特的筛选条件有重复或不支持的项，请刷新页面后重新选择。"
_TOO_LARGE_MESSAGE = "这次要读的现场甘特数据太多，请缩小日期范围或减少所选批次后点「刷新」。"
_BODY = BodyTexts(transport=_REJECTED, malformed=_REJECTED, incomplete=_REJECTED)


def _request(export=False):
    """The read scope travels in the POST body: a batch list can be longer than a request line allows."""
    allowed = COHORT_KEYS + ("snapshot_ref",) + (VIEW_KEYS + ("format",) if export else ())
    body = read_json_body(_BODY)
    if not keys_conform(body, (), allowed):
        rejecter(_REJECTED)()
    return body, ActualGanttScope.parse({key: body[key] for key in COHORT_KEYS if key in body})


def _read_snapshot_state(conn: Any) -> str:
    # 报工台账各表的写入由触发器推进 execution_ledger，指纹只绑实际甘特真实读取的来源修订。
    return content_text({"revisions": read_source_revisions(conn, ACTUAL_GANTT_SOURCE_KEYS)})


def _get_actual_version_gantt_bytes(
    cache: WorkbenchReadCache,
    conn: Any,
    version: int,
    *,
    logger: Any,
    expected_revisions: Optional[Mapping[str, int]],
) -> bytes:
    """槽外按 ``("actual_version_gantt_bytes", version)`` 缓存已合成正时长预约的全版静态甘特图 JSON 字节。"""
    key = ("actual_version_gantt_bytes", version)

    def load(repo: Any, _publish_binding: Callable[[Any], Any]) -> OfficialGanttGraphInputs:
        if (
            expected_revisions is not None
            and read_source_revisions(repo.conn, ACTUAL_GANTT_SOURCE_KEYS) != expected_revisions
        ):
            raise PrivateRequestAbort(WorkbenchCommandRejected("snapshot_stale", messages.STALE))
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
    body, scope = _request()
    token = body.get("snapshot_ref")
    as_of, binding = read_snapshot_time(token)
    version = resolve_plan_version(g.db, scope.plan_ref, logger=current_app.logger)
    probe_revs: Optional[Mapping[str, int]] = None
    if token is not None:
        probe_revs = read_source_revisions(g.db, ACTUAL_GANTT_SOURCE_KEYS)
        probe_state = content_text({"revisions": probe_revs})
        rebind_read_snapshot(scope.scope(), probe_state, token, binding=binding)
    use_full_graph_cache = scope.task_ref is None and not scope.batch_ids
    gantt_graph_bytes: Optional[bytes] = (
        _get_actual_version_gantt_bytes(
            get_read_cache(current_app),
            g.db,
            version,
            logger=current_app.logger,
            expected_revisions=probe_revs,
        )
        if use_full_graph_cache
        else None
    )
    reader = ActualGanttService(g.db, current_app.logger)
    snapshot = None
    with PLAN_READ_SLOTS.slot():
        with reader.read_snapshot() as gantt_scope:
            if token is not None:
                gantt_scope.plan_context.resolve(scope.plan_ref)
                state = _read_snapshot_state(g.db)
                snapshot = rebind_read_snapshot(scope.scope(), state, token, binding=binding)
            data = reader.workspace(gantt_scope, scope, include_gantt_graph=not use_full_graph_cache)
            if token is None:
                state = _read_snapshot_state(g.db)
    as_of_text = snapshot["as_of"] if snapshot is not None else as_of.isoformat(timespec="seconds")
    data = bind_axis_time(data, as_of_text)
    if gantt_graph_bytes is not None:
        chunks = encode_object_with_preencoded_field(data, "gantt_graph", gantt_graph_bytes)
        return query_success_issued_chunks(
            chunks,
            snapshot=snapshot,
            as_of_text=as_of_text,
            issue_snapshot=lambda: issue_read_facts(scope.scope(), fact_value(state), as_of=as_of_text),
            byte_limit=MAX_ACTUAL_RESPONSE_BYTES,
            too_large_message=_TOO_LARGE_MESSAGE,
        )
    return query_success_issued_bytes(
        encode_json_bytes(data),
        snapshot=snapshot,
        as_of_text=as_of_text,
        issue_snapshot=lambda: issue_read_facts(scope.scope(), fact_value(state), as_of=as_of_text),
        byte_limit=MAX_ACTUAL_RESPONSE_BYTES,
        too_large_message=_TOO_LARGE_MESSAGE,
    )


@api_endpoint
def actual_gantt_export():
    body, scope = _request(export=True)
    token = body.get("snapshot_ref")
    if not token:
        raise WorkbenchCommandRejected(
            "snapshot_required", "本页数据已过期，请点「刷新」后重新点「导出」，再点「下载 CSV」。", 400
        )
    if body.get("format") != "csv":
        raise WorkbenchCommandRejected("invalid_input", "现场实际甘特只支持导出 CSV 格式。", 400)
    _, binding = read_snapshot_time(token)
    resolve_plan_version(g.db, scope.plan_ref, logger=current_app.logger)
    probe_state = _read_snapshot_state(g.db)
    rebind_read_snapshot(scope.scope(), probe_state, token, binding=binding)
    reader = ActualGanttService(g.db, current_app.logger)
    with PLAN_READ_SLOTS.slot():
        with reader.read_snapshot() as gantt_scope:
            gantt_scope.plan_context.resolve(scope.plan_ref)
            snapshot = rebind_read_snapshot(scope.scope(), _read_snapshot_state(g.db), token, binding=binding)
            view = admit_actual_gantt_view({key: body[key] for key in VIEW_KEYS if key in body})
            data = reader.export_workspace(gantt_scope, scope)
    if view.late in ("finishLate", "unclosed"):
        data = bind_item_deviations(data, snapshot["as_of"])
    stream, rows, operations = actual_gantt_csv(
        data,
        snapshot,
        view,
        byte_limit=MAX_ACTUAL_RESPONSE_BYTES,
    )
    try:
        response = send_file(
            stream,
            mimetype="text/csv;charset=utf-8",
            as_attachment=True,
            download_name="现场实际甘特-" + snapshot["as_of"].replace(":", "") + ".csv",
            max_age=0,
        )
        response.headers["X-Workbench-Snapshot-Ref"] = snapshot["snapshot_ref"]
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
