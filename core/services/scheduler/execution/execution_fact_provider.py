from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from core.models.operation_execution_scope import EXECUTION_STATUS_NOT_STARTED, OperationExecutionScope
from core.services.execution.ledger_reader import AdmittedExecutionProjections, ExecutionLedgerReadScope

from .execution_ledger_adapter import adapt_ledger_facts
from .operation_execution_scope_read import scopes_by_op_id_for_plan_rows


@dataclass(frozen=True)
class ExecutionFact:
    op_id: int
    batch_id: Optional[str]
    actual_status: str = EXECUTION_STATUS_NOT_STARTED
    actual_start_time: Optional[datetime] = None
    actual_end_time: Optional[datetime] = None
    actual_machine_id: Optional[str] = None
    actual_operator_id: Optional[str] = None
    state_revision: str = ""
    schedule_version: Optional[int] = None
    schedule_id: Optional[int] = None
    ledger_operation_ref: Optional[str] = None
    ledger_execution_state: Optional[str] = None
    remaining_quantity: Optional[int] = None
    target_quantity: Optional[int] = None
    quantity_basis: Optional[str] = None
    execution_protection_reasons: Tuple[str, ...] = ()
    entry_report_ref: Optional[str] = None
    exit_report_ref: Optional[str] = None
    execution_frozen_segments: Tuple[Tuple[datetime, datetime, str, str, str], ...] = ()

    @property
    def execution_resource_segments(self) -> Tuple[Tuple[datetime, datetime, str, str], ...]:
        """多段自制实占向求解器、修订签名与约束边界投影的四元组视图（单段及点事件为 ``()``）。"""
        if len(self.execution_frozen_segments) <= 1:
            return ()
        return tuple(
            (start, end, machine_id, operator_id)
            for start, end, machine_id, operator_id, _ in self.execution_frozen_segments
        )

    def __post_init__(self) -> None:
        if not self.state_revision:
            object.__setattr__(self, "state_revision", f"{self.op_id}:0:0")


def _initial_fact(scope: OperationExecutionScope) -> ExecutionFact:
    return ExecutionFact(
        op_id=scope.op_id,
        batch_id=scope.batch_id,
        schedule_version=scope.schedule_version,
        schedule_id=scope.schedule_id,
    )


class ExecutionFactProvider:
    """读取现场执行事实。

    具体计划页和重排保护必须按计划身份读取。
    """

    def __init__(self, *, ledger: ExecutionLedgerReadScope):
        self.ledger = ledger

    def facts_by_scope(
        self, scopes: Sequence[OperationExecutionScope], *,
        execution_projections: AdmittedExecutionProjections,
    ) -> Dict[OperationExecutionScope, ExecutionFact]:
        normalized = list(dict.fromkeys(scopes))
        facts = {scope: _initial_fact(scope) for scope in normalized}
        return adapt_ledger_facts(self.ledger, facts, execution_projections=execution_projections)

    def facts_by_op_id_for_plan_rows(
        self,
        rows: Sequence[Mapping[str, Any]],
        *,
        execution_projections: AdmittedExecutionProjections,
    ) -> Dict[int, ExecutionFact]:
        scopes_by_op_id = scopes_by_op_id_for_plan_rows(rows)
        facts_by_scope = self.facts_by_scope(
            list(scopes_by_op_id.values()),
            execution_projections=execution_projections,
        )
        return {op_id: facts_by_scope[scope] for op_id, scope in scopes_by_op_id.items()}


__all__ = ["ExecutionFact", "ExecutionFactProvider"]
