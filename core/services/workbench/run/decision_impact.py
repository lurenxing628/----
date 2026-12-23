"""Permanent-identity batch and operation impacts from one decision source."""

from typing import Any, Dict, Mapping, Optional

from core.models.enums import PLAN_IMPACT_COLOR_TIER_VALUES
from core.models.workbench_run_effort import hours_or_none

BATCH_CHANGES = (
    "all",
    "changed",
    "earlier",
    "later",
    "new_overdue",
    "relieved_overdue",
    "completion_improved",
    "completion_worsened",
    "operation_changed",
    "unchanged",
    "unknown",
)
OPERATION_CHANGES = (
    "all",
    "changed",
    "added",
    "removed",
    "moved",
    "machine_changed",
    "operator_changed",
    "supplier_changed",
    "source_changed",
    "status_changed",
    "unchanged",
    "unknown",
)
BATCH_SORTS = (
    "current_priority",
    "worsened",
    "improved",
    "after_delay_hours",
    "delay_delta_hours",
    "finish_delta_hours",
    "batch_id",
)
OPERATION_SORTS = ("sequence", "start_delta_hours", "end_delta_hours", "batch_id", "change_kind")
DELIVERY_FILTERS = ("all", "attention", "overdue", "deferred", "unplanned", "on_time")
COLOR_TIER_FILTERS = ("all",) + PLAN_IMPACT_COLOR_TIER_VALUES


def impact_public_hours(impact: Mapping[str, Any]) -> Dict[str, Optional[float]]:
    """一批影响账单的公开小时数：完工推移、距交期余量与拖期变化存的是带符号整数微秒，无法比较时为空。"""
    return {
        "shift_hours": hours_or_none(impact["shift_us"]),
        "slack_hours": hours_or_none(impact["slack_us"]),
        "delay_delta_hours": hours_or_none(impact["details"]["delay_delta_us"]),
    }


def drill_target(source, *, batch_ref, operation_ref=None, before=False, window_bounds, task_bounds):
    if before and source.baseline["state"] != "available":
        return None
    if (
        operation_ref is not None
        and not (before and source.comparison_mode == "admission_official")
        and operation_ref in source.closed_out_operation_refs
    ):
        return None
    candidate_ref = source.reference_ref if before and source.comparison_mode == "candidates" else source.selected_ref
    scope = source.scope
    start, end = window_bounds
    if task_bounds is not None:
        start, end = min(start, task_bounds[0]), max(end, task_bounds[1])
    start_iso, end_iso = start.isoformat(), end.isoformat()
    result = {
        "run_ref": source.run["run_ref"],
        "candidate_ref": candidate_ref,
        "comparison_mode": source.comparison_mode,
        "reference_candidate_ref": source.reference_ref,
        "range_start": start_iso,
        "range_end": end_iso,
        "batch_ref": batch_ref,
        "operation_ref": operation_ref,
        "drill_range_adjusted": start_iso != scope["range_start"] or end_iso != scope["range_end"],
    }
    if before and source.comparison_mode == "admission_official":
        result.update(reference_view=True, plan_ref=source.baseline["plan_ref"])
    return {key: value for key, value in result.items() if value is not None}
