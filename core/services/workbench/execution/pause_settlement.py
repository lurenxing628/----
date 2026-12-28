"""Pure pause & finish-estimate settlement shared by report preview and commit."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Callable, Collection, Dict, FrozenSet, List, Mapping, NoReturn, Optional, Sequence, Tuple

from core.models.enums import ExecutionPauseClosedKind
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_execution import ExecutionProjection, OperationOpenPause
from data.repositories.operation_execution_progress_repo import OperationExecutionProgressRepository

PINNED_REOPEN_MESSAGE = "撤销或更正这笔报工后该工序将恢复暂停状态，但所在批次已钉死；请先解除批次钉死后再操作。"


@dataclass(frozen=True)
class OperationPauseSettlement:
    """单道工序的确定性暂停/预计完工落库动作与结算后投影字段。"""

    operation_ref: str
    close_pause_ref: Optional[str]
    close_kind: Optional[str]
    reopen_pause_ref: Optional[str]
    cancel_all_pauses: bool
    clear_finish_estimate: bool
    after_open_pause: Optional[OperationOpenPause]
    after_finish_estimate: Optional[str]
    after_has_effective_pause: bool

    @property
    def has_writes(self) -> bool:
        return (
            self.close_pause_ref is not None
            or self.reopen_pause_ref is not None
            or self.cancel_all_pauses
            or self.clear_finish_estimate
        )


@dataclass(frozen=True)
class PauseSettlement:
    """整批报工在准备阶段算出的确定性暂停结算，预览与提交共用同一份结果。"""

    by_op: Dict[str, OperationPauseSettlement]

    @property
    def has_writes(self) -> bool:
        return bool(self.by_op)


EMPTY_PAUSE_SETTLEMENT = PauseSettlement({})


def _open_pause_dto(pause: Mapping[str, Any]) -> OperationOpenPause:
    return OperationOpenPause(
        pause_ref=pause["pause_ref"],
        paused_at=pause["paused_at"],
        reason=pause["reason"],
    )


def settle_operation_pause(
    before: ExecutionProjection,
    after: ExecutionProjection,
    latest_pause: Optional[Mapping[str, Any]],
) -> OperationPauseSettlement:
    """100% 纯计算单道工序的暂停关闭/恢复/取消与预计完工清理，不查库、不混入批次钉死判定。"""
    close_pause_ref: Optional[str] = None
    close_kind: Optional[str] = None
    reopen_pause_ref: Optional[str] = None
    cancel_all_pauses = False
    after_open_pause: Optional[OperationOpenPause] = None
    after_has_effective_pause = latest_pause is not None

    if not after.reports:
        if latest_pause is not None:
            cancel_all_pauses = True
            after_has_effective_pause = False
    elif after.execution_state == "complete":
        if latest_pause is not None and latest_pause["closed_kind"] is None:
            close_pause_ref = latest_pause["pause_ref"]
            close_kind = ExecutionPauseClosedKind.COMPLETED.value
    elif latest_pause is not None:
        paused_at = latest_pause["paused_at"]
        closed_kind = latest_pause["closed_kind"]
        if closed_kind is None:
            starts_before = {report.report_ref: report.actual_start for report in before.reports}
            introduced_start = any(
                report.actual_start is not None
                and report.actual_start >= paused_at
                and starts_before.get(report.report_ref) != report.actual_start
                for report in after.reports
            )
            if introduced_start:
                close_pause_ref = latest_pause["pause_ref"]
                close_kind = ExecutionPauseClosedKind.RESUMED.value
            else:
                after_open_pause = _open_pause_dto(latest_pause)
        else:
            has_post_pause_start = any(
                report.actual_start is not None and report.actual_start >= paused_at for report in after.reports
            )
            if not has_post_pause_start:
                reopen_pause_ref = latest_pause["pause_ref"]
                after_open_pause = _open_pause_dto(latest_pause)

    estimate = after.finish_estimate
    clear_estimate = estimate is not None and (
        not after.reports or after.execution_state == "complete" or after_open_pause is not None
    )
    return OperationPauseSettlement(
        operation_ref=after.operation_ref,
        close_pause_ref=close_pause_ref,
        close_kind=close_kind,
        reopen_pause_ref=reopen_pause_ref,
        cancel_all_pauses=cancel_all_pauses,
        clear_finish_estimate=clear_estimate,
        after_open_pause=after_open_pause,
        after_finish_estimate=None if clear_estimate else estimate,
        after_has_effective_pause=after_has_effective_pause,
    )


def raise_pinned_reopen(*, row_number: Optional[int] = None) -> NoReturn:
    """已确认结算会恢复暂停让机且所在批次已钉死时，抛 409 constraint_conflict。"""
    raise WorkbenchCommandRejected(
        "constraint_conflict",
        PINNED_REOPEN_MESSAGE,
        409,
        row_number=row_number,
    )


def apply_settlement_to_projection(
    after: ExecutionProjection, settlement: OperationPauseSettlement
) -> ExecutionProjection:
    """将纯结算得到的 ``open_pause``、``finish_estimate`` 与 ``has_effective_pause`` 投影到预览 ``after``。"""
    if (
        settlement.after_open_pause == after.open_pause
        and settlement.after_finish_estimate == after.finish_estimate
        and settlement.after_has_effective_pause == after.has_effective_pause
    ):
        return after
    return replace(
        after,
        open_pause=settlement.after_open_pause,
        finish_estimate=settlement.after_finish_estimate,
        has_effective_pause=settlement.after_has_effective_pause,
    )


def settle_batch_pauses(
    pinned_batch_ids: Callable[[Tuple[str, ...]], FrozenSet[str]],
    facts: Mapping[str, Any],
    before_projections: Mapping[str, ExecutionProjection],
    projections: Mapping[str, ExecutionProjection],
    *,
    fact_ops: Collection[str],
    steps_by_op: Mapping[str, Sequence[Any]],
) -> PauseSettlement:
    """对整批涉及执行事实变化的工序单遍算出纯暂停与预计完工结算，仅汇集恢复候选批次经 ``pinned_batch_ids`` 一次读钉死。"""
    latest_pauses = facts["latest_pauses"]
    finish_estimates = facts["finish_estimates"]
    by_op: Dict[str, OperationPauseSettlement] = {}
    reopen_ops: List[str] = []
    for op_ref in steps_by_op:
        if op_ref not in fact_ops or (op_ref not in latest_pauses and op_ref not in finish_estimates):
            continue
        item = settle_operation_pause(before_projections[op_ref], projections[op_ref], latest_pauses.get(op_ref))
        if item.reopen_pause_ref is not None:
            reopen_ops.append(op_ref)
        if item.has_writes:
            by_op[op_ref] = item

    if reopen_ops:
        reopen_batch_ids = tuple(dict.fromkeys(facts["operations"][op_ref]["batch_id"] for op_ref in reopen_ops))
        pinned_batches = pinned_batch_ids(reopen_batch_ids)
        if pinned_batches:
            for op_ref in reopen_ops:
                if facts["operations"][op_ref]["batch_id"] in pinned_batches:
                    raise_pinned_reopen(row_number=steps_by_op[op_ref][-1].row_number)
    return PauseSettlement(by_op) if by_op else EMPTY_PAUSE_SETTLEMENT


def apply_pause_settlement(conn, settlement: PauseSettlement, *, now: datetime) -> None:
    """在报工命令外层写事务内按已算出的 ``PauseSettlement`` 确定性落库，不再回查库。"""
    if not conn.in_transaction:
        raise RuntimeError("暂停结算必须由报工命令的外层写事务持有。")
    if not settlement.has_writes:
        return
    repo = OperationExecutionProgressRepository(conn)
    now_text = now.replace(microsecond=0).isoformat(timespec="seconds")
    clear_ops = []
    for item in settlement.by_op.values():
        if item.cancel_all_pauses:
            repo.cancel_effective_pauses(item.operation_ref, closed_at=now_text)
        elif item.close_pause_ref is not None and item.close_kind is not None:
            repo.close_pause(item.close_pause_ref, closed_at=now_text, closed_kind=item.close_kind)
        elif item.reopen_pause_ref is not None:
            repo.reopen_pause(item.reopen_pause_ref)
        if item.clear_finish_estimate:
            clear_ops.append(item.operation_ref)
    if clear_ops:
        repo.delete_finish_estimates(clear_ops)
