"""Exclusive route hook. Mainline owns registration, receipt endpoint and schema."""

from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from flask import current_app, g, request

from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import (
    MAX_BYTES,
    DashboardExternalDueQuery,
    DashboardGapsQuery,
    DashboardQuery,
    is_dashboard_item_ref,
    page,
)
from core.services.workbench import messages
from core.services.workbench.dashboard.chassis import (
    BASE_SOURCE_KEYS,
    DashboardBoard,
    DashboardPlanChassis,
    build_dashboard_board,
    build_plan_chassis,
    capture_dashboard_board,
    capture_dashboard_board_from_facts,
    capture_plan_chassis_facts,
)
from core.services.workbench.dashboard.commands import WorkbenchDashboardCommandService
from core.services.workbench.dashboard.external import read_completed_unregistered_gaps_page
from core.services.workbench.dashboard.facts import DashboardFacts
from core.services.workbench.dashboard.policy import read_history
from core.services.workbench.dashboard.service import WorkbenchDashboardService
from core.services.workbench.facts.source_revisions import DASHBOARD_SOURCE_KEYS, read_source_revisions
from core.shared.refs import is_ref
from web.api_responses import (
    checked_query_response,
    deferred_envelope_tail,
    encode_json_bytes,
    json_response,
    query_envelope_tail,
    query_success_issued_bytes,
)
from web.read_cache import CachedValue, OfficialVersionDeliveryCache, PrivateRequestAbort, get_read_cache
from web.runtime_host import wall_clock

from .api_responses import api_endpoint
from .dashboard_analysis import (
    dashboard_analysis,
    dashboard_candidate_comparison,
    get_dashboard_plan_chassis,
)
from .read_budget import PLAN_READ_SLOTS
from .read_context import bind_revision_snapshot, page_integer, provisional_snapshot_ref, read_snapshot_time
from .request_json import BodyTexts, command_body, rejecter, single_value_arguments
from .write_context import admit_write_context, issue_write_context


def _arguments(detail, history):
    allowed = {"category", "status", "query", "sort", "direction", "page", "size", "source", "snapshot_ref"}
    if history:
        allowed.add("history_page")
    if not detail:
        allowed.update(("check_item_ref", "check_batch_ref"))
    single_value_arguments(allowed, message="值班台筛选条件无效，请刷新页面后重新选择。")
    numbers = {}
    for key, default in (("page", "1"), ("size", "20"), ("history_page", "1")):
        value = request.args.get(key, default)
        numbers[key] = page_integer(value)
    check_item_ref = request.args.get("check_item_ref")
    if check_item_ref is not None and not is_dashboard_item_ref(check_item_ref):
        raise WorkbenchCommandRejected("invalid_input", "值班台核对条目编号无效。", 400)
    check_batch_ref = request.args.get("check_batch_ref")
    if check_batch_ref is not None and not is_ref(check_batch_ref):
        raise WorkbenchCommandRejected("invalid_input", "值班台核对批次编号无效。", 400)
    query = DashboardQuery(
        **{
            key: value
            for key, value in request.args.items()
            if key not in ("page", "size", "snapshot_ref", "history_page", "check_item_ref", "check_batch_ref")
        },
        number=numbers["page"],
        size=numbers["size"],
    )
    token = request.args.get("snapshot_ref")
    if detail and not token:
        raise WorkbenchCommandRejected("snapshot_required", messages.STALE, 400)
    return query, token, numbers["history_page"], check_item_ref, check_batch_ref


def _history(repo, item_ref, number, size, *, total):
    """Read history in the same snapshot, after ``load_detail_item`` already verified ``item_ref``'s identity,
    and report it only after the item is known to be in scope."""
    try:
        return read_history(repo, item_ref, number, size, total=total), None
    except WorkbenchCommandRejected as exc:
        return None, exc


def _provisional_write_context(_subject_ref, actions, _guard):
    return {
        "write_token": provisional_snapshot_ref(),
        "expires_at": "1970-01-01T00:00:00",
        "capabilities": {action: True for action in actions},
        "blocked_reasons": [],
    }


