"""Process read/preview endpoints; no stage mutation or legacy form dispatch."""

import re
from contextlib import contextmanager
from dataclasses import replace
from typing import Iterator, NamedTuple, Optional

from flask import current_app, g, request

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_identity import WorkbenchEntityIdentity
from core.models.workbench_process_commands import normalize_process_input
from core.models.workbench_process_table_query import DUPLICATE_QUERY_MESSAGE, ProcessTablePageRequest
from core.services.workbench import messages
from core.services.workbench.process.mutations import WorkbenchProcessMutationService
from core.services.workbench.process.queries import WorkbenchProcessQueryService
from core.services.workbench.process.route_plan import route_review, route_ticket
from core.services.workbench.process.scope import ProcessFactScope, check_part_ref
from core.shared.strict_json import load_strict_json
from web.api_responses import query_success
from web.public_token_registry import preview_digest

from .api_responses import api_endpoint, worded_read_endpoint
from .process_action_context import STAGE_PREVIEW_SCOPE
from .process_json import read_process_json
from .request_json import rejecter, single_value_arguments
from .request_params import current_snapshot_time, parse_source_stamp
from .resource_action_context import extract_expected_revision
from .write_context import retain_preview


class PartRead(NamedTuple):
    scope: ProcessFactScope
    # The closure's fingerprint; ``""`` for an unbound read that asked for none (``need_state=False``).
    state: str
    identity: WorkbenchEntityIdentity


@contextmanager
def part_read(ref, *, expected_stamp: Optional[str] = None, need_state: bool = True) -> Iterator[PartRead]:
    """One read snapshot of part ``ref``'s closure.

    When ``expected_stamp`` is supplied, the closure's fingerprint is compared before the part is resolved: a part
    deleted since that read reads an empty closure, so the read is stale rather than missing. Only an unstamped read
    of an absent part is ``entity_not_found``."""
    check_part_ref(ref)
    reader = WorkbenchProcessQueryService(g.db, current_app.logger, part_ref=ref)
    with reader.read_snapshot() as scope:
        state = "" if expected_stamp is None and not need_state else scope.state_fingerprint()
        if expected_stamp is not None and state != expected_stamp:
            raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)
        yield PartRead(scope, state, scope.identity_of(ref))


def _list_query():
    allowed = {"query", "stage", "page", "size", "sort", "direction", "column_filters"}
    single_value_arguments(
        allowed, message="工艺列表的筛选条件有重复或不支持的项，当前筛选没有变化。请刷新页面后重新选择。"
    )
    values = {}
    for key, default in (("page", "1"), ("size", "20")):
        text = request.args.get(key, default)
        if re.fullmatch(r"[1-9][0-9]{0,6}", text) is None:
            raise WorkbenchCommandRejected(
                "invalid_input", "页码或每页条数填写不对，列表没有变化。请回到第 1 页重新查询。", 400
            )
        values[key] = int(text)
    # Both HTTP spellings stay accepted: sort=<column>&direction=<asc|desc>, or a JSON list of sort keys.
    unreadable = rejecter("排序或筛选内容读不出来，当前筛选没有变化。请点「清除筛选」后重新选择。")
    duplicate = rejecter(DUPLICATE_QUERY_MESSAGE)
    ordering = request.args.get("sort", "business_code")
    sort = (
        load_strict_json(ordering, on_malformed=unreadable, on_duplicate=duplicate)
        if ordering.lstrip().startswith("[")
        else ordering
    )
    filters = load_strict_json(
        request.args.get("column_filters", "{}"), on_malformed=unreadable, on_duplicate=duplicate
    )
    return ProcessTablePageRequest(
        query=request.args.get("query", ""),
        stage=request.args.get("stage") or None,
        number=values["page"],
        size=values["size"],
        sort=sort,
        direction=request.args.get("direction", "asc"),
        column_filters=filters,
    )


@api_endpoint
def process_list():
    query = _list_query()
    as_of = current_snapshot_time()
    reader = WorkbenchProcessQueryService(g.db, current_app.logger)
    with reader.read_snapshot() as scope:
        data = scope.page(query)
        if query.number > data["page"]["pages"]:
            data = scope.page(replace(query, number=data["page"]["pages"]))
    return query_success(data, as_of)


@api_endpoint
def process_detail(ref):
    single_value_arguments((), message="详情的查询条件不对，详情没有打开。请刷新页面后重新点开这一行。")
    as_of = current_snapshot_time()
    with part_read(ref) as read:
        data = read.scope.resolved_detail()
        data["revision"] = read.identity.revision
        data["capabilities"] = {
            "process.route_confirm": True,
            "process.source_confirm": True,
            "process.groups_confirm": True,
            "process.hours_confirm": data["workflow"]["source"]["state"] == "confirmed",
        }
        data["blocked_reasons"] = []
        stamp = read.state
    return query_success(data, as_of, source_stamp=stamp)


@worded_read_endpoint(
    "工艺预检没有完成，路线没有保存，模板也没有改动。请刷新重试；仍不行请联系维护人员，并告知下方编号。"
)
def process_route_preview(ref):
    """A body that names ``source_stamp`` or ``expected_part_revision`` previews against that detail state;
    a body without either binds none. A confirmable plan is retained in ``PreviewRegistry``."""
    raw_body = read_process_json("路线预检", 1024 * 1024)
    body = dict(raw_body)
    expected_stamp = None
    if "source_stamp" in body:
        raw_stamp = body.pop("source_stamp")
        if raw_stamp is None:
            raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)
        expected_stamp = parse_source_stamp(
            raw_stamp,
            missing_message="路线预检缺少当前零件版本，请刷新页面后重试。",
        )
    expected_part_revision = None
    if "expected_part_revision" in body:
        expected_part_revision, body = extract_expected_revision(
            body,
            "expected_part_revision",
            message="路线预检的零件版本格式不正确，请刷新页面后重试。",
        )
    check_part_ref(ref)
    as_of = current_snapshot_time()
    domain = WorkbenchProcessMutationService(g.db)
    normalized = normalize_process_input("route_confirm", {"route": body})
    with part_read(ref, expected_stamp=expected_stamp, need_state=False) as read:
        if expected_part_revision is not None and read.identity.revision != expected_part_revision:
            raise WorkbenchCommandRejected("stale_write", messages.STALE)
        plan = domain.prepare_review("route_confirm", normalized, read.identity, read.scope).changes
        data = route_review(ref, plan)
        preview_ref = None
        if plan.can_confirm:
            digest = preview_digest(route_ticket(read.scope, plan, normalized["route"]))
            preview_ref = retain_preview(
                STAGE_PREVIEW_SCOPE,
                target_identity=("part", ref, read.identity.revision),
                normalized_input={"action": "route_confirm", "ref": ref, "route": normalized["route"]},
                preview_output_digest=digest,
            )
        data.update(
            preview_ref=preview_ref,
            capabilities={"process.route_confirm": bool(plan.can_confirm)},
            blocked_reasons=[],
        )
    return query_success(data, as_of)


def register_process_read_routes(bp):
    bp.add_url_rule("/api/workbench/v1/entities/part", view_func=process_list, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/entities/part/<ref>", view_func=process_detail, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/process/<ref>/route-preview", view_func=process_route_preview, methods=["POST"])
