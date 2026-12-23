"""Batch adapter for the unique ledger; no execution quantity arithmetic here."""

from types import MappingProxyType
from typing import Any, Collection, Mapping

from core.services.execution.ledger_reader import project_loaded_fact_map
from core.services.execution.projection import project_execution
from core.services.workbench.execution.ledger import ExecutionLedgerService

EMPTY_EXECUTION_SNAPSHOT: Mapping[str, Any] = MappingProxyType(
    {"facts": MappingProxyType({"operations": MappingProxyType({}), "plan": None})}
)


def load_execution(conn, operation_refs: Collection[str]) -> Mapping[str, Any]:
    """Read all ledger inputs inside the batch caller's read transaction."""
    if not operation_refs:
        return EMPTY_EXECUTION_SNAPSHOT
    ledger = ExecutionLedgerService(conn)
    with ledger.read_snapshot() as scope:
        return {"facts": ledger.load(scope, operation_refs, include_history=False)}


def project_execution_snapshot(raw):
    """The ledger projector consumes captured inputs and performs no SQL."""
    # load 已拒绝缺失的工序，project_loaded_fact_map 直接按工序键投影载入的工序，这里不再重复核对集合。
    # BatchFacts already includes every projection; global plan/ledger clocks add no
    # batch fact and would invalidate it when an unrelated historical plan changes.
    return {"projections": project_loaded_fact_map(raw["facts"]).by_ref}


def copied_execution(row, quantity, plan_identity):
    """复制出的新工序：身份有效（这行会真实插入）、还没有报工、也没排进计划，目标数量按新批次。"""
    operation = {**row, "operation_ref": None, "identity_active": 1, "batch_quantity": quantity}
    return project_execution(
        operation,
        [],
        current_task_ref=None,
        comparison_task_ref=None,
        plan_identity=plan_identity,
        open_pause=None,
        finish_estimate=None,
        has_effective_pause=False,
    )


def operation_progress(execution):
    """工序进度只认唯一台账：四态 ``execution_state`` 与是否完工。详情工序与列表摘要共用，``batch_progress`` 只读这两项。"""
    state = execution.execution_state
    return {"execution_state": state, "completed": state == "complete"}


def operation_execution_fields(execution):
    """详情工序的执行情况：完整台账投影、进度两项，以及台账给出的数据质量与缺口。"""
    return {
        "execution": execution.to_dict(),
        **operation_progress(execution),
        "data_quality": execution.data_quality,
        "data_gaps": execution.data_gaps,
    }


def batch_progress(operations):
    """批次状态由工序台账归约成三态，与批次 Stage-1 SQL 的 ``done_cnt`` / ``derived_status`` 同构：
    有工序且全部台账完工为 ``completed``，任一工序已有报工为 ``processing``，其余（含没有工序的空批）为 ``pending``。"""
    done = sum(op["completed"] for op in operations)
    if operations and done == len(operations):
        return done, True, "completed"
    if any(op["execution_state"] != "unreported" for op in operations):
        return done, False, "processing"
    return done, False, "pending"
