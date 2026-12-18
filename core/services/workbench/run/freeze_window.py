"""不重排时段：从上一版在用底盘里选出这次要原样保留的原安排前缀。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Set, Tuple

from core.shared.local_datetime import datetime_to_us

from .baseline_retention_seeds import (
    FREEZE_WINDOW_SEED_SOURCE,
    materialize_baseline_retention_seeds,
)


@dataclass(frozen=True)
class FreezeWindowOutcome:
    """一次不重排时段冻结求值的不可变定型结果。

    ``frozen_op_ids`` 与 ``seed_results`` 仅含由本次不重排时段保留的原安排（不含合并外协实际派生种子）。
    """

    hold_window: Optional[Tuple[datetime, datetime]] = None
    frozen_op_ids: FrozenSet[int] = frozenset()
    seed_results: Tuple[Dict[str, Any], ...] = ()
    skipped_batch_ids: Tuple[str, ...] = ()


NOT_HELD = FreezeWindowOutcome()


def _prefix_op_ids_for_anchors(operations: List[Any], anchors: Dict[Optional[str], int]) -> List[int]:
    """窗口里的工序加上它们的前道。不分件的批次就是工序号不超过窗口里最大号的全部工序；
    分件批次里，分件工序只跟同一件和共同工序走，另一件排在后面的工序不算前道（与排产计算的分件前后关系一致）。"""
    # BatchOperation.batch_id/seq are required (core/models/batch_operation.py; NOT NULL in schema).
    top = max(anchors.values())
    common_bound = max(
        (op.seq for op in operations if op.piece_id is None and op.seq <= top),
        default=anchors.get(None, 0),
    )
    return [
        int(op.id)
        for op in operations
        if op.seq <= (top if op.piece_id is None else max(common_bound, anchors.get(op.piece_id, 0)))
    ]


def build_freeze_window_seed(
    *,
    start_dt: datetime,
    reschedulable_operations: List[Any],
    plan_rows: Mapping[int, Mapping[str, Any]],
    hold_window: Tuple[datetime, datetime],
) -> FreezeWindowOutcome:
    """从给定的基准排程行映射 ``plan_rows`` 中选出不重排时段要原样保留的原安排；零工时原安排直接由原行构造点事件见证。

    前道原安排不在窗口里的批次不冻结、记进结果的 ``skipped_batch_ids``。
    hold_window=(开始, 结束) 是这次实际生效的时段：和这段时间重叠的原安排保留，同批次排在前面的
    从 start_dt 起读到的原安排一起保留。没有上一版或不设时段由调用方（``input_runtime.retained_from_plan_rows``）
    直接判定，不进这里。
    """
    # 调用方指定时段已满足 start_dt <= hold_window[0] < hold_window[1]。
    if not reschedulable_operations:
        return FreezeWindowOutcome(hold_window=hold_window)

    read_low = datetime_to_us(start_dt)
    win_low = datetime_to_us(hold_window[0])
    win_high = datetime_to_us(hold_window[1])
    op_by_id: Dict[int, Any] = {}
    ops_by_batch: Dict[str, List[Any]] = {}
    eligible_rows: Dict[int, Mapping[str, Any]] = {}
    anchors_by_batch: Dict[str, Dict[Optional[str], int]] = {}
    for op in reschedulable_operations:
        op_id = op.id
        op_by_id[op_id] = op
        ops_by_batch.setdefault(op.batch_id, []).append(op)
        row = plan_rows.get(op_id)
        if row is None:
            continue
        begin_us, finish_us = row["start_us"], row["end_us"]
        if begin_us < win_high and (finish_us > read_low or begin_us == finish_us == read_low):
            eligible_rows[op_id] = row
            if finish_us > win_low or (begin_us == finish_us >= win_low):
                pieces = anchors_by_batch.setdefault(op.batch_id, {})
                piece = op.piece_id
                prev_seq = pieces.get(piece)
                if prev_seq is None or op.seq > prev_seq:
                    pieces[piece] = op.seq

    if not eligible_rows:
        return FreezeWindowOutcome(hold_window=hold_window)

    frozen_op_ids: Set[int] = set()
    skipped_batch_ids: List[str] = []
    for bid, anchors in anchors_by_batch.items():
        prefix = _prefix_op_ids_for_anchors(ops_by_batch[bid], anchors)
        if any(oid not in eligible_rows for oid in prefix):
            # 前道原安排不在冻结窗口里（窗口前还没报工，或者没排过）的批次整批不冻结、照常重排，
            # 由调用方事先提醒；窗口内读到的行本身没有坏，不整次拒绝。
            skipped_batch_ids.append(bid)
            continue
        frozen_op_ids.update(prefix)

    skipped_tuple = tuple(sorted(skipped_batch_ids))
    if not frozen_op_ids:
        # 一个前缀都没冻住（如前道原安排不在冻结窗口里的批次全被跳过）：只带上被跳过的批次。
        return FreezeWindowOutcome(hold_window=hold_window, skipped_batch_ids=skipped_tuple)

    seed_results = materialize_baseline_retention_seeds(
        frozen_op_ids,
        plan_rows=eligible_rows,
        op_by_id=op_by_id,
        seed_source=FREEZE_WINDOW_SEED_SOURCE,
    )
    return FreezeWindowOutcome(
        hold_window=hold_window,
        frozen_op_ids=frozenset(frozen_op_ids),
        seed_results=tuple(seed_results),
        skipped_batch_ids=skipped_tuple,
    )
