"""In-memory candidate computation. No worker admission, version allocation or publish."""

from dataclasses import replace
from datetime import datetime
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from core.algorithm_runtime.downtime import SegmentOverlapIndex
from core.errors import AppError
from core.models.workbench_piece_adoption import PieceAdoptionBlocked
from core.models.workbench_preflight import AdmittedRunInput, issue
from core.models.workbench_run_adoption import CandidateAdoptionBlocked, adoption_business_rejection
from core.models.workbench_run_compute import CandidateRunComputation, CandidateRunInputError
from core.services.scheduler.contracts.schedule_summary_types import SummaryBuildContext
from core.services.scheduler.resource_pool_builder import relax_internal_operations
from core.services.scheduler.run.baseline_retention_seeds import (
    BASELINE_FILL_SEED_SOURCE,
    build_baseline_fill_index,
    closed_fill_set,
    materialize_baseline_retention_seeds,
    select_baseline_fill_op_ids,
)
from core.services.scheduler.run.schedule_candidate_runner import run_candidate_comparison
from core.services.scheduler.run.schedule_candidate_summary import candidate_comparison_public_summary
from core.services.scheduler.run.schedule_input_seed_metadata import with_external_seed_metadata
from core.services.scheduler.run.schedule_strategy_cards import (
    CardBuildBundle,
    StrategyCardsInfeasible,
    run_strategy_cards,
)
from core.services.scheduler.summary.schedule_summary import build_result_summary
from core.services.workbench.facts.retention import RetentionSource
from core.services.workbench.facts.run_input_rows import fail
from core.shared.local_datetime import row_interval

from .candidate_adoption_constraints import (
    evaluate_schedule_constraints,
    prepare_schedule_validation_context,
)
from .compute_validation import prepare_candidate_validation_context, reject_empty_candidate
from .input import prepare_business_input, prepare_solver_input, select_scope
from .input_effort import prepare_operation_efforts
from .input_execution import UNPROVEN_RESOURCE_MESSAGE
from .input_runtime import (
    prepare_solver_resources,
    prove_solver_calendar_reachability,
    seed_uses_unproven_resource,
)
from .piece_adoption import prepare_piece_validation_context, validate_piece_candidate
from .preflight_facts import PreflightFacts
from .retained_seed_validation import HeldSeedLabel, format_held_time, validate_retained_seeds
from .schedule_occupancy_constraints import find_held_occupancy_conflicts


def compute_candidate_run(
    run_input: AdmittedRunInput, execution_projections, *, capture, dispositions, evaluated_at: datetime
) -> CandidateRunComputation:
    """Compute actual candidate rows from ``capture`` without touching any live connection; worker owns run lock."""
    with PreflightFacts.open(capture) as facts:
        facts.bind_execution_projections(execution_projections)
        business = prepare_business_input(
            run_input,
            execution_projections,
            facts=facts,
            selection=select_scope(facts, run_input.settings["batch_refs"]),
            evaluated_at=evaluated_at,
            admitted_dispositions=dispositions,
        )
        return _compute_in_read_snapshot(business)


def prepare_baseline_fill_seeds(
    business,
    baseline_fill_op_ids: FrozenSet[int],
    *,
    plan_rows: Mapping[int, Mapping[str, Any]],
    intervals_by_op_id: Optional[Mapping[int, Tuple[datetime, datetime]]] = None,
) -> List[Dict[str, Any]]:
    """把底盘保留工序集合一次物化为带合并外协组元数据的种子，供可行性校验、A/B 变体与采用重建共用。"""
    op_by_id = {op.id: op for op in business.operations}
    bf_seeds = materialize_baseline_retention_seeds(
        baseline_fill_op_ids,
        plan_rows=plan_rows,
        op_by_id=op_by_id,
        seed_source=BASELINE_FILL_SEED_SOURCE,
        intervals_by_op_id=intervals_by_op_id,
    )
    return with_external_seed_metadata(bf_seeds, groups=business.topology.group_by_op_id)


