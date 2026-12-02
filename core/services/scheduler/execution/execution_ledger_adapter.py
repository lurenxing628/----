"""Read-only bridge from permanent ledger identities to execution scopes."""

import hashlib
from dataclasses import replace

from core.errors import AppError, ErrorCode
from core.models.content import same
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_execution import ExecutionProjection
from core.services.execution.ledger_reader import (
    AdmittedExecutionProjections,
    ExecutionLedgerReader,
    ExecutionLedgerReadScope,
)
from core.services.execution.projection import projection_resource_refs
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


def _scope_tasks(scope: ExecutionLedgerReadScope, scopes):
    by_identity = {}
    rows = scope.reader.scope_task_rows(scope, [item.schedule_id for item in scopes])
    for row in rows:
        key = tuple(row[:4])
        setup_hours, unit_hours = row[13], row[14]
        by_identity[key] = {
            "operation_ref": row[4],
            "task_ref": row[5],
            "source": row[7],
            "setup_hours": setup_hours,
            "unit_hours": unit_hours,
        }
    result = {}
    for item in scopes:
        task = by_identity.get((item.schedule_id, item.schedule_version, item.op_id, item.batch_id))
        if task is None:
            raise _unavailable("execution_ledger_scope_missing", op_id=item.op_id)
        result[item] = task
    return result


def _load_projections(
    scope: ExecutionLedgerReadScope,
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
    """本工序最终实绩种子的稳定修订指纹：仅由本工序自身有效报工修订引用与归约事实决定。"""
    payload = {
        "report_revisions": [report.revision_ref for report in projection.reports],
        "execution_state": projection.execution_state,
        "target_quantity": projection.target_quantity,
        "target_basis": projection.target_basis,
        "actual_status": fact.actual_status,
        "actual_start_time": fact.actual_start_time.isoformat(),
        "actual_end_time": fact.actual_end_time.isoformat(),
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


def _adapt_scope_facts(ledger_scope: ExecutionLedgerReadScope, facts, tasks, projections, plan, resources):
    result = {}
    for scope, task in tasks.items():
        projection = projections[task["operation_ref"]]
        if plan and scope.schedule_version == plan["version"] and (
            projection.current_task_ref != task["task_ref"]
        ):
            raise _unavailable("execution_ledger_current_task_mismatch", op_id=scope.op_id)
        fact = facts[scope]
        changes = cached_ledger_fact_changes(
            ledger_scope,
            projection,
            resources,
            source=task["source"],
            setup_hours=task["setup_hours"],
            unit_hours=task["unit_hours"],
        )
        if changes is None:
            result[scope] = replace(fact, target_quantity=projection.target_quantity, quantity_basis=projection.target_basis)
            continue
        result[scope] = replace(
            fact,
            target_quantity=projection.target_quantity,
            quantity_basis=projection.target_basis,
            **changes,
        )
    return result


def adapt_ledger_facts(
    scope: ExecutionLedgerReadScope,
    facts,
    *,
    execution_projections: AdmittedExecutionProjections,
):
    try:
        if not facts:
            return facts
        tasks = _scope_tasks(scope, facts)
        refs = list(dict.fromkeys(task["operation_ref"] for task in tasks.values()))
        projections, plan = _load_projections(scope, refs, execution_projections)
        resource_refs = {ref for row in projections.values() for ref in projection_resource_refs(row)}
        resources = {row["ref"]: row for row in scope.reader.resources(scope, resource_refs)}
        return _adapt_scope_facts(scope, facts, tasks, projections, plan, resources)
    except WorkbenchCommandRejected as exc:
        raise _unavailable(exc.code) from exc
