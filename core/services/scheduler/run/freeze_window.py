from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple, Union

from .freeze_window_prefixes import (
    group_seed_operations_by_batch,
    prefix_op_ids_for_anchors,
    rows_in_window,
    window_anchors_by_batch,
)
from .freeze_window_seed_rows import (
    build_seed_results as _build_seed_results,
)
from .freeze_window_seed_rows import (
    cache_seed_for_prefix as _cache_seed_for_prefix,
)

_FREEZE_DISABLED_CONFIG_DISABLED = "config_disabled"
_FREEZE_DISABLED_NO_PREVIOUS_VERSION = "no_previous_version"
_FREEZE_DISABLED_NO_RESCHEDULABLE_OPERATIONS = "no_reschedulable_operations"
_FREEZE_DISABLED_NO_PREVIOUS_SCHEDULE_ROWS = "no_previous_schedule_rows"
_FREEZE_DISABLED_NO_FREEZABLE_PREFIX = "no_freezable_prefix"


@dataclass(frozen=True)
class FreezeWindowOutcome:
    """一次不重排时段冻结求值的不可变定型结果。

    ``frozen_op_ids`` 与 ``seed_results`` 仅含由本次不重排时段保留的原安排（不含合并外协实际派生种子）；
    ``enabled`` / ``applied`` 均由源事实派生，不再作为独立字段存储。
    """

    hold_window: Optional[Tuple[datetime, datetime]] = None
    days: int = 0
    frozen_op_ids: FrozenSet[int] = frozenset()
    seed_results: Tuple[Dict[str, Any], ...] = ()
    disabled_reason: Optional[str] = None
    skipped_batch_ids: Tuple[str, ...] = ()

    @property
    def enabled(self) -> bool:
        return self.hold_window is not None

    @property
    def applied(self) -> bool:
        return bool(self.frozen_op_ids)


NOT_HELD = FreezeWindowOutcome()
DISABLED_BY_CONFIG = FreezeWindowOutcome(disabled_reason=_FREEZE_DISABLED_CONFIG_DISABLED)


@dataclass(frozen=True)
class _FreezeSeedScope:
    hold_window: Tuple[datetime, datetime]
    days: int
    read_start: datetime
    seed_operations_by_batch: Dict[str, List[Any]]
    op_by_id: Dict[int, Any]
    op_ids_all: List[int]


def _disabled_outcome(
    *,
    reason: str,
    hold_window: Tuple[datetime, datetime],
    days: int,
    skipped_batch_ids: Tuple[str, ...] = (),
) -> FreezeWindowOutcome:
    return FreezeWindowOutcome(
        hold_window=hold_window,
        days=days,
        frozen_op_ids=frozenset(),
        seed_results=(),
        disabled_reason=reason,
        skipped_batch_ids=skipped_batch_ids,
    )


def _hold_window_days(
    hold_window: Tuple[datetime, datetime], start_dt: datetime, prev_version: int
) -> Tuple[int, Optional[str]]:
    """调用方指定时段已满足 start_dt <= hold_window[0] < hold_window[1]；天数只给诊断字段一个正数口径。"""
    days = int(math.ceil((hold_window[1] - start_dt).total_seconds() / 86400))
    if prev_version <= 0:
        return days, _FREEZE_DISABLED_NO_PREVIOUS_VERSION
    return days, None


def _prepare_freeze_seed_scope(
    *,
    prev_version: int,
    start_dt: datetime,
    seed_operations: List[Any],
    hold_window: Optional[Tuple[datetime, datetime]],
) -> Union[_FreezeSeedScope, FreezeWindowOutcome]:
    if hold_window is None:
        return DISABLED_BY_CONFIG
    days, reason = _hold_window_days(hold_window, start_dt, prev_version)
    if reason is not None:
        return _disabled_outcome(reason=reason, hold_window=hold_window, days=days)

    seed_operations_by_batch = group_seed_operations_by_batch(seed_operations)
    op_by_id: Dict[int, Any] = {int(op.id): op for op in seed_operations}
    op_ids_all = sorted(op_by_id)
    if not op_ids_all:
        return _disabled_outcome(
            reason=_FREEZE_DISABLED_NO_RESCHEDULABLE_OPERATIONS,
            hold_window=hold_window,
            days=days,
        )

    return _FreezeSeedScope(
        hold_window=hold_window,
        days=days,
        read_start=start_dt,
        seed_operations_by_batch=seed_operations_by_batch,
        op_by_id=op_by_id,
        op_ids_all=op_ids_all,
    )


