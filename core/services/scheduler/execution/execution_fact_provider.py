from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Mapping, Optional, Tuple

from core.models.content import same
from core.services.execution.ledger_reader import AdmittedExecutionProjections
from core.services.execution.projection import projection_resource_refs
from core.shared.local_datetime import us_to_datetime

from .execution_ledger_adapter import ledger_unavailable
from .execution_ledger_guard import cached_ledger_fact_changes


@dataclass(frozen=True)
class ExecutionFact:
    op_id: int
    actual_start_time: Optional[datetime] = None
    actual_end_time: Optional[datetime] = None
    actual_machine_id: Optional[str] = None
    actual_operator_id: Optional[str] = None
    ledger_operation_ref: Optional[str] = None
    ledger_execution_state: Optional[str] = None
    remaining_quantity: Optional[int] = None
    execution_protection_reasons: Tuple[str, ...] = ()
    entry_report_ref: Optional[str] = None
    exit_report_ref: Optional[str] = None
    execution_frozen_segments: Tuple[Tuple[datetime, datetime, str, str, str], ...] = ()
    disposition_kind: Optional[str] = None
    continuation_tail_start: Optional[datetime] = None
    continuation_eta: Optional[datetime] = None
    pause_release_at: Optional[datetime] = None
    slot_quantity: Optional[int] = None
    first_actual_start: Optional[datetime] = None
    open_pause_ref: Optional[str] = None
    continuation_report_ref: Optional[str] = None

    @property
    def execution_resource_segments(self) -> Tuple[Tuple[datetime, datetime, str, str], ...]:
        """本厂已报工工序全部正时长历史段向求解器、修订签名与约束边界投影的四元组视图（零时长点事件为 ``()``）。"""
        return tuple(
            (start, end, machine_id, operator_id)
            for start, end, machine_id, operator_id, _ in self.execution_frozen_segments
        )


def execution_facts_for_plan_rows(
    ledger: Any,
    plan_rows: Mapping[int, Mapping[str, Any]],
    *,
    operations: Mapping[int, Mapping[str, Any]],
    execution_projections: AdmittedExecutionProjections,
    evaluated_at: datetime,
) -> Dict[int, ExecutionFact]:
    """一版计划的执行事实，按工序主键每行构造一次。``plan_rows`` 是这版计划按工序主键、每道一行的排程行
    （``ActiveChassis.plan_rows``），``operations`` 是调用方读源里的 ``BatchOperations``（按工序主键索引），
    ``execution_projections`` 是 ``ledger`` 这份台账读快照已准入的执行投影。投影须覆盖全部排程行、与台账同一份当前正式
    计划，当前正式计划的排程行还须就是工序的在用任务；对不上即排产冲突（``ledger_unavailable``）。各行报工设备人员一次
    批读。"""
    if not plan_rows:
        return {}
    plan = ledger.reader.current_plan(ledger)
    by_ref = execution_projections.by_ref
    if not all(row["operation_ref"] in by_ref for row in plan_rows.values()):
        raise ledger_unavailable("execution_ledger_projection_scope_mismatch")
    if execution_projections.plan_identity is not plan and not same(execution_projections.plan_identity, plan):
        raise ledger_unavailable("execution_ledger_projection_plan_changed")
    resource_refs = {
        ref for row in plan_rows.values() for ref in projection_resource_refs(by_ref[row["operation_ref"]])
    }
    resources = {row["ref"]: row for row in ledger.reader.resources(ledger, resource_refs)}
    facts: Dict[int, ExecutionFact] = {}
    for op_id, row in plan_rows.items():
        projection = by_ref[row["operation_ref"]]
        if plan is not None and row["version"] == plan["version"] and projection.current_task_ref != row["task_ref"]:
            raise ledger_unavailable("execution_ledger_current_task_mismatch", op_id=op_id)
        operation = operations[op_id]
        changes = cached_ledger_fact_changes(
            ledger,
            projection,
            resources,
            source=row["source"],
            setup_us=operation["setup_us"],
            unit_us=operation["unit_us"],
            planned_end=us_to_datetime(row["end_us"]),
            evaluated_at=evaluated_at,
        )
        facts[op_id] = ExecutionFact(op_id=op_id) if changes is None else ExecutionFact(op_id=op_id, **changes)
    return facts


__all__ = ["ExecutionFact", "execution_facts_for_plan_rows"]
