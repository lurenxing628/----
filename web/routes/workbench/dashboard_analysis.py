"""Dashboard-only GET adapters; no command, worker or adoption registration."""

from typing import Any, Dict, Mapping, Optional, Tuple

from flask import current_app, g, request

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import MAX_BYTES, DashboardAnalysisQuery, reference
from core.models.workbench_run_candidate import RunCandidateReadScope
from core.services.workbench.dashboard.analysis import (
    load_analysis_section_narrow,
    prepare_analysis_section_narrow,
)
from core.services.workbench.dashboard.analysis_projection import project_dashboard_analysis_from_chassis
from core.services.workbench.dashboard.calendar_capture import project_resource_days_narrow
from core.services.workbench.dashboard.chassis import (
    DashboardPlanChassis,
    build_plan_chassis,
    capture_plan_chassis_facts,
)
from core.services.workbench.dashboard.facts import DashboardFacts
from core.services.workbench.facts.source_revisions import (
    DASHBOARD_ANALYSIS_SOURCE_KEYS,
    read_source_revisions,
)
from core.services.workbench.run.candidate_comparison import read_candidate_comparison
from web.api_responses import encode_json_bytes, query_success_bytes
from web.read_cache import CachedValue, OfficialVersionDeliveryCache, get_read_cache

from .api_responses import api_endpoint
from .read_budget import PLAN_READ_SLOTS
from .request_json import single_value_arguments
from .request_params import current_snapshot_time, page_integer

_ARGUMENTS_REJECTED = "分析的查询条件无效，请刷新页面后重试。"
_MICRO_READ_SECTIONS = frozenset(("material", "downtime", "actual", "resource_days"))


def get_dashboard_plan_chassis(
    conn,
    *,
    probe_revisions: Mapping[str, int],
) -> DashboardPlanChassis:
    """Fetch the version-invariant ``DashboardPlanChassis`` via LRU (slot released on return)."""
    cache = get_read_cache(current_app)
    probe_key = ("dashboard_plan_chassis", tuple(probe_revisions[key] for key in DASHBOARD_ANALYSIS_SOURCE_KEYS))
    actual_base_revs: Dict[str, int] = {}

    def read_actual_key(_ctx) -> Tuple[Any, ...]:
        actual_base_revs.clear()
        actual_base_revs.update(read_source_revisions(conn, DASHBOARD_ANALYSIS_SOURCE_KEYS))
        return ("dashboard_plan_chassis", tuple(actual_base_revs[key] for key in DASHBOARD_ANALYSIS_SOURCE_KEYS))

    def load(_ctx):
        return (
            capture_plan_chassis_facts(conn, delivery_cache=OfficialVersionDeliveryCache(cache)),
            dict(actual_base_revs),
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
    as_of,
) -> Tuple[DashboardPlanChassis, Any]:
    for attempt in range(2):
        narrow_plan = prepare_analysis_section_narrow(chassis, query=query)
        fresh_facts: Optional[DashboardFacts] = None
        with PLAN_READ_SLOTS.slot():
            with TransactionManager(conn).transaction():
                current_base = read_source_revisions(conn, DASHBOARD_ANALYSIS_SOURCE_KEYS)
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
            return chassis, narrow
        chassis = get_dashboard_plan_chassis(conn, probe_revisions=current_base)
    raise RuntimeError("Unreachable micro-section retry state")


@api_endpoint
def dashboard_analysis():
    single_value_arguments(
        ("plan_ref", "section", "page", "size", "resource_ref", "locate_batch_ref"),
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
    as_of = current_snapshot_time()
    if plan_ref is not None:
        reference(plan_ref)

    probe_revs = read_source_revisions(g.db, DASHBOARD_ANALYSIS_SOURCE_KEYS)

    chassis = get_dashboard_plan_chassis(g.db, probe_revisions=probe_revs)
    if query.section in _MICRO_READ_SECTIONS:
        chassis, narrow = _read_micro_section(
            g.db,
            chassis,
            plan_ref=plan_ref,
            query=query,
            as_of=as_of,
        )
    else:
        _check_plan_ref(plan_ref, chassis.item_plan_ref)
        narrow = None

    data = project_dashboard_analysis_from_chassis(chassis, query=query, as_of=as_of, narrow=narrow)
    return query_success_bytes(encode_json_bytes(data), data["as_of"], byte_limit=MAX_BYTES)


@api_endpoint
def dashboard_candidate_comparison(candidate_ref):
    single_value_arguments(("range_start", "range_end", "batch_ref"), message=_ARGUMENTS_REJECTED)
    scope = RunCandidateReadScope(
        candidate_ref,
        request.args.get("range_start"),
        request.args.get("range_end"),
        request.args.get("batch_ref"),
    )
    as_of = current_snapshot_time()
    # 整份候选加正式计划基线一起重建，和看板、现场页一起排读额度；编码放在槽外。
    with PLAN_READ_SLOTS.slot():
        data = read_candidate_comparison(g.db, scope)
    return query_success_bytes(encode_json_bytes(data), as_of, byte_limit=MAX_BYTES)