def derive_card_business_input(
    business,
    *,
    baseline_fill_seeds: Sequence[Dict[str, Any]],
):
    """在共享硬底 ``business`` 上派生单张策略卡的 ``SeedPreparation`` 与工时账（不重做业务准备、不重复物化种子）；
    ``baseline_fill_seeds`` 非空且已带合并外协组元数据（空集合的卡就是硬底本身）。"""
    bf_op_ids = frozenset(int(seed["op_id"]) for seed in baseline_fill_seeds)
    merged_seeds = sorted(
        [*business.seeds.seed_results, *baseline_fill_seeds],
        key=lambda seed: int(seed["op_id"]),
    )
    card_seeds = replace(
        business.seeds,
        frozen_op_ids=business.seeds.frozen_op_ids | bf_op_ids,
        seed_results=merged_seeds,
        to_schedule=[op for op in business.seeds.to_schedule if op.id not in bf_op_ids],
        retention_source_by_op_id={
            oid: (RetentionSource.BASELINE_FILL if oid in bf_op_ids else src)
            for oid, src in business.seeds.retention_source_by_op_id.items()
        },
    )
    card_efforts = prepare_operation_efforts(
        facts=business.facts,
        operations=business.operations,
        batches=business.batches,
        algo_ops=business.algo_ops,
        seeds=card_seeds,
        execution_facts=business.execution_guard.execution_facts,
        projections=business.execution_projections,
        closed_out_op_ids=business.closed_out_op_ids,
    )
    return replace(business, seeds=card_seeds, operation_efforts=card_efforts)


def derive_relaxed_card(bundle: CardBuildBundle, squeezed_op_ids: FrozenSet[int]) -> CardBuildBundle:
    """在既有策略卡输入上只松弛获准工序的人机，同步更新完整 ``algo_ops``、待排 ``to_schedule``、种子视图与本卡资源。"""
    solver_input = bundle.solver_input
    if not squeezed_op_ids or not solver_input.config.auto_assign_enabled:
        return bundle
    relaxed_algo_ops = relax_internal_operations(solver_input.algo_ops, squeezed_op_ids)
    relaxed_by_id = {op.id: op for op in relaxed_algo_ops}
    relaxed_to_schedule = [relaxed_by_id[op.id] for op in solver_input.to_schedule]
    relaxed_seeds = replace(solver_input.seeds, to_schedule=relaxed_to_schedule)
    relaxed_solver_input = replace(
        solver_input,
        algo_ops=relaxed_algo_ops,
        to_schedule=relaxed_to_schedule,
        seeds=relaxed_seeds,
    )
    relaxed_resources = replace(
        prepare_solver_resources(bundle.business, relaxed_solver_input),
        clock=bundle.resources.clock,
    )
    relaxed_solver_input, relaxed_resources = prove_solver_calendar_reachability(
        bundle.business, relaxed_solver_input, relaxed_resources
    )
    return CardBuildBundle(
        business=bundle.business,
        solver_input=relaxed_solver_input,
        resources=relaxed_resources,
    )


