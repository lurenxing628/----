"""The current official plan identity execution readers bind (online from the plan catalog, archived from a run's
history row)."""

from typing import Any, Dict, Mapping, Optional

from core.services.common.plan_catalog import PlanCatalog


def official_plan_identity(history: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """Build the ledger's official plan identity from one ``ScheduleHistory`` row (online or archived)."""
    if history is None:
        return None
    return {
        "plan_ref": history["plan_ref"],
        "version": history["version"],
        "kind": "official",
        "display_name": "当前正式计划",
        "is_current_official": True,
        "completeness": "complete",
        "source_run_ref": None,
        "baseline_ref": None,
        "blocked_reasons": [],
    }


def current_execution_plan(catalog: PlanCatalog) -> Optional[Dict[str, Any]]:
    return official_plan_identity(catalog.repo.latest_history_row())
