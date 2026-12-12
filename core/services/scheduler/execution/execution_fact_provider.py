from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Mapping, Optional, Tuple

from core.models.operation_execution_scope import EXECUTION_STATUS_NOT_STARTED
from core.services.execution.ledger_reader import AdmittedExecutionProjections

from .execution_ledger_adapter import adapt_ledger_facts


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
    disposition_kind: Optional[str] = None
    continuation_tail_start: Optional[datetime] = None
    continuation_eta: Optional[datetime] = None
    pause_release_at: Optional[datetime] = None
    slot_quantity: Optional[int] = None
    first_actual_start: Optional[datetime] = None
    open_pause_ref: Optional[str] = None

    @property
    def execution_resource_segments(self) -> Tuple[Tuple[datetime, datetime, str, str], ...]:
        """本厂已报工工序全部正时长历史段向求解器、修订签名与约束边界投影的四元组视图（零时长点事件为 ``()``）。"""
        return tuple(
            (start, end, machine_id, operator_id)
            for start, end, machine_id, operator_id, _ in self.execution_frozen_segments
        )

    def __post_init__(self) -> None:
        if not self.state_revision:
            object.__setattr__(self, "state_revision", f"{self.op_id}:0:0")


class ExecutionFactProvider:
    """读取现场执行事实。

    具体计划页和重排保护必须按计划身份读取。
    """

    def __init__(self, *, ledger: Any):
        self.ledger = ledger

    def facts_by_op_id_for_plan_rows(
        self,
        plan_rows: Mapping[int, Mapping[str, Any]],
        *,
        operations: Mapping[int, Mapping[str, Any]],
        execution_projections: AdmittedExecutionProjections,
        evaluated_at: datetime,
    ) -> Dict[int, ExecutionFact]:
        """``plan_rows`` 是一版计划按工序主键、每道一行的排程行（``ActiveChassis.plan_rows``），``operations`` 是调用方
        读源里的 ``BatchOperations``（按工序主键索引）：直接按该行适配台账后按同一工序主键交回。"""
        adapted = adapt_ledger_facts(
            self.ledger,
            plan_rows,
            operations=operations,
            execution_projections=execution_projections,
            evaluated_at=evaluated_at,
        )
        facts: Dict[int, ExecutionFact] = {}
        for op_id, row in plan_rows.items():
            projection, changes = adapted[op_id]
            if changes is not None:
                facts[op_id] = ExecutionFact(
                    op_id=op_id,
                    batch_id=row["batch_id"],
                    schedule_version=row["version"],
                    schedule_id=row["schedule_id"],
                    target_quantity=projection.target_quantity,
                    quantity_basis=projection.target_basis,
                    **changes,
                )
            else:
                facts[op_id] = ExecutionFact(
                    op_id=op_id,
                    batch_id=row["batch_id"],
                    schedule_version=row["version"],
                    schedule_id=row["schedule_id"],
                    target_quantity=projection.target_quantity,
                    quantity_basis=projection.target_basis,
                    open_pause_ref=None if projection.open_pause is None else projection.open_pause.pause_ref,
                )
        return facts


__all__ = ["ExecutionFact", "ExecutionFactProvider"]