def _load_previous_schedule_for_freeze(
    *,
    scope: _FreezeSeedScope,
    prev_version: int,
    schedule_rows_reader: Any,
) -> Optional[Dict[int, Dict[str, Any]]]:
    """{工序: 上一版排程行}：读取器只返回 op_ids 里的工序在这一版的行，同一版同一工序只有一行（Schedule(version, op_id) 唯一）。"""
    rows = schedule_rows_reader(
        version=prev_version,
        op_ids=scope.op_ids_all,
        start_time=scope.read_start,
        end_time=scope.hold_window[1],
    )
    schedule_map = {row["op_id"]: row for row in rows}
    if not schedule_map:
        return None
    return schedule_map


def _apply_freeze_prefixes(
    *,
    scope: _FreezeSeedScope,
    schedule_map: Dict[int, Dict[str, Any]],
    seed_tmp: Dict[int, Dict[str, Any]],
    point_validator: Any,
) -> Tuple[Set[int], Tuple[str, ...]]:
    frozen_op_ids: Set[int] = set()
    skipped_batch_ids: List[str] = []
    anchors_lookup = window_anchors_by_batch(
        rows_in_window(scope.hold_window[0], scope.hold_window[1], schedule_map), scope.op_by_id
    )

    for bid, anchors in anchors_lookup.items():
        prefix = prefix_op_ids_for_anchors(scope.seed_operations_by_batch[bid], anchors)
        if any(oid not in schedule_map for oid in prefix):
            # 前道原安排不在冻结窗口里（窗口前还没报工，或者没排过）的批次整批不冻结、照常重排，
            # 由调用方事先提醒；窗口内读到的行本身没有坏，不整次拒绝。
            skipped_batch_ids.append(bid)
            continue

        _cache_seed_for_prefix(
            prefix=prefix,
            schedule_map=schedule_map,
            op_by_id=scope.op_by_id,
            seed_tmp=seed_tmp,
            point_validator=point_validator,
        )

        for oid in prefix:
            frozen_op_ids.add(int(oid))

    return frozen_op_ids, tuple(skipped_batch_ids)


def build_freeze_window_seed(
    *,
    prev_version: int,
    start_dt: datetime,
    reschedulable_operations: List[Any],
    point_validator: Any,
    schedule_rows_reader: Any,
    hold_window: Optional[Tuple[datetime, datetime]] = None,
) -> FreezeWindowOutcome:
    """上一版计划在不重排时段里要原样保留的原安排；零工时原安排的依据由 point_validator 核对，对不上即拒绝。

    前道原安排不在窗口里的批次不冻结、记进结果的 ``skipped_batch_ids``。
    hold_window=(开始, 结束) 时：和这段时间重叠的原安排保留，同批次排在前面的
    从 start_dt 起读到的原安排一起保留；为 None 时不保留。
    """
    normalized_prev = int(prev_version)
    prepared = _prepare_freeze_seed_scope(
        prev_version=normalized_prev,
        start_dt=start_dt,
        seed_operations=reschedulable_operations,
        hold_window=hold_window,
    )
    if isinstance(prepared, FreezeWindowOutcome):
        return prepared
    scope = prepared

    schedule_map = _load_previous_schedule_for_freeze(
        scope=scope,
        prev_version=normalized_prev,
        schedule_rows_reader=schedule_rows_reader,
    )
    if schedule_map is None:
        return _disabled_outcome(
            reason=_FREEZE_DISABLED_NO_PREVIOUS_SCHEDULE_ROWS,
            hold_window=scope.hold_window,
            days=scope.days,
        )

    seed_tmp: Dict[int, Dict[str, Any]] = {}
    frozen_op_ids, skipped_batch_ids = _apply_freeze_prefixes(
        scope=scope,
        schedule_map=schedule_map,
        seed_tmp=seed_tmp,
        point_validator=point_validator,
    )
    if not frozen_op_ids:
        # 一个前缀都没冻住（如前道原安排不在冻结窗口里的批次全被跳过），补上 reason，保住"disabled 必带可查原因"的诊断口径。
        return _disabled_outcome(
            reason=_FREEZE_DISABLED_NO_FREEZABLE_PREFIX,
            hold_window=scope.hold_window,
            days=scope.days,
            skipped_batch_ids=skipped_batch_ids,
        )

    seed_results = _build_seed_results(frozen_op_ids, op_by_id=scope.op_by_id, seed_tmp=seed_tmp)
    return FreezeWindowOutcome(
        hold_window=scope.hold_window,
        days=scope.days,
        frozen_op_ids=frozenset(frozen_op_ids),
        seed_results=tuple(seed_results),
        disabled_reason=None,
        skipped_batch_ids=skipped_batch_ids,
    )
