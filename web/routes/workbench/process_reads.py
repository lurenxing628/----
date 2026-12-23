"""Process read/preview endpoints; no stage mutation or legacy form dispatch."""

import re
from contextlib import contextmanager
from typing import Any, Dict, Iterator, NamedTuple, Optional

from flask import current_app, g, request

from core.models.content import content_text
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

from .api_responses import api_endpoint, worded_read_endpoint
from .process_json import read_process_json
from .read_context import (
    ReadBinding,
    bind_read_snapshot,
    current_snapshot_time,
    read_snapshot_time,
    rebind_read_snapshot,
    resolve_read_snapshot,
    unbound_snapshot,
)
from .request_json import rejecter, single_value_arguments
from .write_context import issue_write_context


def part_read_scope(ref):
    """The read scope of part ``ref``'s detail; its previews are bound to a read of this scope."""
    return {"kind": "part", "entity_ref": ref}


def admit_part_read(ref, token, *, bound) -> Optional[ReadBinding]:
    """Admit a read of part ``ref`` before anything is read: the path must name a part ref, and a ``bound`` read's
    ``token`` (``None`` included) a live read of this part's detail, else the request is stale. An unbound read
    admits ``None``."""
    check_part_ref(ref)
    if not bound:
        return None
    binding = resolve_read_snapshot(token)
    if binding.scope != content_text(part_read_scope(ref)):
        raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)
    return binding


class PartRead(NamedTuple):
    scope: ProcessFactScope
    # The closure's fingerprint; ``""`` for an unbound read that asked for none (``need_state=False``).
    state: str
    identity: WorkbenchEntityIdentity
    # The admitted read rebound to the current closure; ``None`` for an unbound read.
    snapshot: Optional[Dict[str, Any]]


@contextmanager
def part_read(ref, token, binding: Optional[ReadBinding], *, need_state: bool = True) -> Iterator[PartRead]:
    """One read snapshot of part ``ref``'s closure, admitted by ``admit_part_read``.

    A bound read compares the closure's fingerprint before the part is resolved: a part deleted since that read
    reads an empty closure, so the read is stale rather than missing. Only an unbound read of an absent part is
    ``entity_not_found``. An unbound read that issues nothing bound to the fingerprint passes ``need_state=False``
    and computes none."""
    reader = WorkbenchProcessQueryService(g.db, current_app.logger, part_ref=ref)
    with reader.read_snapshot() as scope:
        state = "" if binding is None and not need_state else scope.state_fingerprint()
        snapshot = (
            None if binding is None else rebind_read_snapshot(part_read_scope(ref), state, token, binding=binding)
        )
        yield PartRead(scope, state, scope.identity_of(ref), snapshot)


def _list_query():
    allowed = {"query", "stage", "page", "size", "sort", "direction", "snapshot_ref", "column_filters"}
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
    token = request.args.get("snapshot_ref")
    as_of, binding = read_snapshot_time(token)
    reader = WorkbenchProcessQueryService(g.db, current_app.logger)
    with reader.read_snapshot() as scope:
        state = scope.state_fingerprint()
        if token is not None:
            snapshot = rebind_read_snapshot(query.scope(), state, token, binding=binding)
        data = scope.page(query)
        if query.number > data["page"]["pages"]:
            raise WorkbenchCommandRejected("snapshot_stale", "翻页位置已失效，请回到第 1 页重新查询。")
        if token is None:
            snapshot = bind_read_snapshot(query.scope(), state, as_of=as_of)
        data["create_context"] = issue_write_context("process:create", ["process.create"], state)
    return query_success(data, snapshot)


@api_endpoint
def process_detail(ref):
    single_value_arguments({"snapshot_ref"}, message="详情的查询条件不对，详情没有打开。请刷新页面后重新点开这一行。")
    token = request.args.get("snapshot_ref")
    binding = admit_part_read(ref, token, bound=token is not None)
    with part_read(ref, token, binding) as read:
        # A bound read keeps its snapshot and as_of; only a fresh read takes the clock and issues one.
        snapshot = (
            read.snapshot
            if binding is not None
            else bind_read_snapshot(part_read_scope(ref), read.state, as_of=current_snapshot_time())
        )
        data = read.scope.resolved_detail()
        if data["workflow"]["source"]["state"] == "confirmed":
            data["write_context"] = issue_write_context(ref, ["process.hours_confirm"], read.state)
    return query_success(data, snapshot)


@worded_read_endpoint(
    "工艺预检没有完成，路线没有保存，模板也没有改动。请刷新重试；仍不行请联系维护人员，并告知下方编号。"
)
def process_route_preview(ref):
    """A body that names ``snapshot_ref`` previews against that detail read, a ``null`` one included (always
    stale); a body without the key, such as sample injection's preview of a part it just created, binds none.

    The route is planned as its confirmation will plan it, and a confirmable plan's ticket binds ``route_ticket``."""
    body = read_process_json("路线预检", 1024 * 1024)
    bound = "snapshot_ref" in body
    token = body.pop("snapshot_ref") if bound else None
    binding = admit_part_read(ref, token, bound=bound)
    as_of = current_snapshot_time()
    domain = WorkbenchProcessMutationService(g.db)
    normalized = normalize_process_input("route_confirm", {"route": body})
    # The preview's ticket binds its own fingerprint (``route_ticket``), so an unbound preview needs no read state.
    with part_read(ref, token, binding, need_state=False) as read:
        plan = domain.prepare_review("route_confirm", normalized, read.identity, read.scope).changes
        data = route_review(ref, plan)
        if plan.can_confirm:
            data["write_context"] = issue_write_context(
                ref,
                ["process.route_confirm"],
                route_ticket(read.scope, plan, normalized["route"]),
                admitted_payload=normalized["route"],
            )
    return query_success(data, unbound_snapshot(as_of))


def register_process_read_routes(bp):
    bp.add_url_rule("/api/workbench/v1/entities/part", view_func=process_list, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/entities/part/<ref>", view_func=process_detail, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/process/<ref>/route-preview", view_func=process_route_preview, methods=["POST"])