def validate_baseline_fill_feasibility(
    business,
    *,
    baseline_fill_seeds: Sequence[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], FrozenSet[int]]:
    """逐行复核已物化的可释放底盘种子原安排可行性，返回 (公开冲突列表, 个体不可行工序编号集合)；前后顺序沿
    ``business.topology`` 这份已受理的真实工艺关系核对，同批独立分件互不约束。"""
    if not baseline_fill_seeds:
        return [], frozenset()
    facts = business.facts
    raw_batches = [row for row in facts.capture.business_table("Batches") if row["batch_id"] in business.batches]
    raw_operations = [
        row for row in facts.capture.business_table("BatchOperations") if row["batch_id"] in business.batches
    ]
    raw_op_by_id = {row["id"]: row for row in raw_operations}

    conflicts: List[Dict[str, Any]] = []
    infeasible_ids = set()

    ledger_changes_by_op = {
        oid: {"disposition_kind": fact.disposition_kind, "continuation_eta": fact.continuation_eta}
        for oid, fact in business.execution_guard.execution_facts.items()
    }
    seed_issues = validate_retained_seeds(
        facts,
        facts.checks(),
        business.settings,
        raw_batches,
        raw_operations,
        baseline_fill_seeds,
        start=business.start,
        hold_window_bounds=business.seeds.freeze.hold_window,
        cycles=business.seeds.unscheduled_external_seed_by_op,
        ledger_changes_by_op=ledger_changes_by_op,
    )
    for item in seed_issues:
        infeasible_ids.add(item.op_id)
        conflicts.append(facts.public_issue(item.issue, raw_op_by_id[item.op_id]))

    bf_by_op = {row["op_id"]: row for row in baseline_fill_seeds}
    occ_conflicts = find_held_occupancy_conflicts(baseline_fill_seeds, business.execution_guard.execution_resource_segments)
    for oid, conflict in sorted(occ_conflicts.items()):
        if oid in infeasible_ids:
            continue
        infeasible_ids.add(oid)
        seed = bf_by_op[oid]
        held = HeldSeedLabel(seed, business.seeds.freeze.hold_window)
        res_label = f"设备 {conflict.resource_id}" if conflict.resource_kind == "machine_id" else f"人员 {conflict.resource_id}"
        span = f"{format_held_time(conflict.other_start)} 至 {format_held_time(conflict.other_end)}"
        problem = issue("locked_execution_resource_overlap", f"{held.text}，与{res_label}在 {span} 的实际占用重叠。")
        conflicts.append(facts.public_issue(problem, raw_op_by_id[oid]))

    # 用 SegmentOverlapIndex（设备/人员）与沿真实工艺关系的硬底端点（含续占首实开、未排暂停首实开与合并外协组）复核。
    completed = business.execution_guard.execution_completed_op_ids
    unproven_machines = business.execution_guard.unproven_machine_ids
    unproven_operators = business.execution_guard.unproven_operator_ids
    has_unproven = bool(unproven_machines or unproven_operators)
    hard_m_segs: Dict[str, List[Tuple[datetime, datetime]]] = {}
    hard_o_segs: Dict[str, List[Tuple[datetime, datetime]]] = {}
    for seed in business.seeds.seed_results:
        if seed["op_id"] not in completed and seed["source"] == "internal" and seed["start_time"] < seed["end_time"]:
            seg = (seed["start_time"], seed["end_time"])
            if seed["machine_id"] is not None:
                hard_m_segs.setdefault(seed["machine_id"], []).append(seg)
            if seed["operator_id"] is not None:
                hard_o_segs.setdefault(seed["operator_id"], []).append(seg)
    hard_m_idx = {mid: SegmentOverlapIndex(sorted(segs)) for mid, segs in hard_m_segs.items()}
    hard_o_idx = {op_key: SegmentOverlapIndex(sorted(segs)) for op_key, segs in hard_o_segs.items()}
    hard_bounds = business.fixed_bounds
    for seed in baseline_fill_seeds:
        oid = seed["op_id"]
        if oid in infeasible_ids:
            continue
        if has_unproven and seed_uses_unproven_resource(
            seed,
            completed=completed,
            unproven_machines=unproven_machines,
            unproven_operators=unproven_operators,
        ):
            infeasible_ids.add(oid)
            conflicts.append(
                facts.public_issue(
                    issue("execution_resource_interval_unknown", UNPROVEN_RESOURCE_MESSAGE),
                    raw_op_by_id[oid],
                )
            )
            continue
        start_t, end_t = seed["start_time"], seed["end_time"]
        if seed["source"] == "internal" and start_t < end_t:
            m_idx = hard_m_idx.get(seed["machine_id"]) if seed["machine_id"] is not None else None
            o_idx = hard_o_idx.get(seed["operator_id"]) if seed["operator_id"] is not None else None
            if (m_idx is not None and m_idx.shift_end(start_t, end_t) is not None) or (
                o_idx is not None and o_idx.shift_end(start_t, end_t) is not None
            ):
                infeasible_ids.add(oid)
                held = HeldSeedLabel(seed, business.seeds.freeze.hold_window)
                conflicts.append(
                    facts.public_issue(
                        issue("locked_resource_overlap", f"{held.text}，与硬底保留工序占用冲突。"),
                        raw_op_by_id[oid],
                    )
                )
                continue
        problem = hard_bounds.problem(oid, (start_t, end_t), group=business.topology.group_by_op_id.get(oid))
        if problem is not None:
            infeasible_ids.add(oid)
            held = HeldSeedLabel(seed, business.seeds.freeze.hold_window)
            problem_issue = (
                issue("external_cycle_locked_conflict", f"{held.text}，与同合并外协组的硬底保留工序周期不一致。")
                if problem == "merged_group_split"
                else issue("locked_predecessor_finish_conflict", f"{held.text}，与同批硬底保留工序的前后顺序冲突。")
            )
            conflicts.append(facts.public_issue(problem_issue, raw_op_by_id[oid]))

    return conflicts, frozenset(infeasible_ids)


