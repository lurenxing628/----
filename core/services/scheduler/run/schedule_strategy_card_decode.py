"""策略卡底层解码、切点索引采样与受挤老工序副机台松弛。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from core.algorithm_contracts.resource_pool import ResourcePool
from core.algorithm_contracts.types import OpForScheduleAlgo, ScheduleResult
from core.algorithm_contracts.value_domains import INTERNAL
from core.algorithms.evaluation_completion import prepare_evaluation_context
from core.algorithms.greedy.auto_assign import fixed_resource_inputs, prepare_resource_candidates
from core.algorithms.greedy.schedule_params import used_params_record
from core.algorithms.greedy.scheduler import GreedyScheduler
from core.models.batch import (
    DeliveryScope,
    RushStats,
    batch_delivery_verdict,
    batch_result_summary,
    overdue_batch_stats,
    rush_stats,
)
from core.models.enums import RunCandidateStrategyRole, SortStrategy
from core.services.scheduler.run.baseline_retention_seeds import (
    BaselineFillIndex,
    closed_fill_set,
)
from core.services.scheduler.run.optimizer.config import resolve_optimizer_config
from core.services.scheduler.run.optimizer.shared_archive import SharedScheduleArchive
from core.services.scheduler.run.optimizer.shared_budget import SharedSearchSkip
from core.services.scheduler.run.optimizer.shared_decode import SharedDecodeSession, decode_and_metrics
from core.services.scheduler.run.schedule_graph_report import prepare_schedule_graph_for_dispatch
from core.services.scheduler.run.schedule_input_contracts import (
    SolverInput,
    SolverResources,
)
from core.services.scheduler.run.schedule_seed_contracts import coerce_seed_results
from core.services.scheduler.run.schedule_shared_optimizer import resolve_construction_dispatch
from core.services.scheduler.run.schedule_shared_search import SharedProcessLedger
from core.services.scheduler.run.schedule_strategy_card_process import DecodedCard, card_evaluations

MAX_CUTPOINTS = 16
_RELAX_EPSILON = timedelta(microseconds=3600)


@dataclass(frozen=True)
class CardBuildBundle:
    business: Any
    solver_input: SolverInput
    resources: SolverResources


def old_disruption(results: Sequence[ScheduleResult], fill_index: BaselineFillIndex) -> Tuple[int, timedelta]:
    by_op = {row.op_id: row for row in results}
    moved = 0
    shift = timedelta()
    intervals = fill_index.interval_by_op_id
    machines = fill_index.machine_by_op_id
    operators = fill_index.operator_by_op_id
    for oid in fill_index.retainable_op_ids:
        row = by_op.get(oid)
        if row is None:
            moved += 1
            continue
        orig_start, orig_end = intervals[oid]
        if (
            row.start_time != orig_start
            or row.end_time != orig_end
            or row.machine_id != machines[oid]
            or row.operator_id != operators[oid]
        ):
            moved += 1
        if row.end_time > orig_end:
            shift += row.end_time - orig_end
    return moved, shift


def machine_change_count(results: Sequence[ScheduleResult], plan_rows: Mapping[int, Mapping[str, Any]]) -> int:
    return sum(
        1
        for row in results
        if row.source == INTERNAL and row.op_id in plan_rows and row.machine_id != plan_rows[row.op_id]["machine_id"]
    )


def decode_single_card(
    bundle: CardBuildBundle,
    *,
    strategy: SortStrategy,
    targets: Tuple[str, ...],
    primary: str,
    ledger: SharedProcessLedger,
    phase: str,
    strategy_role: str,
    validate_fn: Callable[[Any, Any, Sequence[ScheduleResult], Sequence[Any]], Tuple[Any, Optional[str]]],
    retained_op_ids: FrozenSet[int],
) -> Tuple[Optional[DecodedCard], Optional[str], bool]:
    solver_input = bundle.solver_input
    resources = bundle.resources
    to_schedule = solver_input.to_schedule
    cfg = solver_input.config
    clock, started_at = ledger.budget.clock, ledger.budget.started_at
    action_start = clock()
    decoder_calls_before = ledger.accounting.actual_decoder_calls
    seeds = coerce_seed_results(solver_input.seeds.seed_results)
    preparation = prepare_schedule_graph_for_dispatch(solver_input, resource_pool=resources.resource_pool)
    dispatch_modes, graph_enabled = resolve_construction_dispatch(
        preparation.graph_ready_context, configured_modes=(cfg.dispatch_mode,)
    )
    weights = resolve_optimizer_config(cfg).strategy_params if strategy == SortStrategy.WEIGHTED else None
    scheduler = GreedyScheduler(calendar_service=resources.calendar_engine, config_service=cfg)
    evaluation_context = prepare_evaluation_context(
        batches=solver_input.batches, expected_operations=solver_input.expected_operations, seed_results=seeds,
        changeover_background=solver_input.changeover_background,
    )
    archive = SharedScheduleArchive(
        primary, targets, evaluation_context.batch_by_op_id, evaluation_context.batch_ids,
        identities=ledger.identities,
    )
    decode_session = SharedDecodeSession(
        archive=archive, budget=ledger.budget, scheduler=scheduler, operations=to_schedule,
        batches=solver_input.batches, required_hours_by_op_id=solver_input.required_hours_by_op_id,
        seed_results=seeds, historical_occupancies=solver_input.seeds.historical_occupancies,
        downtime_map=resources.downtime_map, resource_pool=resources.resource_pool,
        graph_ready_context=preparation.graph_ready_context, start_dt=solver_input.start,
        end_date=solver_input.end_date, readiness_gate_enabled=solver_input.readiness_gate_enabled,
        event_sink=lambda fact: ledger.record_event(fact, search_objective=primary, phase=phase),
        evaluation_context=evaluation_context, accounting=ledger.accounting,
        pre_excluded_failures=solver_input.pre_excluded_failures,
    )
    try:
        decoded_eval = decode_and_metrics(
            decode_session=decode_session, objective_name=primary, strategy=strategy, strategy_params=weights,
            batch_order_override=(), dispatch_mode=dispatch_modes[0], dispatch_rule=cfg.dispatch_rule,
            graph_enabled=graph_enabled, graph_score_enabled=False, graph_priority_key_by_op_id=None,
            resource_pair_rank={},
        )
    except SharedSearchSkip as exc:
        action_end = clock()
        ledger.budget.record_action(
            primary, phase, action_end - action_start, new_decisions=0, reused_decisions=0,
            initial=True, skip_reason=exc.reason,
        )
        ledger.record_action(
            {
                "search_objective": primary, "phase": phase,
                "started_elapsed_ms": max(int((action_start - started_at) * 1000), 0),
                "finished_elapsed_ms": max(int((action_end - started_at) * 1000), 0),
                "elapsed_ms": max((action_end - action_start) * 1000.0, 0.0),
                "evaluation_count": 0, "verified_evaluation_count": 0,
                "new_decisions": 0, "reused_decisions": 0, "skip_reason": exc.reason,
                "improved_objectives": [], "strategy_role": strategy_role,
            },
            decoder_calls_before=decoder_calls_before,
        )
        return None, None, True

    receipt = decoded_eval.receipt
    results = decoded_eval.results
    summary = decoded_eval.summary
    metrics = decoded_eval.metrics
    decode_ms = float(receipt["current_elapsed_ms"])
    used_params = used_params_record(
        strategy=decoded_eval.used_strategy, weights=weights, graph_ready_profile=None,
        dispatch_mode=decoded_eval.used_params["dispatch_mode"],
        dispatch_rule=decoded_eval.used_params["dispatch_rule"],
        auto_assign_enabled=cfg.auto_assign_enabled,
    )
    entry = archive.entry(decoded_eval.entry_id)
    scope = entry.score_scope
    evals, raw_scores = card_evaluations(scope, entry.evaluations, targets)
    outcome, error_msg = validate_fn(bundle.business, resources.calendar_engine, results, summary.failure_details)
    verified = outcome is not None
    initialized: Tuple[str, ...] = ()
    improved: Tuple[str, ...] = ()
    if verified:
        decode_session.bind_observation(
            receipt, decoded_eval.entry_id, True,
            candidate={"runtime_ms": decode_ms, "initial_decode_runtime_ms": decode_ms},
        )
        initialized, improved = ledger.observe_verified(scope, entry.evaluations)
    strict_improvements = list(improved) if verified and scope.is_complete else []
    action_end = clock()
    obs_elapsed_ms = max(int((action_end - started_at) * 1000), 0)
    obs_fact: Dict[str, Any] = {
        "event_type": "archive_observation", "origin": phase,
        "dispatch_mode": used_params["dispatch_mode"], "dispatch_rule": used_params["dispatch_rule"],
        "strategy": decoded_eval.used_strategy.value, "request_id": receipt["request_id"],
        "source_event_ref": receipt["source_event_ref"], "execution_kind": receipt["execution_kind"],
        "elapsed_ms": obs_elapsed_ms, "verified": verified, "entry_id": decoded_eval.entry_id,
        "reason": None if verified else (error_msg or "publication_validation_failed"),
        "content_reused": False, "restored": False,
        "initialized_objectives": list(initialized), "improved_objectives": strict_improvements,
        "decode_receipt": dict(receipt), "strategy_role": strategy_role,
    }
    if verified:
        obs_fact["score_scope"] = scope
        obs_fact["evaluations"] = {
            t: {"field_order": list(entry.evaluations[t].field_order), "score": list(raw_scores[t])}
            for t in targets
        }
        if not scope.is_complete:
            obs_fact["partial_group_improved_objectives"] = list(improved)
    obs_event_id = ledger.record_event(obs_fact, search_objective=primary, phase=phase)
    ledger.budget.record_action(
        primary, phase, action_end - action_start,
        new_decisions=1 if verified else 0, reused_decisions=0,
        improved_objectives=strict_improvements,
        first_complete=verified and scope.is_complete, initial=True,
    )
    ledger.record_action(
        {
            "search_objective": primary, "phase": phase,
            "started_elapsed_ms": max(int((action_start - started_at) * 1000), 0),
            "finished_elapsed_ms": obs_elapsed_ms, "elapsed_ms": max((action_end - action_start) * 1000.0, 0.0),
            "evaluation_count": 1, "verified_evaluation_count": 1 if verified else 0,
            "new_decisions": 1 if verified else 0, "reused_decisions": 0, "skip_reason": None,
            "improved_objectives": strict_improvements, "strategy_role": strategy_role,
        },
        decoder_calls_before=decoder_calls_before,
    )
    if not verified:
        return None, error_msg, False
    return (
        DecodedCard(
            results=results, summary=summary, metrics=metrics, scope=scope, evaluations=evals,
            raw_scores=raw_scores, primary_score=raw_scores[primary],
            used_strategy=decoded_eval.used_strategy, used_params=used_params,
            dispatch_mode=used_params["dispatch_mode"], fallback_counts=decoded_eval.fallback_counts,
            preparation=preparation, outcome=outcome, business=bundle.business,
            retained_op_ids=retained_op_ids, elapsed_ms=entry.first_found_elapsed_ms,
            execution_kind=receipt["execution_kind"],
            entry_id=decoded_eval.entry_id, request_id=int(receipt["request_id"]),
            decode_event_id=int(receipt["source_event_ref"]),
            source_event_id=obs_event_id, phase=phase, origin_stage=phase,
        ),
        None,
        False,
    )


def _rush_competing_resources(
    algo_ops: Sequence[OpForScheduleAlgo], resource_pool: ResourcePool, rush_batch_ids: FrozenSet[str]
) -> Tuple[FrozenSet[str], FrozenSet[str]]:
    pool = resource_pool
    machines, operators = set(), set()
    for op in algo_ops:
        if op.source != INTERNAL or op.batch_id not in rush_batch_ids:
            continue
        if op.machine_id:
            machines.add(op.machine_id)
        if op.operator_id:
            operators.add(op.operator_id)
        if not pool.enabled or (op.machine_id is not None and op.operator_id is not None):
            continue
        cand_machines = pool.static_machine_candidates(op.machine_id, op.operator_id, op.op_type_id, op_id=op.id)
        for mid in cand_machines:
            machines.add(mid)
            if op.operator_id is None:
                operators.update(pool.qualified_operators_for_machine(mid, op.op_type_id, op_id=op.id))
    return frozenset(machines), frozenset(operators)


def competing_cutpoint_specs(
    *,
    algo_ops: Sequence[OpForScheduleAlgo],
    resource_pool: ResourcePool,
    fill_index: BaselineFillIndex,
    retained_op_ids: FrozenSet[int],
    rush_batch_ids: FrozenSet[str],
) -> List[Tuple[str, Optional[datetime]]]:
    """选出含“全保、全让”两端的最多 16 个有界切点规格，不在预算门与消费前预先计算全量闭包。"""
    rush_machines, rush_operators = _rush_competing_resources(algo_ops, resource_pool, rush_batch_ids)
    competing_starts = sorted(
        {
            fill_index.start_by_op_id[oid]
            for oid in retained_op_ids
            if (
                fill_index.machine_by_op_id[oid] in rush_machines
                or fill_index.operator_by_op_id[oid] in rush_operators
                or fill_index.batch_id_by_op_id[oid] in rush_batch_ids
            )
        },
        reverse=True,
    )
    raw_specs: List[Tuple[str, Optional[datetime]]] = [("keep_all", None)]
    raw_specs.extend(("cutoff", dt) for dt in competing_starts)
    raw_specs.append(("release_all", None))
    if len(raw_specs) > MAX_CUTPOINTS:
        last_idx = len(raw_specs) - 1
        sampled_indices = sorted({round(i * last_idx / (MAX_CUTPOINTS - 1)) for i in range(MAX_CUTPOINTS)})
        raw_specs = [raw_specs[i] for i in sampled_indices]
    return raw_specs


def resolve_cutpoint_retained(
    kind: str,
    cutoff: Optional[datetime],
    *,
    fill_index: BaselineFillIndex,
    retained_op_ids: FrozenSet[int],
) -> FrozenSet[int]:
    """按单个切点规格现场求出闭合底盘保留集合。"""
    if kind == "release_all":
        return frozenset()
    if cutoff is None:
        return retained_op_ids
    roots = {oid for oid in retained_op_ids if fill_index.start_by_op_id[oid] >= cutoff}
    return closed_fill_set(
        fill_index,
        retained_op_ids=retained_op_ids,
        release_roots=roots,
        stop_op_ids=frozenset(),
    )


def relax_squeezed_card(
    card_b: DecodedCard,
    *,
    orig_stats: RushStats,
    b_bundle: CardBuildBundle,
    derive_relaxed_card: Callable[[CardBuildBundle, FrozenSet[int]], CardBuildBundle],
    delivery_scope: DeliveryScope,
    active_chassis_batches: FrozenSet[str],
    load_baseline_batch_finishes: Callable[[], Mapping[str, datetime]],
    rush_batch_ids: FrozenSet[str],
    targets: Tuple[str, ...],
    primary: str,
    ledger: SharedProcessLedger,
    validate_card: Callable[[Any, Any, Sequence[ScheduleResult], Sequence[Any]], Tuple[Any, Optional[str]]],
) -> Tuple[DecodedCard, RushStats]:
    scheduled_ops_b, finishes_b = batch_result_summary(card_b.results)
    overdue_chassis: List[Tuple[str, datetime]] = []
    for bid in active_chassis_batches:
        if bid not in delivery_scope.expected_ops_by_batch:
            continue
        verdict = batch_delivery_verdict(
            bid, scheduled_ops_by_batch=scheduled_ops_b, finish_by_batch=finishes_b,
            expected_ops_by_batch=delivery_scope.expected_ops_by_batch,
            closed_out_ops_by_batch=delivery_scope.closed_out_ops_by_batch,
            due_by_batch=delivery_scope.due_by_batch,
        )
        _raw_due, deadline, _due_state, _due_issue = delivery_scope.due_by_batch[bid]
        if deadline is not None and verdict.known and verdict.is_overdue is True:
            overdue_chassis.append((bid, deadline))
    if not overdue_chassis:
        return card_b, orig_stats
    baseline_batch_finishes = load_baseline_batch_finishes()
    squeezed_batches = {
        bid
        for bid, deadline in overdue_chassis
        if bid in baseline_batch_finishes and baseline_batch_finishes[bid] < deadline
    }
    if not squeezed_batches:
        return card_b, orig_stats
    squeezed_ops = [op for op in b_bundle.solver_input.to_schedule if op.source == INTERNAL and op.batch_id in squeezed_batches]
    if not squeezed_ops:
        return card_b, orig_stats
    relaxed_bundle = derive_relaxed_card(b_bundle, frozenset(op.id for op in squeezed_ops))
    relaxed_pool = relaxed_bundle.resources.resource_pool
    orig_pool = b_bundle.resources.resource_pool
    if not any(
        set(prepare_resource_candidates((None, None, op.op_type_id), relaxed_pool, op_id=op.id).pairs)
        - set(prepare_resource_candidates(fixed_resource_inputs(op), orig_pool, op_id=op.id).pairs)
        for op in squeezed_ops
    ):
        return card_b, orig_stats
    relaxed_card, _, _ = decode_single_card(
        relaxed_bundle, strategy=SortStrategy.PRIORITY_FIRST, targets=targets, primary=primary,
        ledger=ledger, phase="local_search",
        strategy_role=RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value,
        validate_fn=validate_card, retained_op_ids=card_b.retained_op_ids,
    )
    if relaxed_card is None:
        return card_b, orig_stats
    if not (card_b.scope.scheduled_operation_ids <= relaxed_card.scope.scheduled_operation_ids):
        return card_b, orig_stats
    new_stats = rush_stats(
        relaxed_card.results, rush_batch_ids=rush_batch_ids,
        expected_ops_by_batch=delivery_scope.expected_ops_by_batch,
        closed_out_ops_by_batch=delivery_scope.closed_out_ops_by_batch,
        due_by_batch=delivery_scope.due_by_batch,
    )
    if not (new_stats.on_time_ids >= orig_stats.on_time_ids):
        return card_b, orig_stats
    if (-len(new_stats.on_time_ids), len(new_stats.unknown_ids), new_stats.known_tardiness) > (
        -len(orig_stats.on_time_ids), len(orig_stats.unknown_ids), orig_stats.known_tardiness + _RELAX_EPSILON
    ):
        return card_b, orig_stats
    b_old_ov, b_old_t = overdue_batch_stats(
        card_b.results, batch_ids=active_chassis_batches,
        expected_ops_by_batch=delivery_scope.expected_ops_by_batch,
        closed_out_ops_by_batch=delivery_scope.closed_out_ops_by_batch,
        due_by_batch=delivery_scope.due_by_batch,
    )
    r_old_ov, r_old_t = overdue_batch_stats(
        relaxed_card.results, batch_ids=active_chassis_batches,
        expected_ops_by_batch=delivery_scope.expected_ops_by_batch,
        closed_out_ops_by_batch=delivery_scope.closed_out_ops_by_batch,
        due_by_batch=delivery_scope.due_by_batch,
    )
    if r_old_ov < b_old_ov or (r_old_ov == b_old_ov and r_old_t < b_old_t - _RELAX_EPSILON):
        return relaxed_card, new_stats
    return card_b, orig_stats
