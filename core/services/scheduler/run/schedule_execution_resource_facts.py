from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Tuple

from core.services.execution.ledger_reader import AdmittedExecutionProjections
from core.services.scheduler.execution.execution_fact_provider import ExecutionFact, ExecutionFactProvider
from core.services.scheduler.execution.execution_snapshot import (
    ExecutionSnapshot,
    build_execution_snapshot,
)


def collect_resource_execution_facts(
    *, prev_version: int,
    execution_projections: AdmittedExecutionProjections,
    capture, ledger: Any,
    evaluated_at: datetime,
) -> Tuple[Dict[int, ExecutionFact], ExecutionSnapshot]:
    facts = ExecutionFactProvider(ledger=ledger).facts_by_op_id_for_plan_rows(
        capture.active_chassis_scope(prev_version).plan_rows,
        operations=capture.index("BatchOperations", "id"),
        execution_projections=execution_projections,
        evaluated_at=evaluated_at,
    )
    return facts, build_execution_snapshot(facts)