def _prepare_publication_context(business, validation_context):
    """The shared row-check context of one card's publication; it reads no downtime (each checked row reads its own)."""
    if business.piece_scope is not None:
        return True, prepare_piece_validation_context(business, validation_context=validation_context)
    return False, prepare_schedule_validation_context(business, validation_context=validation_context)


def _validate_publication_candidate(business, calendar, results, *, is_piece: bool, context, failure_details):
    if is_piece:
        return validate_piece_candidate(
            prepared=business,
            calendar=calendar,
            payload=results,
            context=context,
            failure_details=failure_details,
        )
    outcome = evaluate_schedule_constraints(
        business,
        calendar,
        results,
        purpose="publication",
        context=context,
        failure_details=failure_details,
    )
    if outcome.issues:
        first = outcome.issues[0]
        fail(first["code"], first["message"])
    return outcome


def _validate_single_card_publication(
    card_business,
    calendar,
    results,
    failure_details,
    *,
    on_rejected: Callable[[CandidateRunInputError], None],
) -> Tuple[Optional[Any], Optional[str]]:
    """逐卡发布复核：复用唯一发布分派，单卡被业务规则拒绝（含分件拒绝）时记录类型化拒绝并返回 (None, 原因)，不终止整轮；
    存储与系统错误照常上抛，由后台作业记为失败。"""
    try:
        validation_context = prepare_candidate_validation_context(card_business)
        is_piece, context = _prepare_publication_context(card_business, validation_context)
        return _validate_publication_candidate(
            card_business, calendar, results, is_piece=is_piece, context=context, failure_details=failure_details
        ), None
    except CandidateRunInputError as exc:
        on_rejected(exc)
        return None, str(exc)
    except CandidateAdoptionBlocked as exc:
        extra = {"batch_id": exc.batch_id} if isinstance(exc, PieceAdoptionBlocked) and exc.batch_id is not None else {}
        on_rejected(CandidateRunInputError(exc.code, str(exc), issues=[issue(exc.code, str(exc), **extra)]))
        return None, str(exc)
    except AppError as exc:
        if not adoption_business_rejection(exc):
            raise
        on_rejected(CandidateRunInputError(exc.code.value, str(exc), issues=[issue(exc.code.value, str(exc))]))
        return None, str(exc)


def _candidate_outcomes(business, comparison, *, calendar, validation_context):
    outcomes = {}
    is_piece, context = _prepare_publication_context(business, validation_context)
    for candidate in comparison.candidates:
        outcomes[candidate.candidate_key] = _validate_publication_candidate(
            business,
            calendar,
            candidate.results,
            is_piece=is_piece,
            context=context,
            failure_details=candidate.summary.failure_details,
        )
    return outcomes


def _computation_state(business, comparison, outcomes):
    selected = comparison.selection.selected_plan
    selected_ids = outcomes[selected.candidate_key].validated_payload.scheduled_op_ids
    is_partial = (
        selected_ids != business.allowed_op_ids
        or any(row["status"] == "skipped" for row in business.dispositions)
    )
    return "partial" if is_partial else "complete"


