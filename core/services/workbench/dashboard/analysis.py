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
    """Prepare request-local narrow-read plan outside the read slot (single scan over ``chassis.tasks``)."""
    if query.section != "resource_days":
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


def _load_material_page(conn, page_batches: Sequence[Mapping[str, Any]], as_of) -> Dict[str, Any]:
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
        pending_batches = (
            source.pending_batches if isinstance(source, DashboardPlanChassis) else source.pending_batches()
        )
        return _load_material_page(conn, pending_batches[low:high], as_of)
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
