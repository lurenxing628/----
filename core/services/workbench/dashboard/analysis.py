"""Narrow page-level SQLite readers for dashboard analysis sections."""

from typing import Any, Dict, Mapping, Optional, Sequence, Tuple, Union

from core.infrastructure.connection_guards import query_only
from core.services.material.stage_availability import row_reviewed
from core.services.workbench.execution.ledger import ExecutionLedgerService
from data.repositories.workbench_dashboard_source_repo import DashboardSourceRepository

from .calendar_capture import ResourceDaysNarrowPlan, capture_resource_days_narrow, prepare_resource_days_narrow
from .chassis import DashboardPlanChassis
from .facts import DashboardFacts


def prepare_analysis_section_narrow(
    chassis: DashboardPlanChassis,
    *,
    query,
) -> Optional[ResourceDaysNarrowPlan]:
    """Prepare one resource's page from its indexed tasks outside the read slot."""
    if query.section != "resource_days":
        return None
    low, high = (query.number - 1) * query.size, query.number * query.size
    resource = chassis.resource_by_ref.get(query.resource_ref)
    if resource is None or low >= chassis.resource_day_count:
        return None
    assert chassis.calendar_window is not None and chassis.item_plan_ref is not None
    win_start, win_end = chassis.calendar_window
    return prepare_resource_days_narrow(
        chassis.tasks_by_resource[resource["resource_ref"]],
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


def _load_material_page(
    conn,
    *,
    plan_version: Optional[int],
    pending_total: int,
    size: int,
    offset: int,
    as_of,
) -> Dict[str, Any]:
    if offset >= pending_total:
        return {"pending_batches": [], "BatchMaterials": [], "day_arrival_totals": {}, "Materials": []}
    day = as_of.date().isoformat()
    repo = DashboardSourceRepository(conn)
    with query_only(conn):
        page_batches = repo.page_pending_batches(plan_version, limit=size, offset=offset)
        if not page_batches:
            return {"pending_batches": [], "BatchMaterials": [], "day_arrival_totals": {}, "Materials": []}
        req_rows = repo.rows_in("BatchMaterials", "batch_id", [row["batch_id"] for row in page_batches])
        reviewed_ids = [row["id"] for row in req_rows if row_reviewed(row)]
        day_arrival_totals = repo.reviewed_arrival_totals(reviewed_ids, day)
        mat_rows = repo.rows_in("Materials", "material_id", [row["material_id"] for row in req_rows])
    return {
        "pending_batches": page_batches,
        "BatchMaterials": req_rows,
        "day_arrival_totals": day_arrival_totals,
        "Materials": mat_rows,
    }


def _load_downtime_page(
    conn,
    *,
    downtime_total: int,
    analysis_machines: Mapping[str, Tuple[str, str]],
    size: int,
    offset: int,
):
    if offset >= downtime_total:
        return []
    repo = DashboardSourceRepository(conn)
    with query_only(conn):
        return repo.page_active_downtimes(tuple(analysis_machines), limit=size, offset=offset)


def _load_actual_page(conn, *, operation_refs: Sequence[str]):
    if not operation_refs:
        return None
    ledger = ExecutionLedgerService(conn, current_plan_provider=None)
    with ledger.read_snapshot() as scope:
        return ledger.load(scope, operation_refs, include_history=False)


def load_analysis_section_narrow(
    conn,
    source: Union[DashboardPlanChassis, DashboardFacts],
    *,
    query,
    as_of,
    narrow_plan: Optional[ResourceDaysNarrowPlan],
) -> Any:
    """Read only the requested page's narrow facts for material / downtime / actual / resource_days under a caller snapshot."""
    low, high = (query.number - 1) * query.size, query.number * query.size
    if query.section == "material":
        plan_version = source.plan["version"] if source.plan is not None else None
        return _load_material_page(
            conn,
            plan_version=plan_version,
            pending_total=source.pending_batch_count,
            size=query.size,
            offset=low,
            as_of=as_of,
        )
    if query.section == "downtime":
        return _load_downtime_page(
            conn,
            downtime_total=source.downtime_total,
            analysis_machines=source.analysis_machines,
            size=query.size,
            offset=low,
        )
    if query.section == "actual":
        operation_refs = (
            [task.operation_ref for task in source.planned_tasks[low:high]]
            if isinstance(source, DashboardPlanChassis)
            else [task["operation_ref"] for task in source.planned_tasks[low:high]]
        )
        return _load_actual_page(conn, operation_refs=operation_refs)
    if query.section == "resource_days":
        if narrow_plan is None:
            return None
        return capture_resource_days_narrow(conn, narrow_plan)
    raise KeyError(query.section)