def _build_result_summary(business, comparison, *, version: int, selected_payload):
    adopted_plan = comparison.selection.selected_plan
    summary_ctx = SummaryBuildContext(
        cfg=business.config,
        version=version,
        normalized_batch_ids=business.normalized_batch_ids,
        start_dt=business.start,
        end_date=business.end_date,
        batches=business.batches,
        operations=business.operations,
        results=adopted_plan.results,
        summary=adopted_plan.summary,
        used_strategy=adopted_plan.used_strategy,
        used_params=adopted_plan.used_params,
        algo_mode=adopted_plan.algo_mode,
        objective_name=adopted_plan.objective_name,
        time_budget_seconds=int(adopted_plan.time_budget_seconds),
        best_metrics=adopted_plan.metrics,
        missing_internal_resource_op_ids=business.missing_internal_resource_op_ids,
        scheduled_op_ids=selected_payload.scheduled_op_ids,
        freeze=business.seeds.freeze,
        readiness_gate_enabled=business.readiness_gate_enabled,
        fallback_counts=adopted_plan.fallback_counts,
        graph_analysis_public=adopted_plan.graph_analysis_public,
        graph_analysis_diagnostics=adopted_plan.graph_analysis_diagnostics,
        candidate_comparison_public=candidate_comparison_public_summary(comparison),
        execution_snapshot_op_ids=list(business.execution_guard.execution_snapshot_op_ids),
        execution_snapshot_op_count=business.execution_guard.execution_snapshot_op_count,
        t0=business.t0,
    )
    return build_result_summary(ctx=summary_ctx)


def _baseline_batch_finishes(facts, version: int) -> Dict[str, datetime]:
    archive = facts.capture.version_archive_scope(version)
    deferred_batches = {row["batch_id"] for row in archive.deferred.values()}
    finishes: Dict[str, datetime] = {}
    for row in archive.rows:
        bid = row["batch_id"]
        if bid in deferred_batches:
            continue
        _, end = row_interval(row)
        prev = finishes.get(bid)
        if prev is None or end > prev:
            finishes[bid] = end
    return finishes


def _compute_strategy_cards(business, chassis, active_chassis_batches: FrozenSet[str]) -> CandidateRunComputation:
    plan_rows = chassis.plan_rows
    guard = business.execution_guard
    raw_releasable = select_baseline_fill_op_ids(
        business.seeds.to_schedule,
        plan_rows=plan_rows,
        paused_op_ids=guard.execution_paused_op_ids,
    )
    fill_index = build_baseline_fill_index(raw_releasable, plan_rows=plan_rows, topology=business.topology)
    execution_anchors = (
        guard.execution_completed_op_ids
        | guard.execution_continuation_op_ids
        | frozenset(business.seeds.unscheduled_external_seed_by_op)
    )
    a_retained = closed_fill_set(
        fill_index,
        retained_op_ids=raw_releasable,
        release_roots=guard.execution_paused_op_ids,
        stop_op_ids=execution_anchors,
    )
    a_seeds = (
        prepare_baseline_fill_seeds(
            business, a_retained, plan_rows=plan_rows, intervals_by_op_id=fill_index.interval_by_op_id
        )
        if a_retained
        else []
    )
    a_seed_by_op = {seed["op_id"]: seed for seed in a_seeds}
    infeasible_conflicts, individually_infeasible = validate_baseline_fill_feasibility(
        business, baseline_fill_seeds=a_seeds
    )
    b_retained = closed_fill_set(
        fill_index,
        retained_op_ids=a_retained,
        release_roots=individually_infeasible,
        stop_op_ids=frozenset(),
    )
    raw_hard_solver_input = prepare_solver_input(business)
    stamped_business = (
        business
        if raw_hard_solver_input.seeds.seed_results is business.seeds.seed_results
        else replace(business, seeds=replace(business.seeds, seed_results=raw_hard_solver_input.seeds.seed_results))
    )
    raw_hard_resources = prepare_solver_resources(business, raw_hard_solver_input)
    hard_solver_input, hard_resources = prove_solver_calendar_reachability(
        business, raw_hard_solver_input, raw_hard_resources
    )
    if not hard_solver_input.to_schedule and not hard_solver_input.seeds.seed_results and not a_retained:
        reject_empty_candidate(business, failure_details=hard_solver_input.pre_excluded_failures)
    hard_bundle = CardBuildBundle(business=business, solver_input=hard_solver_input, resources=hard_resources)
    bundle_cache: Dict[FrozenSet[int], CardBuildBundle] = {frozenset(): hard_bundle}

    def derive_card(bf_ids: FrozenSet[int]) -> CardBuildBundle:
        cached = bundle_cache.get(bf_ids)
        if cached is not None:
            return cached
        bf_seeds = a_seeds if bf_ids == a_retained else [a_seed_by_op[oid] for oid in bf_ids]
        card_business = derive_card_business_input(stamped_business, baseline_fill_seeds=bf_seeds)
        card_solver = prepare_solver_input(card_business, base_solver_input=raw_hard_solver_input)
        card_resources = prepare_solver_resources(card_business, card_solver)
        card_solver, card_resources = prove_solver_calendar_reachability(card_business, card_solver, card_resources)
        bundle = CardBuildBundle(business=card_business, solver_input=card_solver, resources=card_resources)
        bundle_cache[bf_ids] = bundle
        return bundle

    last_rejection: Optional[CandidateRunInputError] = None

    def _record_rejection(err: CandidateRunInputError) -> None:
        nonlocal last_rejection
        last_rejection = err

    try:
        result = run_strategy_cards(
            hard_floor_bundle=hard_bundle,
            derive_card=derive_card,
            derive_relaxed_card=derive_relaxed_card,
            validate_card=lambda cb, cal, res, fd: _validate_single_card_publication(
                cb, cal, res, fd, on_rejected=_record_rejection
            ),
            plan_rows=plan_rows,
            load_baseline_batch_finishes=lambda: _baseline_batch_finishes(business.facts, business.baseline_version),
            active_chassis_batches=active_chassis_batches,
            fill_index=fill_index,
            infeasible_conflicts=infeasible_conflicts,
            a_retained_op_ids=a_retained,
            b_retained_op_ids=b_retained,
        )
    except StrategyCardsInfeasible as exc:
        assert last_rejection is not None
        raise last_rejection from exc
    selected_key = result.comparison.selection.selected_candidate_key
    selected_business = result.business_by_key[selected_key]
    selected_payload = result.outcomes_by_key[selected_key].validated_payload
    result_summary_obj = _build_result_summary(
        selected_business,
        result.comparison,
        version=business.baseline_version,
        selected_payload=selected_payload,
    )
    state = _computation_state(selected_business, result.comparison, result.outcomes_by_key)
    return CandidateRunComputation(
        candidate_comparison=result.comparison,
        result_summary_obj=result_summary_obj,
        candidate_outcomes=result.outcomes_by_key,
        state=state,
        candidate_inputs=result.business_by_key,
        original_infeasible_batch_refs=result.original_infeasible_batch_refs,
    )


