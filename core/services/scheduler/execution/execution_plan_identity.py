"""Scheduler-owned current official plan identity for execution readers."""

from core.services.common.plan_catalog import PlanCatalog


def current_execution_plan(catalog: PlanCatalog):
    history = catalog.repo.latest_history_row()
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
