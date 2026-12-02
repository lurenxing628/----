from __future__ import annotations

from typing import Any, Callable, Dict, Optional, Sequence, Tuple

from core.algorithm_contracts.sort_strategies import WeightedParams
from core.algorithms.greedy.dispatch.sgs_graph import graph_priority_key_map
from core.algorithms.greedy.dispatch.sgs_priority_keys import ValidatedGraphPriorityKeys
from core.models.enums import SortStrategy
from core.services.scheduler.run.optimizer.graph_ready_feature_basis import (
    BATCH_WORKLOAD_BASIS,
    GraphReadyFeatureViews,
)
from core.services.scheduler.run.optimizer.graph_ready_profiles import (
    GraphReadyWeightProfile,
    profile_payload,
)
from core.services.scheduler.run.optimizer.shared_decode import SharedDecodeSession, decode_and_metrics

from .candidate_payload import build_graph_ready_candidate_payload
from .repair_decisions import RepairDecision, RepairParentPreparation, repair_decision_inputs
from .v2_keys import V2_FORMULA_SPECS, v2_priority_key_for_metric
from .v2_ranks import (
    build_v2_common_rank_cache,
    graph_bonus_rank01_by_op_id,
    metric_bonus,
    normalized_v2_metrics_by_op_id,
)


def _profile_identity(profile: GraphReadyWeightProfile) -> Tuple[Any, ...]:
    uses_weights = not _uses_v2_formula(profile) or profile.formula_slug == "graph_due_hybrid"
    weights = tuple(sorted(profile.effective_weights.items())) if uses_weights else ()
    return (
        profile.formula_version,
        profile.formula_slug,
        profile.feature_basis,
        weights,
        profile.jitter_seed,
    )


class PreparedDecisionFeatures:
    """Build each effective profile's ordered priority keys once against one owned, fixed pair of feature views
    and their common ranks."""

    def __init__(self, views: GraphReadyFeatureViews) -> None:
        self.views = views
        self.ranks_by_basis = build_v2_common_rank_cache(views)
        self._normalized_metrics_by_basis_seed: Dict[Tuple[str, int], Dict[int, Dict[str, Any]]] = {}
        self._priority_keys_by_profile: Dict[Tuple[Any, ...], ValidatedGraphPriorityKeys] = {}

    def selected_metrics(self, profile: GraphReadyWeightProfile) -> Dict[int, Dict[str, Any]]:
        """The profile's feature view: the baseline view for a baseline profile, else the successor view (only the
        v2 baseline profiles carry the batch workload basis)."""
        return self.views.baseline if profile.feature_basis == BATCH_WORKLOAD_BASIS else self.views.successor

    def priority_keys_for_profile(self, profile: GraphReadyWeightProfile) -> ValidatedGraphPriorityKeys:
        """Keys ordered once for this feature set's operations; decodes reuse them and their weak order."""
        identity = _profile_identity(profile)
        cached = self._priority_keys_by_profile.get(identity)
        if cached is not None:
            return cached
        keys = graph_priority_key_map(_priority_keys_for_profile(
            self.selected_metrics(profile), profile=profile, basis_ranks=self.ranks_by_basis[profile.feature_basis],
            normalized_metrics_cache=self._normalized_metrics_by_basis_seed,
        ))
        self._priority_keys_by_profile[identity] = keys
        return keys


