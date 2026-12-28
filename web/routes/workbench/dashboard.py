"""Exclusive route hook. Mainline owns registration, receipt endpoint and schema."""

from datetime import datetime
from typing import Any, Dict, Mapping, Optional, Tuple

from flask import current_app, g, request

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import (
    MAX_BYTES,
    DashboardExternalDueQuery,
    DashboardGapsQuery,
    DashboardQuery,
    is_dashboard_item_ref,
    page,
)
from core.services.workbench.dashboard.chassis import (
    DashboardBoard,
    DashboardBoardRawSnapshot,
    DashboardPlanChassis,
    build_plan_chassis,
    capture_dashboard_board_raw,
    capture_dashboard_board_raw_from_facts,
    capture_plan_chassis_facts,
    project_dashboard_board,
)
from core.services.workbench.dashboard.commands import WorkbenchDashboardCommandService
from core.services.workbench.dashboard.external import read_completed_unregistered_gaps_page
from core.services.workbench.dashboard.policy import read_history
from core.services.workbench.dashboard.service import WorkbenchDashboardService
from core.services.workbench.facts.source_revisions import (
    DASHBOARD_ANALYSIS_SOURCE_KEYS,
    DASHBOARD_SOURCE_KEYS,
    read_source_revisions,
)
from core.shared.refs import is_ref
from web.api_responses import (
    encode_json_bytes,
    json_response,
    query_success_bytes,
)
from web.read_cache import CachedValue, OfficialVersionDeliveryCache, get_read_cache
from web.runtime_host import wall_clock

from .api_responses import api_endpoint
from .dashboard_analysis import (
    dashboard_analysis,
    dashboard_candidate_comparison,
    get_dashboard_plan_chassis,
)
from .read_budget import PLAN_READ_SLOTS
from .request_json import BodyTexts, command_body, rejecter, single_value_arguments
from .request_params import current_snapshot_time, page_integer


def _arguments(detail: bool, history: bool):
    allowed = {"category", "status", "query", "sort", "direction", "page", "size", "source"}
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
            if key not in ("page", "size", "history_page", "check_item_ref", "check_batch_ref")
        },
        number=numbers["page"],
        size=numbers["size"],
    )
    return query, numbers["history_page"], check_item_ref, check_batch_ref


def _history(repo, item_ref, number, size, *, total):
    """Read history in the same snapshot, after ``load_detail_item`` already verified ``item_ref``'s identity,
    and report it only after the item is known to be in scope."""
    try:
        return read_history(repo, item_ref, number, size, total=total), None
    except WorkbenchCommandRejected as exc:
        return None, exc


def _get_dashboard_board_raw(
    reader: WorkbenchDashboardService,
    cache,
    chassis: DashboardPlanChassis,
    probe_revs: Mapping[str, int],
    *,
    material_day: str,
) -> Optional[DashboardBoardRawSnapshot]:
    board_probe_key = (
        "dashboard_board_raw",
        tuple(probe_revs[key] for key in DASHBOARD_SOURCE_KEYS),
        material_day,
    )
    actual_revs: Dict[str, int] = {}

    def read_actual_key(_ctx):
        actual_revs.clear()
        actual_revs.update(read_source_revisions(g.db, DASHBOARD_SOURCE_KEYS))
        return (
            "dashboard_board_raw",
            tuple(actual_revs[key] for key in DASHBOARD_SOURCE_KEYS),
            material_day,
        )

    def load(_ctx) -> Optional[DashboardBoardRawSnapshot]:
        if {key: actual_revs[key] for key in DASHBOARD_ANALYSIS_SOURCE_KEYS} != chassis.base_revisions:
            return None
        return capture_dashboard_board_raw(g.db, chassis, material_day)

    def project(raw: Optional[DashboardBoardRawSnapshot]) -> Optional[DashboardBoardRawSnapshot]:
        return raw

    def encode(raw: Optional[DashboardBoardRawSnapshot]) -> CachedValue[Optional[DashboardBoardRawSnapshot]]:
        if raw is None:
            return CachedValue.wave_only(None)
        return CachedValue.structured_snapshot(raw)

    return cache.get_or_compute(
        board_probe_key,
        slot_budget=PLAN_READ_SLOTS,
        open_snapshot=reader.read_snapshot,
        read_actual_key=read_actual_key,
        load=load,
        project=project,
        encode=encode,
    )


def _read_paired_board_fallback(
    reader: WorkbenchDashboardService,
    *,
    material_day: str,
) -> Tuple[DashboardPlanChassis, DashboardBoardRawSnapshot]:
    """Bounded single-slot single-snapshot fallback when base revisions jump across both cached attempts."""
    with PLAN_READ_SLOTS.slot():
        with reader.read_snapshot():
            base_revs = read_source_revisions(g.db, DASHBOARD_ANALYSIS_SOURCE_KEYS)
            facts = capture_plan_chassis_facts(
                g.db,
                delivery_cache=OfficialVersionDeliveryCache(get_read_cache(current_app)),
            )
            raw = capture_dashboard_board_raw_from_facts(g.db, facts, material_day, base_revs)
        chassis = build_plan_chassis(facts, base_revs)
    return chassis, raw


