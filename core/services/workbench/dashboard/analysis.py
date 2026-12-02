"""Standalone dashboard analysis; the first-screen list reuses its own facts."""

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import reference
from core.services.workbench.facts.source_revisions import dashboard_analysis_source_keys

from .analysis_projection import project_dashboard_analysis
from .facts import DashboardFacts
from .service import WorkbenchDashboardService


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
