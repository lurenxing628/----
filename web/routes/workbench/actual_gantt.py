"""The shell owner calls register_actual_gantt_routes(bp); no write endpoints."""

from io import BytesIO

from flask import current_app, g, send_file

from core.models.content import content_text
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
from core.services.workbench.plan.queries import resolve_plan_versions
from core.shared.key_sets import keys_conform
from web.api_responses import encode_json_bytes, query_success_issued_bytes
from web.read_cache import get_read_cache

from .api_responses import api_endpoint
from .read_budget import PLAN_READ_SLOTS
from .read_context import (
    fact_value,
    issue_read_facts,
    read_snapshot_time,
    rebind_read_snapshot,
)
from .request_json import BodyTexts, read_json_body, rejecter
from .version_graph_cache import get_official_version_graph, peek_official_version_graph

_REJECTED = "现场甘特的筛选条件有重复或不支持的项，当前筛选没有变化。请刷新页面后重新选择。"
_TOO_LARGE_MESSAGE = (
    "这次要读的现场甘特数据太多，系统没有给出不完整结果。请缩小日期范围或减少所选批次后点「刷新」。"
)
_BODY = BodyTexts(transport=_REJECTED, malformed=_REJECTED, incomplete=_REJECTED)


def _request(export=False):
    """The read scope travels in the POST body: a batch list can be longer than a request line allows."""
    allowed = COHORT_KEYS + ("snapshot_ref",) + (VIEW_KEYS + ("format",) if export else ())
    body = read_json_body(_BODY)
    if not keys_conform(body, (), allowed):
        rejecter(_REJECTED)()
    return body, ActualGanttScope.parse({key: body[key] for key in COHORT_KEYS if key in body})


@api_endpoint
def actual_gantt_workspace():
    body, scope = _request()
    token = body.get("snapshot_ref")
    as_of, binding = read_snapshot_time(token)
    version, _ = resolve_plan_versions(g.db, scope.plan_ref, logger=current_app.logger)
    if token is not None:
        probe_state = content_text({"revisions": read_source_revisions(g.db, ACTUAL_GANTT_SOURCE_KEYS)})
        rebind_read_snapshot(scope.scope(), probe_state, token, binding=binding)
    artifact = get_official_version_graph(
        get_read_cache(current_app),
        g.db,
        version,
        slot_budget=PLAN_READ_SLOTS,
        logger=current_app.logger,
    )
    reader = ActualGanttService(g.db, current_app.logger)
    snapshot = None
    with PLAN_READ_SLOTS.slot():
        with reader.read_snapshot(version_graphs={version: artifact}) as gantt_scope:
            if token is not None:
                gantt_scope.plan_context.resolve(scope.plan_ref)
                snapshot = rebind_read_snapshot(
                    scope.scope(), reader.snapshot_state(gantt_scope), token, binding=binding
                )
            data, state = reader.workspace(gantt_scope, scope, artifact=artifact)
    as_of_text = snapshot["as_of"] if snapshot is not None else as_of.isoformat(timespec="seconds")
    data = bind_axis_time(data, as_of_text)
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
    if not token or body.get("format") != "csv":
        raise WorkbenchCommandRejected("invalid_input", "数据已更新，没有开始下载。请点「刷新」后重新点「导出」，再点「下载 CSV」。", 400)
    _, binding = read_snapshot_time(token)
    version, _ = resolve_plan_versions(g.db, scope.plan_ref, logger=current_app.logger)
    probe_state = content_text({"revisions": read_source_revisions(g.db, ACTUAL_GANTT_SOURCE_KEYS)})
    rebind_read_snapshot(scope.scope(), probe_state, token, binding=binding)
    artifact = peek_official_version_graph(get_read_cache(current_app), version)
    version_graphs = {version: artifact} if artifact is not None else None
    reader = ActualGanttService(g.db, current_app.logger)
    with PLAN_READ_SLOTS.slot():
        with reader.read_snapshot(version_graphs=version_graphs) as gantt_scope:
            gantt_scope.plan_context.resolve(scope.plan_ref)
            snapshot = rebind_read_snapshot(
                scope.scope(), reader.snapshot_state(gantt_scope), token, binding=binding
            )
            view = admit_actual_gantt_view({key: body[key] for key in VIEW_KEYS if key in body})
            data, _ = reader.export_workspace(gantt_scope, scope)
    if view.late in ("finishLate", "unclosed"):
        data = bind_item_deviations(data, snapshot["as_of"])
    content, rows, operations = actual_gantt_csv(
        data,
        snapshot,
        view,
        byte_limit=MAX_ACTUAL_RESPONSE_BYTES,
    )
    response = send_file(BytesIO(content), mimetype="text/csv;charset=utf-8", as_attachment=True,
                         download_name="现场实际甘特-" + snapshot["as_of"].replace(":", "") + ".csv", max_age=0)
    response.headers["X-Workbench-Snapshot-Ref"] = snapshot["snapshot_ref"]
    response.headers["X-Workbench-Row-Count"] = str(rows)
    response.headers["X-Workbench-Operation-Count"] = str(operations)
    return response


def register_actual_gantt_routes(bp):
    bp.add_url_rule("/api/workbench/v1/actual-gantt", view_func=actual_gantt_workspace, methods=["POST"])
    bp.add_url_rule("/api/workbench/v1/actual-gantt/export", view_func=actual_gantt_export, methods=["POST"])
