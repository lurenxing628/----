"""Read-only bridge from permanent ledger identities to active chassis plan rows."""

import hashlib
from datetime import datetime
from typing import Any, Dict, Mapping, Optional, Tuple

from core.errors import AppError, ErrorCode
from core.models.content import same
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_execution import ExecutionProjection
from core.services.execution.ledger_reader import (
    AdmittedExecutionProjections,
    ExecutionLedgerReader,
)
from core.services.execution.projection import projection_resource_refs
from core.shared.local_datetime import us_to_datetime
from core.shared.strict_json import canonical_json

from .execution_ledger_guard import cached_ledger_fact_changes
from .execution_plan_identity import current_execution_plan


def _unavailable(reason, *, op_id=None):
    details = {"reason": reason}
    if op_id is not None:
        details["op_id"] = op_id
    return AppError(ErrorCode.SCHEDULE_CONFLICT,
                    "报工记录还没有准备好，或和排产任务对不上，系统无法用这些记录确认排产约束。请刷新重试；仍不行请联系维护人员。",
                    details=details)


def ledger_read_snapshot(conn):
    """The scheduler's ledger snapshot. Opening it reads nothing; a ledger read refused while adapting facts
    becomes a schedule conflict in ``adapt_ledger_facts``."""
    return ExecutionLedgerReader(conn, current_plan_provider=current_execution_plan).read_snapshot()


def _load_projections(
    scope: Any,
    refs: list,
    execution_projections: AdmittedExecutionProjections,
):
    plan = scope.reader.current_plan(scope)
    by_ref = execution_projections.by_ref
    if not all(ref in by_ref for ref in refs):
        raise _unavailable("execution_ledger_projection_scope_mismatch")
    if execution_projections.plan_identity is not plan and not same(execution_projections.plan_identity, plan):
        raise _unavailable("execution_ledger_projection_plan_changed")
    return {ref: by_ref[ref] for ref in refs}, plan


def operation_ledger_revision(projection: ExecutionProjection, fact) -> str:
    """本工序最终实绩/续占种子的稳定修订指纹：仅由本工序自身有效报工修订引用、进度事实与归约处置决定。"""
    payload = {
        "report_revisions": [report.revision_ref for report in projection.reports],
        "execution_state": projection.execution_state,
        "target_quantity": projection.target_quantity,
        "target_basis": projection.target_basis,
        "disposition_kind": fact.disposition_kind,
        "actual_status": fact.actual_status,
        "actual_start_time": None if fact.actual_start_time is None else fact.actual_start_time.isoformat(),
        "actual_end_time": None if fact.actual_end_time is None else fact.actual_end_time.isoformat(),
        "continuation_tail_start": (
            None if fact.continuation_tail_start is None else fact.continuation_tail_start.isoformat()
        ),
        "continuation_eta": None if fact.continuation_eta is None else fact.continuation_eta.isoformat(),
        "actual_machine_id": fact.actual_machine_id,
        "actual_operator_id": fact.actual_operator_id,
        "remaining_quantity": fact.remaining_quantity,
        "protection_reasons": fact.execution_protection_reasons,
        "resource_segments": [
            [start.isoformat(), end.isoformat(), machine_id, operator_id]
            for start, end, machine_id, operator_id in fact.execution_resource_segments
        ],
    }
    digest = hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()[:16]
    return f"{fact.state_revision}:ledger:{digest}"


def adapt_ledger_facts(
    scope: Any,
    plan_rows: Mapping[int, Mapping[str, Any]],
    *,
    operations: Mapping[int, Mapping[str, Any]],
    execution_projections: AdmittedExecutionProjections,
    evaluated_at: datetime,
) -> Dict[int, Tuple[ExecutionProjection, Optional[Dict[str, Any]]]]:
    try:
        if not plan_rows:
            return {}
        refs = [row["operation_ref"] for row in plan_rows.values()]
        projections, plan = _load_projections(scope, refs, execution_projections)
        resource_refs = {ref for row in projections.values() for ref in projection_resource_refs(row)}
        resources = {row["ref"]: row for row in scope.reader.resources(scope, resource_refs)}
        result: Dict[int, Tuple[ExecutionProjection, Optional[Dict[str, Any]]]] = {}
        for op_id, row in plan_rows.items():
            projection = projections[row["operation_ref"]]
            if plan and row["version"] == plan["version"] and projection.current_task_ref != row["task_ref"]:
                raise _unavailable("execution_ledger_current_task_mismatch", op_id=op_id)
            operation = operations[op_id]
            changes = cached_ledger_fact_changes(
                scope,
                projection,
                resources,
                source=row["source"],
                setup_hours=operation["setup_hours"],
                unit_hours=operation["unit_hours"],
                planned_end=us_to_datetime(row["end_us"]),
                evaluated_at=evaluated_at,
            )
            result[op_id] = (projection, changes)
        return result
    except WorkbenchCommandRejected as exc:
        raise _unavailable(exc.code) from exc