def _encode_dashboard_slices(result: Mapping[str, Any], field_name: str) -> Tuple[bytes, bytes]:
    before: List[bytes] = []
    after: List[bytes] = []
    for key, value in sorted(result.items()):
        if key == field_name:
            continue
        pair = encode_json_bytes(key) + b":" + encode_json_bytes(value)
        if key < field_name:
            before.append(pair)
        else:
            after.append(pair)
    prefix = b"{" + b",".join(before) + (b"," if before else b"") + encode_json_bytes(field_name) + b":"
    suffix = (b"," + b",".join(after) if after else b"") + b"}"
    return prefix, suffix


class _ChassisMismatch(Exception):
    """Step 2 observed newer base revisions than Step 1's chassis; abort private to retry outside slot."""

    def __init__(self, actual_revs: Dict[str, int]) -> None:
        super().__init__()
        self.actual_revs = actual_revs


def _admit_dashboard_revisions(binding) -> Optional[Callable[[Mapping[str, int]], None]]:
    if binding is None:
        return None

    def admit(full_revs: Mapping[str, int]) -> None:
        if binding.revisions != full_revs:
            raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)

    return admit


def _get_dashboard_board(
    reader: WorkbenchDashboardService,
    cache,
    chassis: DashboardPlanChassis,
    probe_revs: Mapping[str, int],
    *,
    as_of,
    as_of_text: str,
    binding,
    lane,
    lane_seq,
) -> DashboardBoard:
    board_probe_key = (
        "dashboard_board",
        tuple(probe_revs[key] for key in DASHBOARD_SOURCE_KEYS),
        as_of_text,
    )
    actual_revs: Dict[str, int] = {}
    admit_binding = _admit_dashboard_revisions(binding)

    def read_actual_key(_ctx):
        actual_revs.clear()
        actual_revs.update(read_source_revisions(g.db, DASHBOARD_SOURCE_KEYS))
        return (
            "dashboard_board",
            tuple(actual_revs[key] for key in DASHBOARD_SOURCE_KEYS),
            as_of_text,
        )

    def load(_ctx, publish_binding):
        publish_binding(dict(actual_revs))
        if {key: actual_revs[key] for key in BASE_SOURCE_KEYS} != chassis.base_revisions:
            raise PrivateRequestAbort(_ChassisMismatch(dict(actual_revs)))
        return capture_dashboard_board(g.db, chassis, as_of, dict(actual_revs))

    def project(capture):
        return build_dashboard_board(capture, chassis)

    def encode(board: DashboardBoard) -> CachedValue[DashboardBoard]:
        if board.analysis_error_5xx:
            return CachedValue.wave_only(board)
        return CachedValue.structured_snapshot(board)

    return cache.get_or_compute(
        board_probe_key,
        slot_budget=PLAN_READ_SLOTS,
        open_snapshot=reader.read_snapshot,
        read_actual_key=read_actual_key,
        load=load,
        project=project,
        encode=encode,
        admit_binding=admit_binding,
        lane=lane,
        lane_seq=lane_seq,
    )


def _read_paired_board_fallback(
    reader: WorkbenchDashboardService,
    *,
    as_of,
    binding,
    lane,
    lane_seq,
) -> Tuple[DashboardPlanChassis, DashboardBoard]:
    """Bounded single-slot single-snapshot fallback when base revisions jump across both cached attempts."""
    slot_cm = PLAN_READ_SLOTS.slot(lane=lane, lane_seq=lane_seq) if lane else PLAN_READ_SLOTS.slot()
    with slot_cm:
        with reader.read_snapshot():
            revs = read_source_revisions(g.db, DASHBOARD_SOURCE_KEYS)
            if binding is not None and binding.revisions != revs:
                raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)
            base_revs = {key: revs[key] for key in BASE_SOURCE_KEYS}
            facts = capture_plan_chassis_facts(
                g.db,
                delivery_cache=OfficialVersionDeliveryCache(get_read_cache(current_app)),
            )
            capture = capture_dashboard_board_from_facts(g.db, facts, as_of, revs)
        chassis = build_plan_chassis(facts, base_revs)
        board = build_dashboard_board(capture, chassis)
    return chassis, board


