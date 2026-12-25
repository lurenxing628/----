"""Dashboard-only GET adapters; no command, worker or adoption registration."""

from typing import Any, Dict, Mapping, Optional, Tuple

from flask import current_app, g, request

from core.infrastructure.transaction import TransactionManager
from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import MAX_BYTES, DashboardAnalysisQuery, reference
from core.models.workbench_run_candidate import RunCandidateReadScope
from core.services.workbench import messages
from core.services.workbench.dashboard.analysis import (
    load_analysis_section_narrow,
    prepare_analysis_section_narrow,
)
from core.services.workbench.dashboard.analysis_projection import project_dashboard_analysis_from_chassis
from core.services.workbench.dashboard.calendar_capture import project_resource_days_narrow
from core.services.workbench.dashboard.chassis import (
    BASE_SOURCE_KEYS,
    DashboardPlanChassis,
    build_plan_chassis,
    capture_plan_chassis_facts,
)
from core.services.workbench.dashboard.facts import DashboardFacts
from core.services.workbench.facts.source_revisions import (
    DASHBOARD_SOURCE_KEYS,
    dashboard_analysis_source_keys,
    read_source_revisions,
)
from core.services.workbench.run.candidate_comparison import read_candidate_comparison
from web.api_responses import encode_json_bytes, query_success_issued_bytes
from web.read_cache import CachedValue, OfficialVersionDeliveryCache, PrivateRequestAbort, get_read_cache

from .api_responses import api_endpoint
from .read_budget import PLAN_READ_SLOTS
from .read_context import DeferredReadSnapshot, bind_revision_snapshot, page_integer, read_snapshot_time
from .request_json import single_value_arguments

_ARGUMENTS_REJECTED = "分析的查询条件无效，请刷新页面后重试。"
_MICRO_READ_SECTIONS = frozenset(("material", "downtime", "actual", "resource_days"))


def get_dashboard_plan_chassis(
    conn,
    *,
    probe_revisions: Mapping[str, int],
    expected_revisions: Optional[Mapping[str, int]] = None,
    lane: Optional[str] = None,
    lane_seq: Optional[int] = None,
) -> DashboardPlanChassis:
    """Fetch the version-invariant ``DashboardPlanChassis`` via Singleflight + LRU (slot released on return)."""
    cache = get_read_cache(current_app)
    probe_key = ("dashboard_plan_chassis", tuple(probe_revisions[key] for key in BASE_SOURCE_KEYS))
    full_actual_revs: Dict[str, int] = {}

    def read_actual_key(_ctx) -> Tuple[Any, ...]:
        full_actual_revs.clear()
        full_actual_revs.update(read_source_revisions(conn, DASHBOARD_SOURCE_KEYS))
        return ("dashboard_plan_chassis", tuple(full_actual_revs[key] for key in BASE_SOURCE_KEYS))

    def load(_ctx, _publish_binding):
        if expected_revisions is not None and any(
            full_actual_revs[key] != expected_val for key, expected_val in expected_revisions.items()
        ):
            raise PrivateRequestAbort(WorkbenchCommandRejected("snapshot_stale", messages.STALE))
        return (
            capture_plan_chassis_facts(conn, delivery_cache=OfficialVersionDeliveryCache(cache)),
            {key: full_actual_revs[key] for key in BASE_SOURCE_KEYS},
        )

    def project(loaded):
        facts, base_revs = loaded
        return build_plan_chassis(facts, base_revs)

    return cache.get_or_compute(
        probe_key,
        slot_budget=PLAN_READ_SLOTS,
        open_snapshot=lambda: TransactionManager(conn).transaction(),
        read_actual_key=read_actual_key,
        load=load,
        project=project,
        encode=CachedValue.structured_snapshot,
        lane=lane,
        lane_seq=lane_seq,
    )


def _check_plan_ref(plan_ref: Optional[str], current_plan_ref: Optional[str]) -> None:
    if plan_ref is not None and current_plan_ref != plan_ref:
        raise WorkbenchCommandRejected("snapshot_stale", "正式计划已更新，请刷新页面查看最新分析。", 409)


