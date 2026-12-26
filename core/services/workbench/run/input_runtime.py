"""一次排产从在用底盘物化的保留安排（``RetainedArrangements``）。"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import AbstractSet, Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

from core.models.workbench_execution import ExecutionProjection

from .baseline_retention_seeds import build_pinned_batch_seeds
from .freeze_window import NOT_HELD, FreezeWindowOutcome, build_freeze_window_seed


@dataclass(frozen=True)
class RetainedArrangements:
    """一次排产检查/业务准备从在用底盘物化的保留安排：钉死批次种子 + 不重排时段冻结结果（无重叠，钉死优先）。"""

    pinned_op_ids: FrozenSet[int] = frozenset()
    pinned_seed_results: Tuple[Dict[str, Any], ...] = ()
    freeze: FreezeWindowOutcome = NOT_HELD
    seed_results: Tuple[Dict[str, Any], ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.pinned_seed_results:
            merged = self.freeze.seed_results
        elif not self.freeze.seed_results:
            merged = self.pinned_seed_results
        else:
            merged = tuple(
                sorted(
                    (*self.pinned_seed_results, *self.freeze.seed_results),
                    key=lambda row: (row["start_time"], row["op_id"]),
                )
            )
        object.__setattr__(self, "seed_results", merged)

    @property
    def retained_op_ids(self) -> FrozenSet[int]:
        return self.pinned_op_ids | self.freeze.frozen_op_ids


def retained_from_plan_rows(
    *,
    operations: Sequence[Any],
    operation_refs: Mapping[int, str],
    execution_projections: Mapping[str, ExecutionProjection],
    closed_out_op_ids: AbstractSet[int],
    pinned_batch_ids: FrozenSet[str],
    pin_rows_by_op_id: Mapping[int, Mapping[str, Any]],
    window_rows_by_op_id: Optional[Mapping[int, Mapping[str, Any]]],
    start_dt: datetime,
    hold_window: Optional[Tuple[datetime, datetime]],
) -> RetainedArrangements:
    """从给定的钉死行映射与不重排时段行映射物化保留安排：钉死批次优先（仅未结案且未报工成员），
    其余未钉死未结案批次在完整工序图上保留已报工汇合点的拓扑传导求冻结前缀，再仅对未报工成员生成冻结锚点与种子。
    ``hold_window`` 为 ``None``（不设时段）或 ``window_rows_by_op_id`` 为 ``None``（无可用基准版本）时窗口为 ``NOT_HELD``。"""
    if not pinned_batch_ids and (hold_window is None or window_rows_by_op_id is None):
        return RetainedArrangements(freeze=NOT_HELD)
    # 调用方交来的都是同一捕获里的活工序，永久身份直接按主键索引；一趟划分为钉死未报工、未钉死完整工序与可冻结集合。
    pinned_ops: List[Any] = []
    unpinned_ops: List[Any] = []
    freezable_op_ids: Set[int] = set()
    for op in operations:
        if op.id in closed_out_op_ids:
            continue
        reported = bool(execution_projections[operation_refs[op.id]].reports)
        if op.batch_id in pinned_batch_ids:
            if not reported:
                pinned_ops.append(op)
        else:
            unpinned_ops.append(op)
            if not reported:
                freezable_op_ids.add(op.id)
    if pinned_ops:
        pinned_op_ids, pinned_seeds = build_pinned_batch_seeds(pinned_ops, plan_rows=pin_rows_by_op_id)
    else:
        pinned_op_ids, pinned_seeds = frozenset(), []
    if hold_window is None or window_rows_by_op_id is None:
        freeze = NOT_HELD
    else:
        freeze = build_freeze_window_seed(
            start_dt=start_dt,
            operations=unpinned_ops,
            freezable_op_ids=freezable_op_ids,
            plan_rows=window_rows_by_op_id,
            hold_window=hold_window,
        )
    return RetainedArrangements(
        pinned_op_ids=pinned_op_ids,
        pinned_seed_results=tuple(pinned_seeds),
        freeze=freeze,
    )


def retained_arrangements(
    *,
    facts,
    prev_version: int,
    start_dt: datetime,
    operations: Sequence[Any],
    execution_projections: Mapping[str, ExecutionProjection],
    closed_out_op_ids: AbstractSet[int],
    pinned_batch_ids: FrozenSet[str],
    hold_window,
) -> RetainedArrangements:
    """从存活底盘原行先选出必须保留的原预约集合：先扣减已结案与已报工（由执行处置接管）成员，再认钉死批次优先、
    其余未钉死批次按不重排时段筛选前缀；齐套、停机、资源与前后道在选中后逐一复核。"""
    if prev_version <= 0 or (not pinned_batch_ids and hold_window is None):
        return RetainedArrangements(freeze=NOT_HELD)
    plan_rows = facts.active_chassis_scope(prev_version).plan_rows
    return retained_from_plan_rows(
        operations=operations,
        operation_refs=facts.operation_refs,
        execution_projections=execution_projections,
        closed_out_op_ids=closed_out_op_ids,
        pinned_batch_ids=pinned_batch_ids,
        pin_rows_by_op_id=plan_rows,
        window_rows_by_op_id=None if hold_window is None else plan_rows,
        start_dt=start_dt,
        hold_window=hold_window,
    )


def resolve_retained_arrangements(
    held: Optional[RetainedArrangements],
    *,
    facts,
    prev_version: int,
    start_dt: datetime,
    operations: Sequence[Any],
    execution_projections: Mapping[str, ExecutionProjection],
    closed_out_op_ids: AbstractSet[int],
    pinned_batch_ids: FrozenSet[str],
    hold_window,
) -> RetainedArrangements:
    """复用上游已物化的保留安排，或在无预检交接时统一从存活底盘物化一次。"""
    if held is None:
        return retained_arrangements(
            facts=facts,
            prev_version=prev_version,
            start_dt=start_dt,
            operations=operations,
            execution_projections=execution_projections,
            closed_out_op_ids=closed_out_op_ids,
            pinned_batch_ids=pinned_batch_ids,
            hold_window=hold_window,
        )
    return held