def _resolve_dashboard_board(
    reader: WorkbenchDashboardService,
    as_of: datetime,
) -> Tuple[DashboardPlanChassis, DashboardBoard]:
    probe_revs = read_source_revisions(g.db, DASHBOARD_SOURCE_KEYS)
    material_day = as_of.date().isoformat()
    cache = get_read_cache(current_app)

    # Step 1: shared version-invariant plan chassis (slot released before Step 2).
    chassis = get_dashboard_plan_chassis(g.db, probe_revisions=probe_revs)

    # Step 2: L1 date-granularity raw board snapshot keyed by (full source revisions, material_day).
    raw: Optional[DashboardBoardRawSnapshot] = None
    step_probe_revs: Mapping[str, int] = probe_revs
    for attempt in range(2):
        raw = _get_dashboard_board_raw(reader, cache, chassis, step_probe_revs, material_day=material_day)
        if raw is None:
            if attempt == 1:
                break
            step_probe_revs = read_source_revisions(g.db, DASHBOARD_SOURCE_KEYS)
            chassis = get_dashboard_plan_chassis(g.db, probe_revisions=step_probe_revs)
            continue
        if raw.plan_source_revisions == chassis.base_revisions:
            break
        if attempt == 0:
            chassis = get_dashboard_plan_chassis(g.db, probe_revisions=raw.plan_source_revisions)
            if raw.plan_source_revisions == chassis.base_revisions:
                break
            step_probe_revs = read_source_revisions(g.db, DASHBOARD_SOURCE_KEYS)
        else:
            raw = None

    if raw is None:
        chassis, raw = _read_paired_board_fallback(reader, material_day=material_day)

    # Step 3: pure in-memory L2 per-second projection outside read slots.
    return chassis, project_dashboard_board(raw, chassis, as_of)


def _read_list():
    query, _, check_item_ref, check_batch_ref = _arguments(False, False)
    as_of = current_snapshot_time()
    current_app.extensions["aps.ensure_request_db"]()
    reader = WorkbenchDashboardService(g.db)
    chassis, board = _resolve_dashboard_board(reader, as_of)

    result = reader.prepare_workspace(board, query, chassis=chassis, check_item_ref=check_item_ref)
    if check_batch_ref is not None:
        result["checked_batch"] = {
            "batch_ref": check_batch_ref,
            "in_plan": check_batch_ref in chassis.plan_batch_refs,
        }
    result["analysis"] = board.analysis
    result["analysis_error"] = board.analysis_error
    return query_success_bytes(encode_json_bytes(result), board.as_of_text, byte_limit=MAX_BYTES)


def _read_item(item_ref, *, history=False):
    query, history_page, _, _ = _arguments(True, history)
    as_of = current_snapshot_time()
    reader = WorkbenchDashboardService(g.db)
    with PLAN_READ_SLOTS.slot():
        with reader.read_snapshot():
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
    as_of_text = as_of.isoformat(timespec="seconds")
    result: Dict[str, Any] = {"item": reader.public_item(item), "as_of": as_of_text, "scope": query.scope()}
    if records is not None:
        result["history"], error = records
        if error is not None:
            raise error
    return query_success_bytes(encode_json_bytes(result), as_of_text, byte_limit=MAX_BYTES)


@api_endpoint
def dashboard_external_due():
    single_value_arguments(
        ("page", "size"),
        message="外协到期未登记分页参数无效，请刷新页面后重新选择。",
    )
    query = DashboardExternalDueQuery(
        number=page_integer(request.args.get("page", "1")),
        size=page_integer(request.args.get("size", "20")),
    )
    as_of = current_snapshot_time()
    reader = WorkbenchDashboardService(g.db)
    _chassis, board = _resolve_dashboard_board(reader, as_of)
    items, paging = page(board.external_due_items, query.number, query.size, [])
    resolved_as_of = board.as_of_text
    data = {
        "items": list(items),
        "page": {key: paging[key] for key in ("number", "size", "total", "pages")},
        "as_of": resolved_as_of,
        "scope": query.scope(),
    }
    return query_success_bytes(encode_json_bytes(data), resolved_as_of, byte_limit=MAX_BYTES)


@api_endpoint
def dashboard_gaps():
    single_value_arguments(
        ("category", "kind", "page", "size"),
        message="值班台缺口分页参数无效，请刷新页面后重新选择。",
    )
    query = DashboardGapsQuery(
        category=request.args.get("category", ""),
        kind=request.args.get("kind"),
        number=page_integer(request.args.get("page", "1")),
        size=page_integer(request.args.get("size", "20")),
    )
    as_of = current_snapshot_time()
    reader = WorkbenchDashboardService(g.db)
    if query.category == "external" and query.kind == "completed_unregistered":
        with PLAN_READ_SLOTS.slot():
            with reader.read_snapshot():
                items, paging = read_completed_unregistered_gaps_page(g.db, query.number, query.size)
        resolved_as_of = as_of.isoformat(timespec="seconds")
    else:
        _chassis, board = _resolve_dashboard_board(reader, as_of)
        gap_key = "external:receipt_source_gap" if query.category == "external" else query.category
        sliced, raw_page = page(board.category_gaps[gap_key], query.number, query.size, [])
        items = list(sliced)
        paging = {key: raw_page[key] for key in ("number", "size", "total", "pages")}
        resolved_as_of = board.as_of_text
    data = {
        "category": query.category,
        "kind": query.kind,
        "items": items,
        "page": paging,
        "as_of": resolved_as_of,
        "scope": query.scope(),
    }
    return query_success_bytes(encode_json_bytes(data), resolved_as_of, byte_limit=MAX_BYTES)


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
    body = command_body(_COMMAND)
    if type(body["input"]) is not dict:
        rejecter(_COMMAND.incomplete)()
    service = WorkbenchDashboardCommandService(g.db, clock=wall_clock(current_app))
    result = service.execute(
        action,
        item_ref,
        body["input"],
        request_key=body["request_key"],
        admission=PLAN_READ_SLOTS.slot,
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