def evaluate_graph_ready_candidate(
    *,
    profile: GraphReadyWeightProfile,
    strategy: SortStrategy,
    params: Optional[WeightedParams],
    order: Sequence[str],
    dispatch_rule: str,
    objective_name: str,
    version: int,
    repair: Optional[Tuple[RepairDecision, RepairParentPreparation]] = None,
    before_decode: Optional[Callable[[], None]] = None,
    decode_resume: Optional[Any] = None,
    decode_checkpoints: Optional[Any] = None,
    decode_session: SharedDecodeSession,
    redecode_reason: Optional[str] = None,
    prepared_decision_features: PreparedDecisionFeatures,
) -> Dict[str, Any]:
    # runtime_ms 合同语义是"该候选自身的构造+解码+评估耗时"(同分 tie-break 偏好更快候选,
    # 见 optimizer_candidate_comparison.candidate_runtime_ms 与 GRAPH_READY_SELECTION_TIEBREAKER)。
    # 必须在这里 per-candidate 计时,不能由调用方传"自优化开始的累计流逝时间"——
    # 累计值随 profile 评估序号单调递增,会把"偏好更快"悄悄变成"偏好更早评估的 profile"。
    clock = decode_session.budget.clock
    t_candidate_begin = clock()
    # Repair and iterated-greedy stages pass a decision together with the decoded parent it was
    # generated from (repair._repair_one_elite, IteratedGreedySearch._decode); every other stage passes none.
    repair_decision = repair[0] if repair is not None else None
    operation_resources = None
    if repair is None:
        graph_priority_key_by_op_id = prepared_decision_features.priority_keys_for_profile(profile)
    else:
        graph_priority_key_by_op_id, operation_resources = repair_decision_inputs(*repair)
    # Decode checkpoints are an optimizer-internal trial accelerator; only forwarded when a stage asks.
    decode_kwargs: Dict[str, Any] = {}
    if decode_resume is not None:
        decode_kwargs["decode_resume"] = decode_resume
    if decode_checkpoints is not None:
        decode_kwargs["decode_checkpoints"] = decode_checkpoints
    full_profile_payload = profile_payload(profile, version=version)
    decoded = decode_and_metrics(
        decode_session=decode_session, objective_name=objective_name,
        before_decode=before_decode,
        redecode_reason=redecode_reason,
        operation_resources=operation_resources,
        strategy=strategy, strategy_params=params, graph_ready_profile=full_profile_payload,
        batch_order_override=order,
        dispatch_mode="sgs", dispatch_rule=dispatch_rule,
        graph_enabled=True,
        graph_score_enabled=True,
        graph_priority_key_by_op_id=graph_priority_key_by_op_id, resource_pair_rank={}, **decode_kwargs,
    )
    runtime_ms = max(int((clock() - t_candidate_begin) * 1000), 0)
    candidate = build_graph_ready_candidate_payload(
        res=decoded.results,
        decoded_order=decoded.decoded_batch_order,
        summ=decoded.summary,
        used_strat=decoded.used_strategy,
        params=params,
        metrics=decoded.metrics,
        profile=profile,
        order=order,
        dispatch_rule=dispatch_rule,
        objective_name=objective_name,
        fallback_counts=decoded.fallback_counts,
        runtime_ms=runtime_ms,
        repair_decision=repair_decision,
        profile_dict=full_profile_payload,
    )
    candidate["archive_ref"] = decoded.archive_ref()
    candidate["decode_receipt"] = decoded.receipt
    if decoded.receipt["execution_kind"] == "decision_reused":
        source_runtime_ms = decoded.receipt["source_runtime_ms"]
        candidate["runtime_ms"] = (source_runtime_ms if source_runtime_ms is not None
                                   else decoded.receipt["original_decode_ms"])
        if decoded.receipt["source_initial_decode_runtime_ms"] is not None:
            candidate["initial_decode_runtime_ms"] = decoded.receipt["source_initial_decode_runtime_ms"]
    return candidate


def _priority_keys_for_profile(
    metrics: Dict[int, Dict[str, Any]],
    *,
    profile: GraphReadyWeightProfile,
    basis_ranks: Dict[str, Dict[int, float]],
    normalized_metrics_cache: Dict[Tuple[str, int], Dict[int, Dict[str, Any]]],
) -> Dict[int, Tuple[float, ...]]:
    # graph_priority_key_map orders the admitted keys once; the keys themselves carry no order.
    if not _uses_v2_formula(profile):
        return {op_id: _v1_priority_key(metric, profile=profile) for op_id, metric in metrics.items()}
    normalized = normalized_v2_metrics_by_op_id(
        metrics,
        profile=profile,
        basis_ranks=basis_ranks,
        normalized_metrics_cache=normalized_metrics_cache,
    )
    specs = V2_FORMULA_SPECS[profile.formula_slug]
    if profile.formula_slug == "graph_due_hybrid":
        bonus_ranks = graph_bonus_rank01_by_op_id(metrics, weights=profile.effective_weights)
        tail_specs = specs[1:]
        return {
            op_id: (-bonus_ranks[op_id], *v2_priority_key_for_metric(metric, specs=tail_specs))
            for op_id, metric in normalized.items()
        }
    return {op_id: v2_priority_key_for_metric(metric, specs=specs) for op_id, metric in normalized.items()}


def _v1_priority_key(metric: Dict[str, Any], *, profile: GraphReadyWeightProfile) -> Tuple[float, ...]:
    rank = metric["critical_path_rank"]
    bonus = metric_bonus(metric, weights=profile.effective_weights)
    return (
        float(round(-bonus, 6)),
        float(rank if rank is not None else 1_000_000_000.0),
    )


def _uses_v2_formula(profile: GraphReadyWeightProfile) -> bool:
    return profile.formula_version.startswith("graph_ready_v2")