def _resolve_dashboard_board(
    reader: WorkbenchDashboardService,
    as_of,
    binding,
    *,
    lane=None,
    lane_seq=None,
) -> Tuple[DashboardPlanChassis, DashboardBoard]:
    probe_revs = read_source_revisions(g.db, DASHBOARD_SOURCE_KEYS)
    if binding is not None and binding.revisions != probe_revs:
        raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)

    as_of_text = as_of.isoformat(timespec="seconds")
    cache = get_read_cache(current_app)

    # Step 1: shared version-invariant plan chassis (slot released before Step 2).
    chassis_expected: Dict[str, Any] = {"expected_revisions": binding.revisions} if binding is not None else {}
    chassis = get_dashboard_plan_chassis(
        g.db, probe_revisions=probe_revs, lane=lane, lane_seq=lane_seq, **chassis_expected
    )
    if lane and PLAN_READ_SLOTS.is_lane_superseded(lane, lane_seq):
        raise WorkbenchCommandRejected("request_superseded", "筛选条件已更新，前一次读取已取消。", 499)
    if binding is not None and {key: probe_revs[key] for key in BASE_SOURCE_KEYS} != chassis.base_revisions:
        raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)

    # Step 2: decoupled board keyed by (full source revisions, as_of_text) with request-local chassis pairing.
    board = None
    step_probe_revs: Mapping[str, int] = probe_revs
    for attempt in range(2):
        try:
            board = _get_dashboard_board(
                reader,
                cache,
                chassis,
                step_probe_revs,
                as_of=as_of,
                as_of_text=as_of_text,
                binding=binding,
                lane=lane,
                lane_seq=lane_seq,
            )
        except _ChassisMismatch as mismatch:
            if attempt == 1:
                board = None
                break
            step_probe_revs = mismatch.actual_revs
            chassis = get_dashboard_plan_chassis(
                g.db, probe_revisions=step_probe_revs, lane=lane, lane_seq=lane_seq, **chassis_expected
            )
            if lane and PLAN_READ_SLOTS.is_lane_superseded(lane, lane_seq):
                raise WorkbenchCommandRejected(
                    "request_superseded", "筛选条件已更新，前一次读取已取消。", 499
                ) from None
            continue

        if binding is not None and binding.revisions != board.revisions:
            raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)
        if board.plan_source_revisions == chassis.base_revisions:
            break
        if attempt == 0:
            chassis = get_dashboard_plan_chassis(
                g.db, probe_revisions=board.plan_source_revisions, lane=lane, lane_seq=lane_seq, **chassis_expected
            )
            if lane and PLAN_READ_SLOTS.is_lane_superseded(lane, lane_seq):
                raise WorkbenchCommandRejected("request_superseded", "筛选条件已更新，前一次读取已取消。", 499)
            if board.plan_source_revisions == chassis.base_revisions:
                break
            step_probe_revs = read_source_revisions(g.db, DASHBOARD_SOURCE_KEYS)
        else:
            board = None

    if board is None:
        chassis, board = _read_paired_board_fallback(reader, as_of=as_of, binding=binding, lane=lane, lane_seq=lane_seq)
    return chassis, board


def _paginatable_group_pages(categories: Mapping[str, Any]) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    groups: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    for cat_name, summary in categories.items():
        if cat_name == "candidate":
            continue
        if cat_name == "external":
            due_page = summary["unregistered_due_page"]
            if due_page["pages"] > 1:
                groups.append((due_page, DashboardExternalDueQuery().scope()))
            for group in summary["evaluation_gap_groups"]:
                group_page = group["page"]
                if group_page["pages"] > 1:
                    groups.append((group_page, DashboardGapsQuery("external", kind=group["kind"]).scope()))
            continue
        gap_page = summary["evaluation_gap_page"]
        if gap_page["pages"] > 1:
            groups.append((gap_page, DashboardGapsQuery(cat_name).scope()))
    return groups


