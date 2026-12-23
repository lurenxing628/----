"""从在用底盘排程行物化保留种子的唯一原语（供钉死批次、不重排时段与 A/B 底盘保留共用）。"""

from __future__ import annotations

from typing import AbstractSet, Any, Dict, FrozenSet, Iterable, List, Mapping, Sequence, Tuple

from core.shared.local_datetime import row_interval

BATCH_PINNED_SEED_SOURCE = "batch_pinned"
FREEZE_WINDOW_SEED_SOURCE = "freeze_window"
BASELINE_FILL_SEED_SOURCE = "baseline_fill"


def materialize_baseline_retention_seeds(
    selected_op_ids: Iterable[int],
    *,
    plan_rows: Mapping[int, Mapping[str, Any]],
    op_by_id: Mapping[int, Any],
    seed_source: str,
) -> List[Dict[str, Any]]:
    """把 ``selected_op_ids`` 在上一版在用底盘排程行里的原安排统一物化为保留种子。

    - 起止与人机沿用 ``plan_rows[oid]``，来源取 ``op_by_id[oid]``；
    - 输出按 ``(start_time, op_id)`` 排序。
    """
    results: List[Dict[str, Any]] = []
    for oid in selected_op_ids:
        row = plan_rows[oid]
        start, end = row_interval(row)
        results.append(
            {
                "op_id": oid,
                "machine_id": row["machine_id"],
                "operator_id": row["operator_id"],
                "start_time": start,
                "end_time": end,
                "source": op_by_id[oid].source,
                "seed_source": seed_source,
            }
        )
    results.sort(key=lambda item: (item["start_time"], item["op_id"]))
    return results


def build_pinned_batch_seeds(
    pinned_ops: Sequence[Any],
    *,
    plan_rows: Mapping[int, Mapping[str, Any]],
) -> Tuple[FrozenSet[int], List[Dict[str, Any]]]:
    """物化钉死批次的保留种子，返回 ``(pinned_op_ids, seed_results)``。

    ``pinned_ops`` 是钉死批次里未报工、未结案的工序（``retained_from_plan_rows`` 已按批分区并剔除执行事实接管的成员）；
    上一版无原安排的工序（待料延后或后补工序）不在 ``plan_rows`` 中，按真实拓扑照常重排。
    """
    pinned_op_ids = frozenset(op.id for op in pinned_ops if op.id in plan_rows)
    if not pinned_op_ids:
        return frozenset(), []
    seeds = materialize_baseline_retention_seeds(
        pinned_op_ids,
        plan_rows=plan_rows,
        op_by_id={op.id: op for op in pinned_ops},
        seed_source=BATCH_PINNED_SEED_SOURCE,
    )
    return pinned_op_ids, seeds


def select_baseline_fill_op_ids(
    to_schedule_operations: Sequence[Any],
    *,
    plan_rows: Mapping[int, Mapping[str, Any]],
    paused_op_ids: AbstractSet[int],
) -> FrozenSet[int]:
    """底盘保留选择规则：硬底之外、非暂停且在上一版在用底盘排程行里有原安排的全部可释放老工序。"""
    if not to_schedule_operations or not plan_rows:
        return frozenset()
    return frozenset(op.id for op in to_schedule_operations if op.id in plan_rows and op.id not in paused_op_ids)
