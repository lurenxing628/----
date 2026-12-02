"""Planned batch delivery: one admission of the batches a plan scope selects, read in the caller's transaction."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_plan_scope import PlanReadScope
from core.services.workbench.facts.delivery_projection import (
    DeliveryBatch,
    DeliveryTask,
    delivery_summary,
    project_delivery_batch,
)
from core.shared.local_datetime import us_to_datetime
from data.repositories.workbench_plan_delivery_repo import WorkbenchPlanDeliveryRepository

from .read_context import PlanReadContext


@dataclass(frozen=True)
class PlanDeliveryAdmission:
    """The selected batches' delivery input, and what of the selection could not be admitted.

    ``batches`` are the selected batches with a stored row and an active permanent ref, in batch order;
    ``scope_issues`` concern the whole selection (a deferred operation whose batch is unknown). The official plan
    view rejects a selection with anything missing; the dashboard keeps evaluating the admitted batches.
    """

    batches: Tuple[DeliveryBatch, ...]
    deferred_operation_ids: FrozenSet[int]
    scope_issues: Tuple[str, ...]
    missing_batch_ids: Tuple[str, ...]

    def items(self, *, scope_issues: Tuple[str, ...]) -> List[Dict[str, Any]]:
        return [project_delivery_batch(item, deferred_operation_ids=self.deferred_operation_ids,
                                       scope_issues=scope_issues) for item in self.batches]

    def require_items(self) -> List[Dict[str, Any]]:
        """正式计划工作区与导出共用的全员准入取项：缺批次时按统一口径拒绝。"""
        if self.missing_batch_ids:
            raise WorkbenchCommandRejected("plan_unavailable", "计划涉及的批次已不存在，请到批次管理核对。")
        return self.items(scope_issues=self.scope_issues)


def plan_delivery_batch(batch, batch_ref, rows, operation_ids: FrozenSet[int]) -> DeliveryBatch:
    """One batch's delivery input from its stored plan rows; each row's own ``end_us`` is its finish."""
    actual_ids = frozenset(row["op_id"] for row in rows if row["basis_kind"] == "execution_seed")
    return DeliveryBatch(
        batch,
        batch_ref,
        operation_ids,
        tuple(DeliveryTask(row["op_id"], us_to_datetime(row["end_us"])) for row in rows),
        False,
        (),
        actual_operation_ids=actual_ids,
    )


def admit_plan_delivery(
    context: PlanReadContext,
    entry,
    scope: PlanReadScope,
    *,
    scoped_rows: Sequence[Dict[str, Any]],
    active_batches: Optional[Mapping[str, Tuple[Mapping[str, Any], str]]] = None,
    logger=None,
) -> PlanDeliveryAdmission:
    """Select the batches with a task in ``scoped_rows`` (a whole-plan scope adds the deferred operations'
    batches), then admit each against its stored row and active ref; completion always counts the FULL plan rows."""
    repo = WorkbenchPlanDeliveryRepository(context.conn, logger=logger)
    version = entry.version
    deferred = context.history_documents(version).deferred_operation_ids
    keys = {row["batch_id"] for row in scoped_rows}
    scope_issues: Tuple[str, ...] = ()
    if scope.range_start is None and deferred:
        found = repo.list_operation_batch_ids(deferred)
        keys |= {row["batch_id"] for row in found}
        if {row["op_id"] for row in found} != deferred:
            scope_issues = ("deferred_operation_source_missing",)
    selected = sorted(keys)
    batches_by_id: Mapping[str, Tuple[Mapping[str, Any], str]] = (
        {row["batch_id"]: (row, row["batch_ref"]) for row in repo.list_batches_by_ids(selected)}
        if active_batches is None
        else active_batches
    )
    admitted = [key for key in selected if key in batches_by_id]
    tasks: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    operations: Dict[str, List[int]] = defaultdict(list)
    if admitted:
        cached = context.cached_schedule_rows(version)
        if cached is not None:
            admitted_set = set(admitted)
            for row in cached:
                if row["batch_id"] in admitted_set:
                    tasks[row["batch_id"]].append(row)
            for row in repo.list_batch_operations_by_ids(admitted):
                operations[row["batch_id"]].append(row["op_id"])
        else:
            operations, schedule_rows = repo.list_delivery_operations_and_tasks(version, admitted)
            for row in schedule_rows:
                tasks[row["batch_id"]].append(row)
    return PlanDeliveryAdmission(
        tuple(
            plan_delivery_batch(
                batches_by_id[key][0],
                batches_by_id[key][1],
                tasks[key],
                frozenset(operations[key]),
            )
            for key in admitted
        ),
        deferred, scope_issues,
        tuple(key for key in selected if key not in batches_by_id),
    )


def read_plan_delivery(
    *,
    entry,
    scope: PlanReadScope,
    context: PlanReadContext,
    scoped_rows: Sequence[Dict[str, Any]],
    logger=None,
) -> Dict[str, Any]:
    """The official plan's delivery view; every selected batch must be admitted."""
    admission = admit_plan_delivery(context, entry, scope, scoped_rows=scoped_rows, logger=logger)
    return plan_delivery_view(scope, admission.require_items())


def plan_delivery_view(scope: PlanReadScope, items) -> Dict[str, Any]:
    summary = delivery_summary(items)
    actual_basis = (
        "completed_actual_batches"
        if summary["completed_actual_batch_count"] > 0
        else "not_evaluated"
    )
    return {
        "state": "loaded",
        "plan_ref": scope.plan_ref,
        "scope": scope.scope(),
        "items": items,
        "batch_count": len(items),
        "items_complete": True,
        "completeness": _completeness(items),
        "summary": summary,
        "basis": {
            "kind": "planned_delivery",
            "time_basis": "factory_local",
            "completion_scope": "full_selected_plan",
            "operation_scope": "current_batch_operations",
            "due_boundary": "next_day_exclusive",
            "actual_completion": actual_basis,
            "actual_delivery": actual_basis,
        },
    }


def _completeness(items):
    states = {row["completeness"] for row in items}
    if "incomplete" in states:
        return "incomplete"
    return "unknown" if not items or "unknown" in states else "complete"