def _admit_paged_detail_snapshot(query):
    token = request.args.get("snapshot_ref")
    if query.number > 1 and not token:
        raise WorkbenchCommandRejected("snapshot_required", messages.STALE, 400)
    as_of, binding = read_snapshot_time(token)
    scope = query.scope()
    if binding is not None and binding.scope != content_text(scope):
        raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)
    return token, as_of, binding, scope


def _read_list():
    # Step 0a: pure in-memory admission (zero DB, zero lane registration).
    query, token, _, check_item_ref, check_batch_ref = _arguments(False, False)
    as_of, binding = read_snapshot_time(token)
    scope = query.scope()
    if binding is not None and binding.scope != content_text(scope):
        raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)

    # Step 0b: register lane generation BEFORE opening SQLite so lock backoff cannot invert sequence order.
    lane = request.headers.get("X-Workbench-Read-Lane")
    lane_seq = PLAN_READ_SLOTS.register_lane(lane) if lane else None

    # Step 0c: demand-open request DB after lane registration, then resolve chassis and board.
    current_app.extensions["aps.ensure_request_db"]()
    reader = WorkbenchDashboardService(g.db, context_factory=_provisional_write_context)
    chassis, board = _resolve_dashboard_board(reader, as_of, binding, lane=lane, lane_seq=lane_seq)
    revisions = board.revisions

    result, page_items = reader.prepare_workspace(board, query, chassis=chassis, check_item_ref=check_item_ref)
    if check_batch_ref is not None:
        result["checked_batch"] = {
            "batch_ref": check_batch_ref,
            "in_plan": check_batch_ref in chassis.plan_batch_refs,
        }
    result["analysis"] = board.analysis
    result["analysis_error"] = board.analysis_error
    as_of_text = board.as_of_text
    group_pages = _paginatable_group_pages(result["categories"])
    if group_pages:
        placeholder = provisional_snapshot_ref()
        for page_meta, _group_scope in group_pages:
            page_meta["snapshot_ref"] = placeholder
    prefix_bytes, suffix_bytes = _encode_dashboard_slices(result, "items")
    provisional_items_bytes = encode_json_bytes(result["items"])
    if binding is not None:
        snapshot = bind_revision_snapshot(query.scope(), token, as_of=as_of_text, binding=binding, revisions=revisions)
        outer_tail = query_envelope_tail(snapshot)
        outer_deferred = None
        total = (
            len(b'{"data":') + len(prefix_bytes) + len(provisional_items_bytes) + len(suffix_bytes) + len(outer_tail)
        )
    else:
        outer_prefix, outer_suffix, outer_tail_len = deferred_envelope_tail(as_of_text)
        outer_tail = b""
        outer_deferred = (outer_prefix, outer_suffix)
        total = len(b'{"data":') + len(prefix_bytes) + len(provisional_items_bytes) + len(suffix_bytes) + outer_tail_len
    if total > MAX_BYTES:
        raise WorkbenchCommandRejected("query_too_large", "这次要读的数据超过上限，请缩小范围后重试。", 413)
    if group_pages:
        for page_meta, group_scope in group_pages:
            page_meta["snapshot_ref"] = bind_revision_snapshot(
                group_scope,
                None,
                as_of=as_of_text,
                binding=None,
                revisions=revisions,
            )["snapshot_ref"]
        prefix_bytes, suffix_bytes = _encode_dashboard_slices(result, "items")
    issued_items = [
        {
            **pub,
            "write_context": issue_write_context(raw["item_ref"], reader.item_actions(raw), raw["_guard"]),
        }
        for pub, raw in zip(result["items"], page_items)
    ]
    issued_items_bytes = encode_json_bytes(issued_items)
    if outer_deferred is not None:
        snapshot = bind_revision_snapshot(query.scope(), token, as_of=as_of_text, binding=binding, revisions=revisions)
        parts: Tuple[bytes, ...] = (
            b'{"data":',
            prefix_bytes,
            issued_items_bytes,
            suffix_bytes,
            outer_deferred[0],
            snapshot["snapshot_ref"].encode("ascii"),
            outer_deferred[1],
        )
    else:
        parts = (b'{"data":', prefix_bytes, issued_items_bytes, suffix_bytes, outer_tail)
    return checked_query_response(parts, total)