def _compute_in_read_snapshot(business):
    """Private continuation after preparation in the current snapshot."""
    chassis = business.facts.active_chassis_scope(business.baseline_version)
    active_chassis_batches = chassis.batch_ids - business.closed_out_batch_ids
    if active_chassis_batches:
        return _compute_strategy_cards(business, chassis, active_chassis_batches)
    solver_input = prepare_solver_input(business)
    resources = prepare_solver_resources(business, solver_input)
    solver_input, resources = prove_solver_calendar_reachability(business, solver_input, resources)
    if not solver_input.to_schedule and not solver_input.seeds.seed_results:
        reject_empty_candidate(business, failure_details=solver_input.pre_excluded_failures)
    validation_context = prepare_candidate_validation_context(business)
    comparison = run_candidate_comparison(solver_input=solver_input, resources=resources)
    try:
        outcomes = _candidate_outcomes(
            business,
            comparison,
            calendar=resources.calendar_engine,
            validation_context=validation_context,
        )
    except CandidateAdoptionBlocked as exc:
        extra = {"batch_id": exc.batch_id} if isinstance(exc, PieceAdoptionBlocked) and exc.batch_id is not None else {}
        raise CandidateRunInputError(exc.code, str(exc), issues=[issue(exc.code, str(exc), **extra)]) from exc
    selected_payload = outcomes[comparison.selection.selected_candidate_key].validated_payload
    result_summary_obj = _build_result_summary(
        business,
        comparison,
        version=business.baseline_version,
        selected_payload=selected_payload,
    )
    state = _computation_state(business, comparison, outcomes)
    return CandidateRunComputation(
        candidate_comparison=comparison,
        result_summary_obj=result_summary_obj,
        candidate_outcomes=outcomes,
        state=state,
        candidate_inputs={candidate.candidate_key: business for candidate in comparison.candidates},
        original_infeasible_batch_refs=frozenset(),
    )
