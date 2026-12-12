"""有在用底盘时的 A/B/C 三张策略卡编排（单时钟共享预算与真实解码账本，零 workbench 反向依赖）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

from core.algorithm_contracts.types import ScheduleResult
from core.algorithms.greedy.schedule_params import used_params_record
from core.algorithms.greedy.scheduler import GreedyScheduler
from core.models.batch import (
    RUSH_BATCH_PRIORITIES,
    DeliveryScope,
    RushStats,
    build_delivery_scope,
    rush_stats,
)
from core.models.enums import RunCandidateStrategyRole, SortStrategy
from core.models.objective import target_objectives_for
from core.models.workbench_terms import STRATEGY_CARD_REUSE_LABELS
from core.services.scheduler.run.baseline_retention_seeds import BaselineFillIndex
from core.services.scheduler.run.optimizer.search_budget import SearchBudget, SearchBudgetExhausted
from core.services.scheduler.run.optimizer.shared_budget import SharedSearchBudget
from core.services.scheduler.run.optimizer.shared_decode import DecodeAccounting
from core.services.scheduler.run.schedule_candidate_plan import CandidateComparisonOutcome, CandidatePlan, plan_origin
from core.services.scheduler.run.schedule_graph_report import prepare_schedule_graph_for_dispatch
from core.services.scheduler.run.schedule_shared_optimizer import optimize_shared_schedule
from core.services.scheduler.run.schedule_shared_search import SharedProcessLedger
from core.services.scheduler.run.schedule_strategy_card_decode import (
    CardBuildBundle,
    competing_cutpoint_specs,
    decode_single_card,
    machine_change_count,
    old_disruption,
    relax_squeezed_card,
    resolve_cutpoint_retained,
)
from core.services.scheduler.run.schedule_strategy_card_process import (
    DecodedCard,
    assemble_strategy_comparison,
    build_card_plan,
    can_card_c_replace_b,
    card_evaluations,
    record_card_reuse,
)


class StrategyCardsInfeasible(RuntimeError):
    """A/B/C 三张策略卡均未因预算耗尽中断，而是因硬底约束或发布复核不可行导致无可用候选。"""


@dataclass(frozen=True)
class StrategyCardRunResult:
    comparison: CandidateComparisonOutcome
    outcomes_by_key: Dict[str, Any]
    business_by_key: Dict[str, Any]
    original_infeasible_batch_refs: FrozenSet[str]


def _run_card_a(
    *,
    cfg: Any,
    releasable_op_ids: FrozenSet[int],
    infeasible_conflicts: Sequence[Dict[str, Any]],
    derive_card: Callable[[FrozenSet[int]], CardBuildBundle],
    validate_card: Callable[[Any, Any, Sequence[ScheduleResult], Sequence[Any]], Tuple[Any, Optional[str]]],
    targets: Tuple[str, ...],
    primary: str,
    ledger: SharedProcessLedger,
) -> Tuple[Optional[DecodedCard], Dict[str, Any], bool]:
    info: Dict[str, Any] = {"available": False, "reason": None, "conflicts": list(infeasible_conflicts)}
    if infeasible_conflicts:
        info["reason"] = "原计划不动方案不可行：部分底盘工序的原安排在当前条件下已不成立。"
        return None, info, False
    if ledger.budget.clock() >= ledger.budget.deadline:
        info["reason"] = "计算预算已用完，未能生成原计划不动方案。"
        return None, info, True
    card_a, err, skipped = decode_single_card(
        derive_card(releasable_op_ids), strategy=cfg.sort_strategy, targets=targets, primary=primary,
        ledger=ledger, phase="baseline",
        strategy_role=RunCandidateStrategyRole.INSERT_ONLY.value,
        validate_fn=validate_card, retained_op_ids=releasable_op_ids,
    )
    if card_a is not None:
        info["available"] = True
        return card_a, info, False
    info["reason"] = "计算预算已用完，未能生成原计划不动方案。" if skipped else (err or "原计划不动方案未通过发布复核。")
    return None, info, skipped


def _run_card_b(
    *,
    hard_floor_bundle: CardBuildBundle,
    card_a: Optional[DecodedCard],
    derive_card: Callable[[FrozenSet[int]], CardBuildBundle],
    derive_relaxed_card: Callable[[CardBuildBundle, FrozenSet[int]], CardBuildBundle],
    validate_card: Callable[[Any, Any, Sequence[ScheduleResult], Sequence[Any]], Tuple[Any, Optional[str]]],
    plan_rows: Mapping[int, Mapping[str, Any]],
    fill_index: BaselineFillIndex,
    delivery_scope: DeliveryScope,
    load_baseline_batch_finishes: Callable[[], Mapping[str, datetime]],
    active_chassis_batches: FrozenSet[str],
    b_retained_op_ids: FrozenSet[int],
    rush_batch_ids: FrozenSet[str],
    targets: Tuple[str, ...],
    primary: str,
    ledger: SharedProcessLedger,
) -> Tuple[Optional[DecodedCard], FrozenSet[str], Dict[str, Any], bool]:
    cfg = hard_floor_bundle.solver_input.config
    clock, deadline = ledger.budget.clock, ledger.budget.deadline
    role_b = RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value

    def _stats(results: Sequence[ScheduleResult]) -> RushStats:
        return rush_stats(
            results, rush_batch_ids=rush_batch_ids,
            expected_ops_by_batch=delivery_scope.expected_ops_by_batch,
            closed_out_ops_by_batch=delivery_scope.closed_out_ops_by_batch,
            due_by_batch=delivery_scope.due_by_batch,
        )

    card_b: Optional[DecodedCard] = None
    card_b_stats: Optional[RushStats] = None
    reused_from: Optional[str] = None
    failure_reason: Optional[str] = None
    budget_exhausted = False
    relaxed = False

    card_a_stats = _stats(card_a.results) if card_a is not None else None
    if card_a is not None and card_a_stats is not None and (not rush_batch_ids or not card_a_stats.unmet_ids):
        reused_from = RunCandidateStrategyRole.INSERT_ONLY.value
        card_b = record_card_reuse(
            ledger, role=role_b, reused_from_role=reused_from, source_card=card_a, primary=primary,
        )
        card_b_stats = card_a_stats

    if card_b is None and not rush_batch_ids:
        if clock() >= deadline:
            budget_exhausted = True
            failure_reason = "B 方案在预算内未能完成计算。"
        else:
            decoded, err, skipped = decode_single_card(
                derive_card(b_retained_op_ids), strategy=SortStrategy.PRIORITY_FIRST, targets=targets, primary=primary,
                ledger=ledger, phase="local_search", strategy_role=role_b,
                validate_fn=validate_card, retained_op_ids=b_retained_op_ids,
            )
            if skipped:
                budget_exhausted = True
                failure_reason = "B 方案在预算内未能完成计算。"
            elif decoded is not None:
                card_b, card_b_stats = decoded, RushStats(frozenset(), frozenset(), (), timedelta())
            else:
                failure_reason = err
    elif card_b is None:
        evaluated: List[Tuple[DecodedCard, RushStats]] = []
        if card_a is not None and card_a_stats is not None:
            evaluated.append((card_a, card_a_stats))
        last_err: Optional[str] = None
        if card_a is None and clock() >= deadline:
            budget_exhausted = True
        else:
            cutpoint_specs = competing_cutpoint_specs(
                algo_ops=hard_floor_bundle.solver_input.algo_ops,
                resource_pool=hard_floor_bundle.resources.resource_pool,
                fill_index=fill_index,
                retained_op_ids=b_retained_op_ids,
                rush_batch_ids=rush_batch_ids,
            )
            seen_retained: Set[FrozenSet[int]] = set()
            for kind, cutoff in cutpoint_specs:
                if kind == "cutoff" and clock() >= deadline:
                    budget_exhausted = True
                    break
                retained = resolve_cutpoint_retained(
                    kind, cutoff, fill_index=fill_index, retained_op_ids=b_retained_op_ids,
                )
                if retained in seen_retained:
                    continue
                seen_retained.add(retained)
                if (
                    card_a is not None
                    and retained == card_a.retained_op_ids
                    and card_a.used_strategy == SortStrategy.PRIORITY_FIRST
                ):
                    continue
                if clock() >= deadline:
                    budget_exhausted = True
                    break
                decoded, err, skipped = decode_single_card(
                    derive_card(retained), strategy=SortStrategy.PRIORITY_FIRST, targets=targets, primary=primary,
                    ledger=ledger, phase="local_search", strategy_role=role_b,
                    validate_fn=validate_card, retained_op_ids=retained,
                )
                if skipped:
                    budget_exhausted = True
                    break
                if decoded is None:
                    last_err = err
                    continue
                stats = _stats(decoded.results)
                evaluated.append((decoded, stats))
                if not stats.unmet_ids:
                    card_b, card_b_stats = decoded, stats
                    break
        if card_b is None:
            if evaluated:
                best_card, best_stats = min(
                    evaluated,
                    key=lambda item: (
                        -len(item[1].on_time_ids),
                        len(item[1].unknown_ids),
                        item[1].known_tardiness,
                        *old_disruption(item[0].results, fill_index),
                    ),
                )
                if card_a is not None and best_card is card_a:
                    reused_from = RunCandidateStrategyRole.INSERT_ONLY.value
                    card_b = record_card_reuse(
                        ledger, role=role_b, reused_from_role=reused_from, source_card=card_a, primary=primary,
                    )
                else:
                    card_b = best_card
                card_b_stats = best_stats
            else:
                failure_reason = (
                    "急单按期方案在预算内未能完成计算。"
                    if budget_exhausted
                    else last_err
                )

    if card_b is not None and card_b_stats is not None and reused_from is None and cfg.auto_assign_enabled and clock() < deadline:
        pre_relax = card_b
        card_b, card_b_stats = relax_squeezed_card(
            card_b, orig_stats=card_b_stats, b_bundle=derive_card(card_b.retained_op_ids),
            derive_relaxed_card=derive_relaxed_card,
            delivery_scope=delivery_scope, active_chassis_batches=active_chassis_batches,
            load_baseline_batch_finishes=load_baseline_batch_finishes, rush_batch_ids=rush_batch_ids,
            targets=targets, primary=primary, ledger=ledger, validate_card=validate_card,
        )
        relaxed = card_b is not pre_relax

    if card_b is None or card_b_stats is None:
        cut_status = "budget_exhausted" if budget_exhausted else "unavailable"
    elif reused_from is not None:
        if not rush_batch_ids:
            cut_status = "no_rush_reused_insert_only"
        elif not card_b_stats.unmet_ids:
            cut_status = "reused_insert_only"
        else:
            cut_status = "budget_exhausted" if budget_exhausted else "all_released_unmet"
    elif not rush_batch_ids:
        cut_status = "no_rush_recomputed"
    elif not card_b_stats.unmet_ids:
        cut_status = "relaxed_feasible" if relaxed else "latest_feasible"
    else:
        cut_status = "budget_exhausted" if budget_exhausted else "all_released_unmet"

    info = {
        "available": card_b is not None,
        "cut_status": cut_status,
        "unmet_rush_batch_ids": list(card_b_stats.unmet_ids) if card_b_stats is not None else [],
        "unknown_rush_batch_ids": sorted(card_b_stats.unknown_ids) if card_b_stats is not None else [],
        "machine_change_count": machine_change_count(card_b.results, plan_rows) if card_b is not None else 0,
        "reused_from_role": reused_from,
        "failure_reason": failure_reason,
    }
    b_on_time_ids = card_b_stats.on_time_ids if card_b_stats is not None else frozenset()
    return card_b, b_on_time_ids, info, budget_exhausted


def _run_card_c(
    *,
    hard_floor_bundle: CardBuildBundle,
    card_b: Optional[DecodedCard],
    b_on_time_rush_ids: FrozenSet[str],
    delivery_scope: DeliveryScope,
    rush_batch_ids: FrozenSet[str],
    validate_card: Callable[[Any, Any, Sequence[ScheduleResult], Sequence[Any]], Tuple[Any, Optional[str]]],
    targets: Tuple[str, ...],
    primary: str,
    ledger: SharedProcessLedger,
    total_budget: float,
) -> Tuple[Optional[DecodedCard], Dict[str, Any], Optional[Dict[str, Any]], str, bool]:
    c_input, c_res = hard_floor_bundle.solver_input, hard_floor_bundle.resources
    cfg = c_input.config
    clock, deadline = ledger.budget.clock, ledger.budget.deadline
    role_c = RunCandidateStrategyRole.GLOBAL_REOPTIMIZE.value

    card_c: Optional[DecodedCard] = None
    reused_from: Optional[str] = None
    failure_reason: Optional[str] = None
    shared_origin: Optional[Dict[str, Any]] = None
    stop_reason = "completed"
    budget_skipped = False

    if clock() < deadline:
        try:
            shared = optimize_shared_schedule(
                scheduler=GreedyScheduler(calendar_service=c_res.calendar_engine, config_service=cfg),
                algo_ops_to_schedule=c_input.to_schedule, batches=c_input.batches,
                required_hours_by_op_id=c_input.required_hours_by_op_id,
                start_dt=c_input.start, end_date=c_input.end_date,
                downtime_map=c_res.downtime_map, seed_results=c_input.seeds.seed_results,
                historical_occupancies=c_input.seeds.historical_occupancies,
                changeover_background=c_input.changeover_background,
                resource_pool=c_res.resource_pool, version=c_res.optimizer_seed_version,
                readiness_gate_enabled=c_input.readiness_gate_enabled,
                graph_prepare=lambda: prepare_schedule_graph_for_dispatch(c_input, resource_pool=c_res.resource_pool),
                search_budget=SearchBudget(clock=clock, deadline=deadline, assigned_seconds=total_budget),
                ledger=ledger,
                expected_operations=c_input.expected_operations,
                pre_excluded_failures=c_input.pre_excluded_failures,
            )
            stop_reason = shared.process_facts["stop_reason"]
            entry_id = shared.process_facts["selected_entries_by_objective"][primary]
            entry = shared.archive.entry(entry_id)
            mat = shared.archive.materialize(entry_id)
            summary_c = mat["summary"]
            outcome_c, err_c = validate_card(
                hard_floor_bundle.business, c_res.calendar_engine, mat["results"], summary_c.failure_details
            )
            if outcome_c is not None:
                scope_c = entry.score_scope
                evals_c, raw_scores_c = card_evaluations(scope_c, entry.evaluations, targets)
                params_c = used_params_record(
                    strategy=mat["strategy"], weights=mat["params"],
                    graph_ready_profile=mat["graph_ready_profile"],
                    dispatch_mode=mat["dispatch_mode"], dispatch_rule=mat["dispatch_rule"],
                    auto_assign_enabled=cfg.auto_assign_enabled,
                )
                shared_origin = plan_origin(entry.evidence_origin, params_c)
                source_ev_id = int(shared.process_facts["evidence_event_ids_by_entry"][entry_id])
                card_c = DecodedCard(
                    results=mat["results"], summary=summary_c, metrics=mat["metrics"],
                    scope=scope_c, evaluations=evals_c, raw_scores=raw_scores_c, primary_score=raw_scores_c[primary],
                    used_strategy=mat["strategy"], used_params=params_c, dispatch_mode=mat["dispatch_mode"],
                    fallback_counts=mat["fallback_counts"], preparation=shared.preparation, outcome=outcome_c,
                    business=hard_floor_bundle.business, retained_op_ids=frozenset(),
                    elapsed_ms=entry.first_found_elapsed_ms,
                    execution_kind=entry.evidence_origin["execution_kind"],
                    entry_id=entry_id, request_id=int(shared_origin["request_id"]),
                    decode_event_id=int(shared_origin["source_event_ref"]),
                    source_event_id=source_ev_id, phase=str(shared_origin["phase"]),
                    origin_stage=str(shared_origin["origin"]),
                )
            else:
                failure_reason = err_c
        except SearchBudgetExhausted:
            stop_reason = "time_budget"
            budget_skipped = True
            failure_reason = "全厂重新统筹在预算内未找到新解。"
    else:
        stop_reason = "time_budget"
        budget_skipped = True
        failure_reason = "全厂重新统筹在预算内未找到新解。"

    if card_b is not None:
        c_replaces_b = False
        if card_c is not None:
            c_on_time_ids = (
                rush_stats(
                    card_c.results,
                    rush_batch_ids=rush_batch_ids,
                    expected_ops_by_batch=delivery_scope.expected_ops_by_batch,
                    closed_out_ops_by_batch=delivery_scope.closed_out_ops_by_batch,
                    due_by_batch=delivery_scope.due_by_batch,
                ).on_time_ids
                if b_on_time_rush_ids and not card_c.scope.is_complete
                else frozenset()
            )
            c_replaces_b = can_card_c_replace_b(
                card_c, card_b, c_on_time_rush_ids=c_on_time_ids, b_on_time_rush_ids=b_on_time_rush_ids,
            )
        if not c_replaces_b:
            reused_from = RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value
            card_c = record_card_reuse(
                ledger, role=role_c, reused_from_role=reused_from, source_card=card_b, primary=primary,
            )
            shared_origin, failure_reason = None, None

    info = {
        "available": card_c is not None,
        "reused_from_role": reused_from,
        "reused_label": STRATEGY_CARD_REUSE_LABELS[reused_from] if reused_from is not None else None,
        "failure_reason": failure_reason,
    }
    return card_c, info, shared_origin, stop_reason, budget_skipped


def run_strategy_cards(
    *,
    hard_floor_bundle: CardBuildBundle,
    derive_card: Callable[[FrozenSet[int]], CardBuildBundle],
    derive_relaxed_card: Callable[[CardBuildBundle, FrozenSet[int]], CardBuildBundle],
    validate_card: Callable[[Any, Any, Sequence[ScheduleResult], Sequence[Any]], Tuple[Any, Optional[str]]],
    plan_rows: Mapping[int, Mapping[str, Any]],
    load_baseline_batch_finishes: Callable[[], Mapping[str, datetime]],
    active_chassis_batches: FrozenSet[str],
    fill_index: BaselineFillIndex,
    infeasible_conflicts: Sequence[Dict[str, Any]],
    a_retained_op_ids: FrozenSet[int],
    b_retained_op_ids: FrozenSet[int],
) -> StrategyCardRunResult:
    """运行 A/B/C 三张策略卡：共享单时钟、单预算与真实解码账本，三卡全败才抛异常。"""
    cfg = hard_floor_bundle.solver_input.config
    primary = cfg.objective
    targets = target_objectives_for(primary)
    clock = hard_floor_bundle.resources.clock
    started_at = clock()
    total_budget = float(cfg.time_budget_seconds)
    deadline = started_at + total_budget
    ledger = SharedProcessLedger(
        budget=SharedSearchBudget(
            clock=clock, started_at=started_at, deadline=deadline,
            target_objectives=targets, configured_seconds=total_budget,
        ),
        accounting=DecodeAccounting(),
    )
    active_batches = hard_floor_bundle.solver_input.batches
    delivery_scope = build_delivery_scope(
        active_batches, hard_floor_bundle.business.operations, hard_floor_bundle.business.closed_out_op_ids
    )
    rush_batch_ids = frozenset(
        bid for bid, batch in active_batches.items() if batch.priority in RUSH_BATCH_PRIORITIES
    )
    infeasible_batch_refs = frozenset(item["batch_ref"] for item in infeasible_conflicts if item.get("batch_ref"))

    card_a, a_info, a_budget_exhausted = _run_card_a(
        cfg=cfg, releasable_op_ids=a_retained_op_ids, infeasible_conflicts=infeasible_conflicts,
        derive_card=derive_card, validate_card=validate_card, targets=targets, primary=primary, ledger=ledger,
    )
    card_b, b_on_time_rush_ids, b_info, b_budget_exhausted = _run_card_b(
        hard_floor_bundle=hard_floor_bundle, card_a=card_a, derive_card=derive_card,
        derive_relaxed_card=derive_relaxed_card, validate_card=validate_card,
        plan_rows=plan_rows, fill_index=fill_index, delivery_scope=delivery_scope,
        load_baseline_batch_finishes=load_baseline_batch_finishes, active_chassis_batches=active_chassis_batches,
        b_retained_op_ids=b_retained_op_ids,
        rush_batch_ids=rush_batch_ids, targets=targets, primary=primary, ledger=ledger,
    )
    card_c, c_info, c_shared_origin, c_stop_reason, c_budget_skipped = _run_card_c(
        hard_floor_bundle=hard_floor_bundle, card_b=card_b, b_on_time_rush_ids=b_on_time_rush_ids,
        delivery_scope=delivery_scope, rush_batch_ids=rush_batch_ids,
        validate_card=validate_card, targets=targets, primary=primary, ledger=ledger, total_budget=total_budget,
    )

    time_budget_reached = a_budget_exhausted or b_budget_exhausted or c_stop_reason == "time_budget"
    any_card_budget_skipped = a_budget_exhausted or b_budget_exhausted or c_budget_skipped
    final_stop_reason = "time_budget" if time_budget_reached else c_stop_reason

    candidates: List[CandidatePlan] = []
    outcomes_by_key: Dict[str, Any] = {}
    business_by_key: Dict[str, Any] = {}
    raw_cards_by_key: Dict[str, DecodedCard] = {}

    def _register(role: str, decoded: DecodedCard, *, origin_override: Optional[Dict[str, Any]] = None) -> None:
        plan = build_card_plan(
            sequence=len(candidates), role=role, decoded=decoded, primary=primary,
            total_budget=total_budget, algo_mode=cfg.algo_mode, origin_override=origin_override,
        )
        candidates.append(plan)
        outcomes_by_key[plan.candidate_key] = decoded.outcome
        business_by_key[plan.candidate_key] = decoded.business
        raw_cards_by_key[plan.candidate_key] = decoded

    if card_a is not None:
        _register(RunCandidateStrategyRole.INSERT_ONLY.value, card_a)
    if card_b is not None:
        _register(RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value, card_b)
    if card_c is not None:
        _register(RunCandidateStrategyRole.GLOBAL_REOPTIMIZE.value, card_c, origin_override=c_shared_origin)

    if not candidates:
        if any_card_budget_skipped:
            details = [
                text
                for text in (a_info["reason"], b_info["failure_reason"], c_info["failure_reason"])
                if text
            ]
            raise SearchBudgetExhausted(f"在当前计算时间内未能生成可用排产方案。（{'；'.join(details)}）")
        reason = c_info["failure_reason"]
        assert reason is not None
        raise StrategyCardsInfeasible(reason)

    strategy_cards_meta: Dict[str, Any] = {
        RunCandidateStrategyRole.INSERT_ONLY.value: a_info,
        RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value: b_info,
        RunCandidateStrategyRole.GLOBAL_REOPTIMIZE.value: c_info,
        "default_comparison": {
            "comparison_mode": "candidates" if card_a is not None else "admission_official",
            "reference_candidate_key": RunCandidateStrategyRole.INSERT_ONLY.value if card_a is not None else None,
        },
    }
    comparison = assemble_strategy_comparison(
        candidates=candidates, raw_cards_by_key=raw_cards_by_key, strategy_cards_meta=strategy_cards_meta,
        ledger=ledger, stop_reason=final_stop_reason, finished_at=clock(),
        primary=primary, targets=targets, total_budget=total_budget,
        time_budget_reached=time_budget_reached,
    )
    return StrategyCardRunResult(
        comparison=comparison, outcomes_by_key=outcomes_by_key,
        business_by_key=business_by_key, original_infeasible_batch_refs=infeasible_batch_refs,
    )


__all__ = ["CardBuildBundle", "StrategyCardRunResult", "StrategyCardsInfeasible", "run_strategy_cards"]