def _read_item(item_ref, *, history=False):
    query, token, history_page, _, _ = _arguments(True, history)
    as_of, binding = read_snapshot_time(token)
    reader = WorkbenchDashboardService(g.db, context_factory=_provisional_write_context)
    with PLAN_READ_SLOTS.slot():
        with reader.read_snapshot():
            DashboardFacts.precheck_binding(g.db, query.scope(), binding)
            captured = reader.load_detail_item(item_ref, as_of, query)
            records = (
                _history(
                    reader.repo,
                    item_ref,
                    history_page,
                    query.size,
                    total=captured.saved["revision"] if captured.saved else 0,
                )
                if history
                else None
            )
        item = reader.project_detail_item(captured, query)
    snapshot = {"snapshot_ref": token, "as_of": as_of.isoformat(timespec="seconds")}
    provisional_public = reader.public_item(item)
    result: Any = {"item": provisional_public, "as_of": snapshot["as_of"], "scope": query.scope()}
    if records is not None:
        result["history"], error = records
        if error is not None:
            raise error
    prefix_bytes, suffix_bytes = _encode_dashboard_slices(result, "item")
    provisional_item_bytes = encode_json_bytes(provisional_public)
    outer_tail = query_envelope_tail(snapshot)
    total = len(b'{"data":') + len(prefix_bytes) + len(provisional_item_bytes) + len(suffix_bytes) + len(outer_tail)
    if total > MAX_BYTES:
        raise WorkbenchCommandRejected("query_too_large", "这次要读的数据超过上限，请缩小范围后重试。", 413)
    issued_public = {
        **provisional_public,
        "write_context": issue_write_context(item["item_ref"], reader.item_actions(item), item["_guard"]),
    }
    parts = (b'{"data":', prefix_bytes, encode_json_bytes(issued_public), suffix_bytes, outer_tail)
    return checked_query_response(parts, total)


@api_endpoint
def dashboard_external_due():
    single_value_arguments(
        ("page", "size", "snapshot_ref"),
        message="外协到期未登记分页参数无效，请刷新页面后重新选择。",
    )
    query = DashboardExternalDueQuery(
        number=page_integer(request.args.get("page", "1")),
        size=page_integer(request.args.get("size", "20")),
    )
    token, as_of, binding, scope = _admit_paged_detail_snapshot(query)
    reader = WorkbenchDashboardService(g.db)
    _chassis, board = _resolve_dashboard_board(reader, as_of, binding)
    items, paging = page(board.external_due_items, query.number, query.size, [])
    resolved_as_of = board.as_of_text
    data = {
        "items": list(items),
        "page": {key: paging[key] for key in ("number", "size", "total", "pages")},
        "as_of": resolved_as_of,
        "scope": scope,
    }
    snapshot = (
        bind_revision_snapshot(scope, token, as_of=resolved_as_of, binding=binding, revisions=board.revisions)
        if binding is not None
        else None
    )
    return query_success_issued_bytes(
        encode_json_bytes(data),
        snapshot=snapshot,
        as_of_text=resolved_as_of,
        issue_snapshot=lambda: bind_revision_snapshot(
            scope, None, as_of=resolved_as_of, binding=None, revisions=board.revisions
        ),
        byte_limit=MAX_BYTES,
    )


