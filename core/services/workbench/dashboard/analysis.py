"""Standalone dashboard analysis; the first-screen list reuses its own facts."""

from typing import Optional

from core.infrastructure.connection_guards import query_only
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import reference
from core.services.material.stage_availability import row_reviewed
from core.services.workbench.execution.ledger import ExecutionLedgerService
from core.services.workbench.facts.source_revisions import dashboard_analysis_source_keys
from data.repositories.workbench_dashboard_source_repo import DashboardSourceRepository

from .analysis_projection import project_dashboard_analysis
from .calendar_capture import ResourceDaysNarrowPlan, capture_resource_days_narrow, prepare_resource_days_narrow
from .chassis import DashboardPlanChassis
from .facts import DashboardFacts
from .service import WorkbenchDashboardService


def prepare_analysis_section_narrow(
    chassis: DashboardPlanChassis,
    *,
    query,
) -> Optional[ResourceDaysNarrowPlan]:
    """Prepare request-local narrow-read plan outside the read slot (single scan over ``chassis.tasks``)."""
    if query.section != "resource_days" or chassis.plan_state != "loaded":
        return None
    low, high = (query.number - 1) * query.size, query.number * query.size
    resource = chassis.resource_by_ref.get(query.resource_ref)
    if resource is None or low >= chassis.resource_day_count:
        return None
    assert chassis.calendar_window is not None and chassis.item_plan_ref is not None
    win_start, win_end = chassis.calendar_window
    return prepare_resource_days_narrow(
        chassis.tasks,
        kind=resource["kind"],
        resource_ref=resource["resource_ref"],
        label=resource["label"],
        window_start=win_start,
        window_end=win_end,
        first=low,
        last=high,
        plan_ref=chassis.item_plan_ref,
        unread_reason=chassis.calendar_unread_reason,
    )


def load_analysis_section_narrow(
    conn,
    chassis: DashboardPlanChassis,
    *,
    query,
    as_of,
    narrow_plan: Optional[ResourceDaysNarrowPlan],
):
    """Read only the requested page's narrow facts for material / downtime / actual / resource_days under a caller snapshot."""
    low, high = (query.number - 1) * query.size, query.number * query.size
    if query.section == "material":
        page_batches = chassis.pending_batches[low:high]
        if not page_batches:
            return {"BatchMaterials": [], "day_arrival_totals": {}, "Materials": []}
        day = as_of.date().isoformat()
        repo = DashboardSourceRepository(conn)
        with query_only(conn):
            req_rows = repo.rows_in("BatchMaterials", "batch_id", [row["batch_id"] for row in page_batches])
            reviewed_ids = [row["id"] for row in req_rows if row_reviewed(row)]
            day_arrival_totals = repo.reviewed_arrival_totals(reviewed_ids, day)
            mat_rows = repo.rows_in("Materials", "material_id", [row["material_id"] for row in req_rows])
        return {
            "BatchMaterials": req_rows,
            "day_arrival_totals": day_arrival_totals,
            "Materials": mat_rows,
        }
    if query.section == "downtime":
        if chassis.plan_state != "loaded" or low >= chassis.downtime_total:
            return []
        repo = DashboardSourceRepository(conn)
        with query_only(conn):
            return repo.page_active_downtimes(tuple(chassis.analysis_machines), limit=query.size, offset=low)
    if query.section == "actual":
        if chassis.plan_state != "loaded":
            return None
        page_tasks = chassis.planned_tasks[low:high]
        if not page_tasks:
            return None
        refs = [task.operation_ref for task in page_tasks]
        ledger = ExecutionLedgerService(conn, current_plan_provider=None)
        with ledger.read_snapshot() as scope:
            return ledger.load(scope, refs, include_history=False)
    if query.section == "resource_days":
        if narrow_plan is None:
            return None
        return capture_resource_days_narrow(conn, narrow_plan)
    raise KeyError(query.section)


def read_dashboard_analysis(conn, plan_ref=None, *, query, as_of, binding=None):
    if plan_ref is not None:
        reference(plan_ref)
    with WorkbenchDashboardService(conn).read_snapshot():
        revisions = DashboardFacts.precheck_binding(
            conn, query.scope(plan_ref), binding, source_keys=dashboard_analysis_source_keys(query.section)
        )
        facts = DashboardFacts(conn, as_of).load(
            include_candidates=False,
            include_execution=query.section == "actual",
            include_downtime_revisions=False,
        )
        if plan_ref is not None and (facts.plan is None or facts.plan["plan_ref"] != plan_ref):
            raise WorkbenchCommandRejected("snapshot_stale", "原正式计划已变化或无法读取，未切换到其他计划。", 409)
        if query.section == "material":
            low, high = (query.number - 1) * query.size, query.number * query.size
            facts.load_pending_materials(facts.pending_batches()[low:high])
        elif query.section == "downtime" and facts.plan_state == "loaded":
            facts.load_downtime_page(number=query.number, size=query.size)
    # A page changes only the view. The binding covers complete source facts,
    # including revisions and voids, so later pages cannot mix source snapshots;
    # fresh snapshots bind only after domain rulings pass.
    data = project_dashboard_analysis(facts, query=query)
    return data, facts.now.isoformat(timespec="seconds"), revisions
