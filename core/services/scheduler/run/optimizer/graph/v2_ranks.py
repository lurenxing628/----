"""GraphReady v2 rank features: common rank caches, rank-normalized metrics and the graph bonus."""
from __future__ import annotations

from functools import lru_cache
from typing import Any, Dict, Tuple

from core.services.scheduler.run.optimizer.graph_ready_feature_basis import (
    BATCH_WORKLOAD_BASIS,
    SUCCESSOR_WORKLOAD_BASIS,
    GraphReadyFeatureViews,
)
from core.services.scheduler.run.optimizer.graph_ready_profiles import GraphReadyWeightProfile

V2_COMMON_RANK_FIELDS = (
    "due_deadline_hours",
    "due_budget_hours",
    "due_pressure",
    "slack_hours",
    "remaining_due_burden_hours",
    "saveability",
    "processing_hours",
    "sacrifice_penalty",
    "critical_ratio",
    "bottleneck_due_gate",
    "weighted_processing_hours",
    "weighted_due_pressure",
    "changeover_family_rank",
)
_BASIS_INVARIANT_RANK_FIELDS = frozenset({
    "due_deadline_hours_rank01",
    "processing_hours_rank01",
    "weighted_processing_hours_rank01",
    "changeover_family_rank_rank01",
})


def metric_bonus(metric: Dict[str, Any], *, weights: Dict[str, float]) -> float:
    return (
        (weights["critical_path"] if metric["is_on_critical_path"] else 0.0)
        + metric["impact_count"] * weights["successor_count"]
        + (metric["downstream_critical_minutes"] / 60.0) * weights["downstream_work_hours"]
        + metric["bottleneck_machine_score"] * weights["bottleneck_machine"]
    )


def graph_bonus_rank01_by_op_id(
    metrics_by_op_id: Dict[int, Dict[str, Any]],
    *,
    weights: Dict[str, float],
) -> Dict[int, float]:
    values = {op_id: metric_bonus(metric, weights=weights) for op_id, metric in metrics_by_op_id.items()}
    return _rank01_by_op_id(values)


def normalized_v2_metrics_by_op_id(
    metrics_by_op_id: Dict[int, Dict[str, Any]],
    *,
    profile: GraphReadyWeightProfile,
    basis_ranks: Dict[str, Dict[int, float]],
    normalized_metrics_cache: Dict[Tuple[str, int], Dict[int, Dict[str, Any]]],
) -> Dict[int, Dict[str, Any]]:
    """Rank-normalized metrics for one basis and jitter seed, built once into the owner's cache; ``basis_ranks``
    are the common ranks of the profile's own feature view."""
    cache_key = (profile.feature_basis, profile.jitter_seed)
    base = normalized_metrics_cache.get(cache_key)
    if base is None:
        jitter_by_op_id = _jitter_by_op_id(tuple(metrics_by_op_id), profile.jitter_seed)
        base = {op_id: {"graph_ready_v2_jitter": jitter_by_op_id[op_id]} for op_id in metrics_by_op_id}
        _attach_common_rank_cache(base, basis_ranks)
        normalized_metrics_cache[cache_key] = base
    return base


def build_v2_common_rank_cache(views: GraphReadyFeatureViews) -> Dict[str, Dict[str, Dict[int, float]]]:
    """Each feature view's common ranks, by the view's feature basis; a field both views share keeps one ranking."""
    successor: Dict[str, Dict[int, float]] = {}
    baseline: Dict[str, Dict[int, float]] = {}
    for field in V2_COMMON_RANK_FIELDS:
        rank_field = field + "_rank01"
        successor[rank_field] = _rank01_by_op_id({op_id: row[field] for op_id, row in views.successor.items()})
        baseline[rank_field] = (
            successor[rank_field] if rank_field in _BASIS_INVARIANT_RANK_FIELDS
            else _rank01_by_op_id({op_id: row[field] for op_id, row in views.baseline.items()}))
    return {SUCCESSOR_WORKLOAD_BASIS: successor, BATCH_WORKLOAD_BASIS: baseline}


def _attach_common_rank_cache(
    metrics_by_op_id: Dict[int, Dict[str, Any]],
    basis_ranks: Dict[str, Dict[int, float]],
) -> None:
    for rank_field, ranks_by_op_id in basis_ranks.items():
        for op_id, metric in metrics_by_op_id.items():
            metric[rank_field] = ranks_by_op_id[op_id]


def _rank01_by_op_id(values_by_op_id: Dict[int, float]) -> Dict[int, float]:
    if not values_by_op_id:
        return {}
    ordered = sorted(values_by_op_id.items(), key=lambda item: (item[1], item[0]))
    if len(ordered) == 1:
        return {ordered[0][0]: 0.0}
    ranks: Dict[int, float] = {}
    denominator = len(ordered) - 1
    index = 0
    while index < len(ordered):
        value = ordered[index][1]
        end = index
        while end + 1 < len(ordered) and ordered[end + 1][1] == value:
            end += 1
        average_rank = ((index + end) / 2.0) / denominator
        for pos in range(index, end + 1):
            ranks[ordered[pos][0]] = average_rank
        index = end + 1
    return ranks


@lru_cache(maxsize=32)
def _jitter_by_op_id(op_ids: Tuple[int, ...], seed: int) -> Dict[int, float]:
    return {op_id: _seeded_jitter(op_id=op_id, seed=seed) for op_id in op_ids}


def _seeded_jitter(*, op_id: int, seed: int) -> float:
    # 确定性整数散列(非随机):0x9E3779B1 为 32 位黄金比常数、0x45D9F3B 为整数 hash 混合常数,
    # 经异或+右移雪崩后取模归一到 [0,1),保证同 (op_id, seed) 可复现、不同 seed 产生可追踪的候选扰动。
    mixed = (int(op_id) * 0x45D9F3B) ^ ((int(seed) + 1) * 0x9E3779B1)
    mixed ^= mixed >> 16
    mixed = (mixed * 0x45D9F3B) & 0xFFFFFFFF
    mixed ^= mixed >> 16
    return float(mixed % 1000000) / 1000000.0


__all__ = [
    "V2_COMMON_RANK_FIELDS",
    "build_v2_common_rank_cache",
    "graph_bonus_rank01_by_op_id",
    "metric_bonus",
    "normalized_v2_metrics_by_op_id",
]
