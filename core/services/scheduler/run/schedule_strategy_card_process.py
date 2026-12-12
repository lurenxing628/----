"""三张策略卡的评分范围、过程账复用登记、过程终表构建与候选对比输出构造。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Tuple

from core.algorithm_contracts.types import ScheduleResult, ScheduleSummary
from core.algorithms.evaluation import ScheduleMetrics
from core.models.enums import RunCandidateStrategyRole, SortStrategy
from core.models.workbench_terms import STRATEGY_ROLE_LABELS
from core.services.scheduler.run.optimizer.shared_archive import ScheduleEvaluation, ScheduleScoreScope
from core.services.scheduler.run.optimizer.shared_process import (
    build_shared_process,
    numeric_score,
    score_scope_payload,
)
from core.services.scheduler.run.schedule_candidate_plan import (
    CandidateComparisonOutcome,
    CandidatePlan,
    plan_origin,
)
from core.services.scheduler.run.schedule_candidate_selection import BusinessObjectiveSelectionResult
from core.services.scheduler.run.schedule_graph_report import ScheduleGraphDispatchPreparation
from core.services.scheduler.run.schedule_shared_search import SharedProcessLedger


@dataclass(frozen=True)
class DecodedCard:
    results: List[ScheduleResult]
    summary: ScheduleSummary
    metrics: ScheduleMetrics
    scope: ScheduleScoreScope
    evaluations: Dict[str, Dict[str, Any]]
    raw_scores: Dict[str, Tuple[float, ...]]
    primary_score: Tuple[float, ...]
    used_strategy: SortStrategy
    used_params: Dict[str, Any]
    dispatch_mode: str
    fallback_counts: Dict[str, int]
    preparation: ScheduleGraphDispatchPreparation
    outcome: Any
    business: Any
    retained_op_ids: FrozenSet[int]
    elapsed_ms: int
    execution_kind: str
    entry_id: int
    request_id: int
    decode_event_id: int
    source_event_id: int
    phase: str
    origin_stage: str


def card_evaluations(
    scope: ScheduleScoreScope,
    entry_evaluations: Mapping[str, ScheduleEvaluation],
    targets: Tuple[str, ...],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Tuple[float, ...]]]:
    """直接复用归档已算好的 ``ScheduleScoreScope`` 与 ``ScheduleEvaluation`` 生成卡片评估表。"""
    scope_dict = score_scope_payload(scope)
    evals: Dict[str, Dict[str, Any]] = {}
    raw_scores: Dict[str, Tuple[float, ...]] = {}
    for target in targets:
        evaluation = entry_evaluations[target]
        score = tuple(evaluation.score)
        raw_scores[target] = score
        evals[target] = {
            "field_order": list(evaluation.field_order),
            "score": numeric_score(score, components_known=scope.components_known),
            "scoring_scope": dict(scope_dict),
        }
    return evals, raw_scores


def _scope_tier(scope: ScheduleScoreScope) -> Tuple[bool, int, int]:
    return (scope.is_complete, len(scope.scheduled_operation_ids), len(scope.complete_batch_ids))


@dataclass(frozen=True)
class TopScopeTier:
    members: Tuple[str, ...]
    reason: Optional[str]

    @property
    def comparable(self) -> bool:
        return self.reason is None


def top_scope_tier(scopes_by_key: Mapping[str, ScheduleScoreScope]) -> TopScopeTier:
    """按完整优先与档案覆盖规模 (已排工序数, 完整批次数) 取最高覆盖层并判定层内可比性。"""
    best_tier = max(_scope_tier(scope) for scope in scopes_by_key.values())
    members = tuple(key for key, scope in scopes_by_key.items() if _scope_tier(scope) == best_tier)
    if any(not scopes_by_key[key].components_known for key in members):
        reason: Optional[str] = "score_components_unavailable"
    elif len({scopes_by_key[key].group_key for key in members}) > 1:
        reason = "partial_scopes_incomparable"
    else:
        reason = None
    return TopScopeTier(members=members, reason=reason)


def can_card_c_replace_b(
    card_c: DecodedCard,
    card_b: DecodedCard,
    *,
    c_on_time_rush_ids: FrozenSet[str],
    b_on_time_rush_ids: FrozenSet[str],
) -> bool:
    """复用最高覆盖层原语，判定独立 C 卡是否严格优于最终 B 卡。"""
    top = top_scope_tier({"b": card_b.scope, "c": card_c.scope})
    if not top.comparable or "c" not in top.members:
        return False
    if "b" in top.members:
        return card_c.primary_score < card_b.primary_score
    if card_c.scope.is_complete:
        return True
    return b_on_time_rush_ids <= c_on_time_rush_ids


def record_card_reuse(
    ledger: SharedProcessLedger,
    *,
    role: str,
    reused_from_role: str,
    source_card: DecodedCard,
    primary: str,
) -> DecodedCard:
    """真正复用已有卡片时记 0 次解码，写入真实 ``local_reuse`` 事件并指向被复用的真实来源事件 ID。"""
    phase = "baseline"
    now = ledger.budget.clock()
    elapsed_ms = max(int((now - ledger.budget.started_at) * 1000), 0)
    ledger.accounting.reused_decisions += 1
    ledger.accounting.record_execution("reference_reused")
    reuse_event_id = ledger.record_event(
        {
            "event_type": "local_reuse",
            "origin": phase,
            "dispatch_mode": source_card.dispatch_mode,
            "dispatch_rule": source_card.used_params["dispatch_rule"],
            "strategy": source_card.used_strategy.value,
            "entry_id": source_card.entry_id,
            "request_id": source_card.request_id,
            "source_event_ref": source_card.source_event_id,
            "execution_kind": "reference_reused",
            "actual_decoder_calls": 0,
            "elapsed_ms": elapsed_ms,
            "current_elapsed_ms": 0.0,
            "verified": True,
            "content_reused": True,
            "restored": False,
            "initialized_objectives": [],
            "improved_objectives": [],
            "score_scope": source_card.scope,
            "evaluations": {
                target: {
                    "field_order": list(ev["field_order"]),
                    "score": list(source_card.raw_scores[target]),
                }
                for target, ev in source_card.evaluations.items()
            },
            "strategy_role": role,
            "reused_from_role": reused_from_role,
        },
        search_objective=primary,
        phase=phase,
        parent_entry_id=source_card.entry_id,
    )
    ledger.budget.record_action(primary, phase, 0.0, new_decisions=0, reused_decisions=1, initial=True)
    ledger.record_action(
        {
            "search_objective": primary, "phase": phase,
            "started_elapsed_ms": elapsed_ms, "finished_elapsed_ms": elapsed_ms, "elapsed_ms": 0.0,
            "evaluation_count": 1, "verified_evaluation_count": 1,
            "new_decisions": 0, "reused_decisions": 1, "skip_reason": None,
            "improved_objectives": [], "strategy_role": role,
        },
        decoder_calls_before=ledger.accounting.actual_decoder_calls,
    )
    return replace(
        source_card,
        execution_kind="reference_reused",
        decode_event_id=source_card.source_event_id,
        source_event_id=reuse_event_id,
        phase=phase,
        origin_stage=phase,
    )


def build_card_plan(
    *,
    sequence: int,
    role: str,
    decoded: DecodedCard,
    primary: str,
    total_budget: float,
    algo_mode: str,
    origin_override: Optional[Dict[str, Any]] = None,
) -> CandidatePlan:
    if origin_override is not None:
        origin = origin_override
    else:
        raw_origin = {
            "search_objective": primary, "phase": decoded.phase, "origin": decoded.origin_stage,
            "dispatch_mode": decoded.dispatch_mode, "dispatch_rule": decoded.used_params["dispatch_rule"],
            "strategy": decoded.used_strategy.value, "repair_decision": None,
            "request_id": decoded.request_id, "source_event_ref": decoded.decode_event_id,
            "execution_kind": decoded.execution_kind,
        }
        origin = plan_origin(raw_origin, decoded.used_params)
    return CandidatePlan(
        sequence=sequence, candidate_key=role, label=STRATEGY_ROLE_LABELS[role],
        score=decoded.primary_score, results=decoded.results, summary=decoded.summary, metrics=decoded.metrics,
        graph_analysis_public=decoded.preparation.graph_analysis_public,
        graph_analysis_diagnostics=decoded.preparation.graph_analysis_diagnostics,
        used_strategy=decoded.used_strategy, used_params=decoded.used_params,
        algo_mode=algo_mode, objective_name=primary, fallback_counts=decoded.fallback_counts,
        time_budget_seconds=total_budget,
        dispatch_mode=decoded.dispatch_mode, representative_objectives=[], evaluations=decoded.evaluations,
        origin=origin, first_found_elapsed_ms=decoded.elapsed_ms,
        search_evidence_ref={"source_event_id": decoded.source_event_id}, strategy_role=role,
    )


def assemble_strategy_comparison(
    *,
    candidates: List[CandidatePlan],
    raw_cards_by_key: Mapping[str, DecodedCard],
    strategy_cards_meta: Dict[str, Any],
    ledger: SharedProcessLedger,
    stop_reason: str,
    finished_at: float,
    primary: str,
    targets: Tuple[str, ...],
    total_budget: float,
    time_budget_reached: bool,
) -> CandidateComparisonOutcome:
    by_key = {cand.candidate_key: cand for cand in candidates}
    selected = (
        by_key.get(RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value)
        or by_key.get(RunCandidateStrategyRole.GLOBAL_REOPTIMIZE.value)
        or candidates[0]
    )
    selected_scope = dict(selected.evaluations[primary]["scoring_scope"])
    known = selected_scope["components_known"]
    top = top_scope_tier({cand.candidate_key: raw_cards_by_key[cand.candidate_key].scope for cand in candidates})
    winners: Dict[str, Optional[str]] = {}
    if top.comparable:
        top_candidates = [by_key[key] for key in top.members]
        for target in targets:
            best_cand = min(
                top_candidates,
                key=lambda cand: (raw_cards_by_key[cand.candidate_key].raw_scores[target], cand.sequence),
            )
            winners[target] = best_cand.candidate_key
    else:
        for target in targets:
            winners[target] = None
    winner_reasons: Dict[str, Optional[str]] = {t: top.reason for t in targets}

    final_candidates = [
        replace(cand, representative_objectives=[t for t in targets if winners[t] == cand.candidate_key])
        for cand in candidates
    ]
    selected = next(cand for cand in final_candidates if cand.candidate_key == selected.candidate_key)
    strategy_cards_meta["objective_winner_candidate_key"] = winners[primary]

    winner_event_ids: Dict[str, Optional[int]] = {
        target: None if winner_key is None else raw_cards_by_key[winner_key].source_event_id
        for target, winner_key in winners.items()
    }
    runtime_ms = max(int((finished_at - ledger.budget.started_at) * 1000), 0)
    process = build_shared_process(
        ledger,
        runtime_ms=runtime_ms,
        stop_reason=stop_reason,
        decode_stats=ledger.accounting.stats(),
        budget_stats=ledger.budget.summary(finished_at=finished_at),
        winner_event_ids=winner_event_ids,
    )

    selection = BusinessObjectiveSelectionResult(
        selected_candidate_key=selected.candidate_key, selected_plan=selected,
        primary_objective=primary, target_objectives=targets, objective_winners=winners,
        objective_winner_reasons=winner_reasons,
        objective_field_order={t: list(selected.evaluations[t]["field_order"]) for t in targets},
        selected_score=tuple(selected.score), scoring_scope=selected_scope,
        reason_code="strategy_card_recommended",
        evidence_state="complete" if selected_scope["is_complete"] and known else "partial",
        strategy_cards=strategy_cards_meta,
    )
    return CandidateComparisonOutcome(
        candidates=final_candidates, selection=selection, time_budget_reached=time_budget_reached,
        run_time_budget_seconds=total_budget, primary_objective=primary,
        target_objectives=list(targets), unified_process=process, strategy_cards=strategy_cards_meta,
    )