@api_endpoint
def dashboard_gaps():
    single_value_arguments(
        ("category", "kind", "page", "size", "snapshot_ref"),
        message="值班台缺口分页参数无效，请刷新页面后重新选择。",
    )
    query = DashboardGapsQuery(
        category=request.args.get("category", ""),
        kind=request.args.get("kind"),
        number=page_integer(request.args.get("page", "1")),
        size=page_integer(request.args.get("size", "20")),
    )
    token, as_of, binding, scope = _admit_paged_detail_snapshot(query)
    reader = WorkbenchDashboardService(g.db)
    if query.category == "external" and query.kind == "completed_unregistered":
        with PLAN_READ_SLOTS.slot():
            with reader.read_snapshot():
                revisions = DashboardFacts.precheck_binding(g.db, scope, binding)
                items, paging = read_completed_unregistered_gaps_page(g.db, query.number, query.size)
        resolved_as_of = as_of.isoformat(timespec="seconds")
    else:
        _chassis, board = _resolve_dashboard_board(reader, as_of, binding)
        gap_key = "external:receipt_source_gap" if query.category == "external" else query.category
        sliced, raw_page = page(board.category_gaps[gap_key], query.number, query.size, [])
        items = list(sliced)
        paging = {key: raw_page[key] for key in ("number", "size", "total", "pages")}
        revisions = board.revisions
        resolved_as_of = board.as_of_text
    data = {
        "category": query.category,
        "kind": query.kind,
        "items": items,
        "page": paging,
        "as_of": resolved_as_of,
        "scope": scope,
    }
    snapshot = (
        bind_revision_snapshot(scope, token, as_of=resolved_as_of, binding=binding, revisions=revisions)
        if binding is not None
        else None
    )
    return query_success_issued_bytes(
        encode_json_bytes(data),
        snapshot=snapshot,
        as_of_text=resolved_as_of,
        issue_snapshot=lambda: bind_revision_snapshot(
            scope, None, as_of=resolved_as_of, binding=None, revisions=revisions
        ),
        byte_limit=MAX_BYTES,
    )


@api_endpoint
def dashboard_list():
    return _read_list()


@api_endpoint
def dashboard_detail(item_ref):
    return _read_item(item_ref)


@api_endpoint
def dashboard_history(item_ref):
    return _read_item(item_ref, history=True)


_UNREADABLE = "提交的内容格式不正确，请刷新页面后重新填写。"
_COMMAND = BodyTexts(
    transport=_UNREADABLE,
    malformed=_UNREADABLE,
    incomplete="提交的内容不完整或有无效项，请刷新页面后重新填写。",
)


def _command(item_ref, action):
    body = command_body(_COMMAND, stale="本页数据已过期，请刷新页面后重新填写。")
    if type(body["input"]) is not dict:
        rejecter(_COMMAND.incomplete)()
    service = WorkbenchDashboardCommandService(g.db, clock=wall_clock(current_app))
    result = service.execute(
        action,
        item_ref,
        body["input"],
        request_key=body["request_key"],
        admission=PLAN_READ_SLOTS.slot,
        admit_context=lambda subject, verb: admit_write_context(body["write_token"], subject, verb),
    )
    return json_response(result)


@api_endpoint
def dashboard_transition(item_ref):
    return _command(item_ref, "transition")


@api_endpoint
def dashboard_reopen(item_ref):
    return _command(item_ref, "reopen")


def register_dashboard_routes(bp):
    root = "/api/workbench/v1/dashboard"
    for path, function, method in (
        ("", dashboard_list, "GET"),
        ("/external/unregistered-due", dashboard_external_due, "GET"),
        ("/gaps", dashboard_gaps, "GET"),
        ("/items/<item_ref>", dashboard_detail, "GET"),
        ("/analysis", dashboard_analysis, "GET"),
        ("/candidates/<candidate_ref>/comparison", dashboard_candidate_comparison, "GET"),
        ("/items/<item_ref>/history", dashboard_history, "GET"),
        ("/items/<item_ref>/transition", dashboard_transition, "POST"),
        ("/items/<item_ref>/reopen", dashboard_reopen, "POST"),
    ):
        bp.add_url_rule(root + path, view_func=function, methods=[method])
