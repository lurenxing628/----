from __future__ import annotations

from typing import AbstractSet, Iterable, List, Mapping, Optional, Tuple, cast

from core.algorithm_contracts.resource_pool import ResourcePool
from core.algorithm_contracts.types import OpForScheduleAlgo
from core.algorithm_contracts.value_domains import INTERNAL, MERGED
from core.algorithm_runtime.piece_input import external_group_key

from .id_policy import make_operation_node_id
from .types import OperationGraphNode


def build_operation_nodes_from_rows(
    rows: Iterable[OpForScheduleAlgo],
    *,
    required_hours_by_op_id: Mapping[int, float],
    resource_pool: ResourcePool,
    frozen_op_ids: AbstractSet[int],
) -> List[OperationGraphNode]:
    return [
        _build_operation_node(
            row,
            required_hours_by_op_id=required_hours_by_op_id,
            resource_pool=resource_pool,
            frozen_op_ids=frozen_op_ids,
        )
        for row in rows
    ]


def _external_group_key(row: OpForScheduleAlgo) -> Optional[Tuple[str, ...]]:
    if row.source == INTERNAL or row.ext_merge_mode != MERGED:
        return None
    return external_group_key(row)


def _build_operation_node(
    row: OpForScheduleAlgo,
    *,
    required_hours_by_op_id: Mapping[int, float],
    resource_pool: ResourcePool,
    frozen_op_ids: AbstractSet[int],
) -> OperationGraphNode:
    # 算法工序与工时账由排产输入构建一次给出规范值，这里只做图节点投影，不再重算工时。
    return OperationGraphNode(
        node_id=make_operation_node_id(row.id),
        op_id=row.id,
        batch_id=row.batch_id,
        op_code=row.op_code,
        seq=row.seq,
        duration_minutes=_operation_duration_minutes(row, required_hours_by_op_id),
        source=row.source,
        is_frozen=row.id in frozen_op_ids,
        machine_id=row.machine_id if row.source == INTERNAL else None,
        candidate_machine_ids=(
            resource_pool.static_machine_candidates(row.machine_id, row.operator_id, row.op_type_id, op_id=row.id)
            if row.source == INTERNAL else ()
        ),
        external_group_key=_external_group_key(row),
    )


def _operation_duration_minutes(row: OpForScheduleAlgo, required_hours_by_op_id: Mapping[int, float]) -> int:
    if row.source == INTERNAL:
        return _round_minutes(required_hours_by_op_id[row.id] * 60)
    # 合并外协按整组周期；其余外协按本道周期。两者都由排产输入构建按冻结周期记录给成正数。
    if row.ext_merge_mode == MERGED:
        return _round_minutes(cast(float, row.ext_group_total_days) * 24 * 60)
    return _round_minutes(cast(float, row.ext_days) * 24 * 60)


def _round_minutes(value: float) -> int:
    return int(round(value))


__all__ = ["build_operation_nodes_from_rows"]