def _read_micro_section(
    conn,
    chassis: DashboardPlanChassis,
    *,
    plan_ref: Optional[str],
    query: DashboardAnalysisQuery,
    scope,
    as_of,
    binding,
    section_source_keys,
) -> Tuple[DashboardPlanChassis, Any, Dict[str, int]]:
    expected_revisions = binding.revisions if binding is not None else None
    for attempt in range(2):
        narrow_plan = prepare_analysis_section_narrow(chassis, query=query)
        fresh_facts: Optional[DashboardFacts] = None
        with PLAN_READ_SLOTS.slot():
            with TransactionManager(conn).transaction():
                revisions = DashboardFacts.precheck_binding(conn, scope, binding, source_keys=section_source_keys)
                current_base = {key: revisions[key] for key in BASE_SOURCE_KEYS}
                if current_base == chassis.base_revisions:
                    _check_plan_ref(plan_ref, chassis.item_plan_ref)
                    narrow = load_analysis_section_narrow(
                        conn, chassis, query=query, as_of=as_of, narrow_plan=narrow_plan
                    )
                elif attempt == 1:
                    fresh_facts = capture_plan_chassis_facts(
                        conn,
                        delivery_cache=OfficialVersionDeliveryCache(get_read_cache(current_app)),
                    )
                    _check_plan_ref(plan_ref, fresh_facts.item_plan_ref)
                    narrow = (
                        None
                        if query.section == "resource_days"
                        else load_analysis_section_narrow(conn, fresh_facts, query=query, as_of=as_of, narrow_plan=None)
                    )
                else:
                    narrow = None
            if fresh_facts is not None:
                chassis = build_plan_chassis(fresh_facts, current_base)
        if current_base == chassis.base_revisions:
            if fresh_facts is None:
                if query.section == "resource_days" and narrow is not None:
                    narrow = project_resource_days_narrow(narrow)
            elif query.section == "resource_days":
                assert query.resource_ref is not None
                resource = chassis.resource_by_ref.get(query.resource_ref)
                low, high = (query.number - 1) * query.size, query.number * query.size
                if resource is not None and low < chassis.resource_day_count:
                    narrow = fresh_facts.pressure_metrics.resource_days(
                        resource["kind"], resource["resource_ref"], low, high
                    )
            return chassis, narrow, revisions
        chassis = get_dashboard_plan_chassis(conn, probe_revisions=current_base, expected_revisions=expected_revisions)
    raise RuntimeError("Unreachable micro-section retry state")


@api_endpoint
def dashboard_analysis():
    single_value_arguments(
        ("plan_ref", "section", "page", "size", "resource_ref", "locate_batch_ref", "snapshot_ref"),
        message=_ARGUMENTS_REJECTED,
    )
    plan_ref = request.args.get("plan_ref")
    numbers = {}
    for key, default in (("page", "1"), ("size", "20")):
        value = request.args.get(key, default)
        numbers[key] = page_integer(value, message="影响分析的页码或每页数量无效。")
    query = DashboardAnalysisQuery(
        request.args.get("section", "delivery"),
        numbers["page"],
        numbers["size"],
        request.args.get("resource_ref"),
        request.args.get("locate_batch_ref"),
    )
    token = request.args.get("snapshot_ref")
    as_of, binding = read_snapshot_time(token)
    if plan_ref is not None:
        reference(plan_ref)
    scope = query.scope(plan_ref)
    if binding is not None and binding.scope != content_text(scope):
        raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)

    section_source_keys = dashboard_analysis_source_keys(query.section)
    probe_revs = read_source_revisions(g.db, section_source_keys)
    if binding is not None and binding.revisions != probe_revs:
        raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)

    expected_revisions = binding.revisions if binding is not None else None
    chassis = get_dashboard_plan_chassis(g.db, probe_revisions=probe_revs, expected_revisions=expected_revisions)
    if query.section in _MICRO_READ_SECTIONS:
        chassis, narrow, revisions = _read_micro_section(
            g.db,
            chassis,
            plan_ref=plan_ref,
            query=query,
            scope=scope,
            as_of=as_of,
            binding=binding,
            section_source_keys=section_source_keys,
        )
    else:
        if binding is not None and binding.revisions != chassis.base_revisions:
            raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)
        _check_plan_ref(plan_ref, chassis.item_plan_ref)
        narrow = None
        revisions = chassis.base_revisions

    data = project_dashboard_analysis_from_chassis(chassis, query=query, as_of=as_of, narrow=narrow)
    resolved_as_of = data["as_of"]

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
def dashboard_candidate_comparison(candidate_ref):
    single_value_arguments(("range_start", "range_end", "batch_ref", "snapshot_ref"), message=_ARGUMENTS_REJECTED)
    scope = RunCandidateReadScope(
        candidate_ref,
        request.args.get("range_start"),
        request.args.get("range_end"),
        request.args.get("batch_ref"),
    )
    snap = DeferredReadSnapshot(request.args.get("snapshot_ref"))
    # 整份候选加正式计划基线一起重建，和看板、现场页一起排读额度；编码与签票放在槽外。
    with PLAN_READ_SLOTS.slot():
        data, snapshot = read_candidate_comparison(
            g.db, scope, require_scope=snap.require_scope, bind_snapshot=snap.bind
        )
    return query_success_issued_bytes(
        encode_json_bytes(data),
        snapshot=snapshot,
        as_of_text=snap.as_of_text,
        issue_snapshot=snap.issue,
        byte_limit=MAX_BYTES,
    )
