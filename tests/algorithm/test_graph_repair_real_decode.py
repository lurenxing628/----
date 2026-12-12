"""Operation/resource decisions must be realized by formal SGS with fixed seeds."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta
from fractions import Fraction
from functools import partial
from itertools import islice
from types import SimpleNamespace
from typing import Any, Dict

from core.algorithm_contracts.resource_pool import DISABLED_RESOURCE_POOL, ResourcePool
from core.algorithm_contracts.types import ScheduleResult
from core.algorithms.evaluation import compute_metrics
from core.algorithms.evaluation_completion import prepare_evaluation_context
from core.algorithms.greedy.scheduler import prepare_native_schedule_inputs
from core.models.enums import SortStrategy
from core.services.scheduler.run.optimizer.candidate_fingerprint import (
    build_candidate_fingerprint,
    schedule_content_key,
)
from core.services.scheduler.run.optimizer.graph.candidates import (
    PreparedDecisionFeatures,
    evaluate_graph_ready_candidate,
)
from core.services.scheduler.run.optimizer.graph.iterated_greedy import IteratedGreedySearch
from core.services.scheduler.run.optimizer.graph.iterated_greedy_contract import (
    IteratedGreedyLimits,
    ig_decode_profile,
    new_iterated_greedy_report,
)
from core.services.scheduler.run.optimizer.graph.iterated_greedy_moves import parent_from_candidate
from core.services.scheduler.run.optimizer.graph.repair import EliteRepairPool
from core.services.scheduler.run.optimizer.graph.repair_contract import EliteRepairLimits
from core.services.scheduler.run.optimizer.graph.repair_decisions import (
    RepairDecision,
    iter_resource_decisions,
    prepare_repair_parent,
    prepare_repair_scope,
)
from core.services.scheduler.run.optimizer.graph.repair_neighbors import RepairNeighborhood
from core.services.scheduler.run.optimizer.graph.repair_portfolio import (
    ParentRepairPortfolio,
    RepairPortfolio,
    build_repair_portfolio,
)
from core.services.scheduler.run.optimizer.graph.v2_features import enrich_graph_ready_v2_metrics
from core.services.scheduler.run.optimizer.graph.v2_ranks import build_v2_common_rank_cache
from core.services.scheduler.run.optimizer.graph_ready_feature_basis import (
    BATCH_WORKLOAD_BASIS,
    SUCCESSOR_WORKLOAD_BASIS,
    GraphReadyFeatureViews,
)
from core.services.scheduler.run.optimizer.graph_ready_profiles import resolve_v2_profiles
from core.services.scheduler.run.optimizer.local_search_state import LocalSearchState
from core.services.scheduler.run.optimizer.shared_archive import CandidateArchiveRef
from core.services.scheduler.run.optimizer.shared_budget import SharedSearchSkip
from core.services.scheduler.run.schedule_shared_search import open_shared_search
from tests._support.algo_operations import make_batch, make_schedule_result
from tests._support.optimizer_graph_ready_benchmark import (
    BASE_BATCH_ORDER,
    START_DT,
    ContinuousCalendar,
    _scheduler,
    graph_ready_benchmark_batches,
    graph_ready_benchmark_context,
    graph_ready_benchmark_operations,
)
from tests._support.schedule_decode import (
    NO_END_DATE,
    prepared_metrics,
    required_hours_by_op_id,
    shared_process_ledger,
    unbounded_search_budget,
)
from tests._support.shared_schedule_archive import detached_report


def test_fixed_decision_features_admit_effective_profiles_once_and_preserve_raw_errors(monkeypatch):
    from core.services.scheduler.run.optimizer.graph import candidates

    operations, batches = graph_ready_benchmark_operations(), graph_ready_benchmark_batches()
    context = graph_ready_benchmark_context()
    preparation = prepare_native_schedule_inputs(
        {}, scheduler=_scheduler(), operations=operations, batches=batches,
        required_hours_by_op_id=required_hours_by_op_id(operations, batches), seed_results=[], resource_pool=DISABLED_RESOURCE_POOL,
        historical_occupancies=(),
        graph_ready_context=context)
    metrics = enrich_graph_ready_v2_metrics(
        context["node_metrics_by_op_id"], operations_by_id={op.id: op for op in operations}, batches=batches,
        start_dt=START_DT, graph_ready_context=context, calendar_service=ContinuousCalendar(),
        downtime_map={}, seed_results=[], readiness_gate_enabled=False, budget=unbounded_search_budget(),
        native_preparation=preparation,
    )
    assert metrics is not None
    owner = PreparedDecisionFeatures(metrics)
    profiles = resolve_v2_profiles(seed=0, objective_name="min_overdue")
    profile = next(item for item in profiles if item.formula_version.startswith("graph_ready_v2")
                   and item.feature_basis == SUCCESSOR_WORKLOAD_BASIS
                   and item.formula_slug != "graph_due_hybrid")
    original = deepcopy((metrics, owner.ranks_by_basis))
    compute = candidates._priority_keys_for_profile
    calls = []

    def counted(*args, **kwargs):
        calls.append(kwargs["profile"])
        return compute(*args, **kwargs)

    monkeypatch.setattr(candidates, "_priority_keys_for_profile", counted)
    first = owner.priority_keys_for_profile(profile)
    assert owner.priority_keys_for_profile(
        replace(profile, slug="repair-label", candidate_origin="graph_ready_v2_repaired")) is first
    assert owner.priority_keys_for_profile(
        replace(profile, candidate_origin="graph_ready_v2_iterated_greedy")) is first
    # Non-graph_due_hybrid v2 formulas do not consume effective_weights, so weight changes hit cache.
    assert owner.priority_keys_for_profile(
        replace(profile, effective_weights=dict(profile.effective_weights, critical_path=99.0))) is first
    assert len(calls) == 1
    for changed in (replace(profile, formula_slug="spt" if profile.formula_slug != "spt" else "edd"),
                    replace(profile, feature_basis=BATCH_WORKLOAD_BASIS),
                    replace(profile, jitter_seed=profile.jitter_seed + 1)):
        owner.priority_keys_for_profile(changed)
    assert len(calls) == 4
    # graph_due_hybrid consumes effective_weights, so weight changes invalidate its cached keys.
    hybrid = replace(profile, formula_slug="graph_due_hybrid")
    hybrid_first = owner.priority_keys_for_profile(hybrid)
    hybrid_reweighted = owner.priority_keys_for_profile(
        replace(hybrid, effective_weights=dict(hybrid.effective_weights, critical_path=99.0)))
    assert hybrid_reweighted is not hybrid_first
    assert len(calls) == 6
    assert (metrics, owner.ranks_by_basis) == original


def test_real_operation_and_qualified_resource_move_preserves_seed_dag_and_downtime(monkeypatch):
    from core.services.scheduler.run.optimizer.graph import candidates

    operations, batches = graph_ready_benchmark_operations(), graph_ready_benchmark_batches()
    operations[2].machine_id = operations[2].operator_id = None
    context = graph_ready_benchmark_context()
    seed = ScheduleResult(op_id=99, op_code="FIXED", batch_id="B_LONG", seq=0,
                          machine_id="MC-BENCH", operator_id="OP-BENCH", op_type_name="BENCH",
                          start_time=START_DT, end_time=START_DT + timedelta(hours=1))
    context["fixed_op_ids"] = {99}
    context["predecessor_op_ids_by_op_id"].update({99: set(), 1: {99}, 2: {1}})
    context["successor_op_ids_by_op_id"].update({99: {1}, 1: {2}})
    pool = ResourcePool(enabled=True, machines_by_op_type={"OT-BENCH": ("MC-BENCH", "MC-ALT")},
                        machines_by_operator={},
                        operators_by_machine={"MC-BENCH": ("OP-BENCH",), "MC-ALT": ("OP-ALT",)},
                        pair_rank={}, operator_skills=None)
    downtime = {"MC-ALT": [(START_DT, START_DT + timedelta(hours=4))]}
    original = deepcopy((operations, context, pool, seed))
    preparation = prepare_native_schedule_inputs(
        downtime, scheduler=_scheduler(), operations=operations, batches=batches,
        required_hours_by_op_id=required_hours_by_op_id(operations, batches), seed_results=[seed],
        historical_occupancies=(),
        resource_pool=pool, graph_ready_context=context)
    metrics = enrich_graph_ready_v2_metrics(
        context["node_metrics_by_op_id"], operations_by_id={op.id: op for op in operations}, batches=batches,
        start_dt=START_DT, seed_results=[seed], downtime_map=downtime,
        graph_ready_context=context, calendar_service=ContinuousCalendar(),
        readiness_gate_enabled=False, budget=unbounded_search_budget(), native_preparation=preparation,
    )
    assert metrics is not None
    features = PreparedDecisionFeatures(metrics)
    base_profile = next(p for p in resolve_v2_profiles(seed=0, objective_name="min_overdue")
                        if p.slug == "v2_seeded_micro_perturbation")
    profile = replace(base_profile, candidate_origin="graph_ready_v2_repaired", candidate_policy="elite_repair")

    sessions, seed_results = [], [seed]

    def open_session(decoder_operations):
        session = open_shared_search(
            objective_name="min_overdue", scheduler=_scheduler(), operations=decoder_operations, batches=batches,
            required_hours_by_op_id=required_hours_by_op_id(decoder_operations, batches), seed_results=seed_results,
            historical_occupancies=(),
            downtime_map=downtime, resource_pool=pool, graph_ready_context=context, start_dt=START_DT,
            end_date=NO_END_DATE, readiness_gate_enabled=False,
            ledger=shared_process_ledger("min_overdue", deadline=10.0)).decode_session
        sessions.append(session)
        return session

    def run(decoder_operations, *, decode_profile, order, repair=None):
        session = open_session(decoder_operations)
        return evaluate_graph_ready_candidate(
            profile=decode_profile, strategy=SortStrategy.PRIORITY_FIRST, params=None, order=order,
            dispatch_rule="slack", objective_name="min_overdue", version=0,
            repair=repair, decode_session=session, prepared_decision_features=features,
        )

    # Explicit decisions are generated from a decoded parent: decode one plain profile first,
    # with operation 3 on its benchmark pair as the parent's actual selection.
    assigned = deepcopy(operations)
    assigned[2].machine_id, assigned[2].operator_id = "MC-BENCH", "OP-BENCH"
    plain_parent = run(assigned, decode_profile=base_profile, order=list(BASE_BATCH_ORDER))
    preparation = sessions[-1].native_preparation
    decoded_parent = prepare_repair_parent(
        plain_parent, scope=prepare_repair_scope({op.id: op for op in operations}, preparation),
    )

    def unused_ranking(*args, **kwargs):
        raise AssertionError("Explicit decisions must not prepare discarded profile ranks")

    monkeypatch.setattr(candidates, "normalized_v2_metrics_by_op_id", unused_ranking)

    def decode(machine, operator, *, decision=None, decoder_operations=None, parent=None):
        decision = decision or RepairDecision(tuple(BASE_BATCH_ORDER), (1, 3, 4, 2), ((3, machine, operator),))
        return run(decoder_operations or operations, decode_profile=profile, order=list(decision.batch_order),
                   repair=(decision, parent or decoded_parent))

    same_resource = decode("MC-BENCH", "OP-BENCH")
    alternative = decode("MC-ALT", "OP-ALT")
    rows = {row.op_id: row for row in alternative["results"]}
    assert alternative["summary"].failed_ops == 0
    assert rows[99] == seed
    assert rows[1].start_time >= seed.end_time
    assert rows[2].start_time >= rows[1].end_time
    assert rows[3].machine_id == "MC-ALT" and rows[3].operator_id == "OP-ALT"
    assert rows[3].start_time >= downtime["MC-ALT"][0][1]
    assert rows[3].start_time < next(row.start_time for row in same_resource["results"] if row.op_id == 3)
    assert (operations, context, pool, seed) == original
    first = build_candidate_fingerprint(same_resource, objective_name="min_overdue", parent_fingerprint=None, seen_output_fingerprints=[])
    second = build_candidate_fingerprint(alternative, objective_name="min_overdue", parent_fingerprint=first,
                                         seen_output_fingerprints=[first.output_key])
    assert second.output_key != first.output_key
    assert second.fingerprint_changed and not second.same_as_seen

    # Subsequent stages inherit both real selections even when the old decision is stale.
    mutable_operations = deepcopy(operations)
    mutable_operations[3].machine_id = mutable_operations[3].operator_id = ""
    stale_parent = dict(alternative, decoded_batch_order=tuple(reversed(BASE_BATCH_ORDER)), repair_decision={
        "resource_overrides": [[3, "MC-BENCH", "OP-BENCH"], [4, "MC-ALT", "OP-ALT"]],
        "operation_order": [2, 4, 3, 1],
    })
    inherited = ((3, "MC-ALT", "OP-ALT"), (4, "MC-BENCH", "OP-BENCH"))
    stale_prepared = prepare_repair_parent(
        stale_parent, scope=prepare_repair_scope({op.id: op for op in mutable_operations}, preparation),
    )
    parent = parent_from_candidate(stale_parent, prepared=stale_prepared)
    assert parent is not None and parent.inherited == inherited
    assert parent.order.index(1) < parent.order.index(2)
    portfolio = build_repair_portfolio(
        operations=mutable_operations, metrics_by_op_id=metrics.successor, start_dt=START_DT, seed=0,
        objective_name="min_overdue", prepared_parent=stale_prepared,
    )
    assert portfolio.batches.order == parent.batch_order
    decisions = list(portfolio.decisions())
    pure_order = [(kind, decision) for kind, decision in decisions if kind != "resource_alternative"]
    assert pure_order and all(decision.resource_overrides == inherited for _, decision in pure_order)
    assert any(kind in ("critical_block_swap", "operation_time_insert") for kind, _ in pure_order)
    resource_moves = [decision for kind, decision in decisions if kind == "resource_alternative"]
    assert resource_moves
    for decision in resource_moves:
        assert decision.operation_order == parent.order
        assert sum(left != right for left, right in zip(decision.resource_overrides, inherited)) == 1

    # Both basis variants consume the same decoded parent facts, including qualified selections.
    from core.services.scheduler.run.optimizer import shared_decode
    from core.services.scheduler.run.optimizer.graph import repair_decisions

    mutable_session = open_session(mutable_operations)
    counts = {}
    with monkeypatch.context() as patch:
        # The decoded batch order is computed once at the decode boundary; parent preparation only reads it.
        for module, name in ((repair_decisions, "_decoded_rows"),
                             (repair_decisions, "decoded_topological_order"),
                             (repair_decisions, "resource_timeline_groups"), (shared_decode, "decoded_batch_order")):
            original_helper = getattr(module, name)

            def counted(*args, _name=name, _helper=original_helper, **kwargs):
                counts[_name] = counts.get(_name, 0) + 1
                return _helper(*args, **kwargs)

            patch.setattr(module, name, counted)

        profiles = resolve_v2_profiles(seed=0, objective_name="min_overdue")
        successor = next(item for item in profiles if item.feature_basis == SUCCESSOR_WORKLOAD_BASIS
                         and item.formula_version.startswith("graph_ready_v2"))
        baseline = next(item for item in profiles if item.feature_basis == BATCH_WORKLOAD_BASIS
                        and item.formula_version.startswith("graph_ready_v2"))
        elite_pool = EliteRepairPool(
            limits=EliteRepairLimits(), objective_name="min_overdue",
            seed=0, best=stale_parent, report_state=detached_report("min_overdue"), decode_session=mutable_session,
            decision_features=features,
        )
        # The repair scope shares the session's one operation index.
        assert elite_pool.scope.operations_by_id is mutable_session.operations_by_id
        elite = elite_pool.make_elite(stale_parent, successor)
        prepared_parent = elite["prepared_parent"]
        elite_pool.add_basis_variant(elite, baseline)
        assert elite["prepared_parent"] is prepared_parent
        assert len(elite["neighborhood"].variants) == 2
        other_elite = elite_pool.make_elite(dict(stale_parent), successor)
        assert other_elite["prepared_parent"] is prepared_parent
        rebuilt_wrapper = dict(stale_parent, archive_ref=CandidateArchiveRef(stale_parent["archive_ref"].entry_id))
        assert elite_pool.prepare_parent(rebuilt_wrapper) is prepared_parent
        # The iterated-greedy start pool builds an elite's parent from the elite's own preparation.
        ig_parent = parent_from_candidate(stale_parent, prepared=elite["prepared_parent"])
        assert ig_parent is not None
        assert ig_parent.predecessors is prepared_parent.predecessors
        assert ig_parent.successors is prepared_parent.successors
        # The IG start and its start pool ask for the same candidate again: it is prepared only once.
        assert elite_pool.prepare_parent(stale_parent) is prepared_parent
        elite_pool.sync_ig_candidates(rebuilt_wrapper)
        assert elite_pool._parent_key(stale_parent) in elite_pool._prepared_parents
        elite_pool.sync_ig_candidates()
        assert not elite_pool._prepared_parents
        _, internal_overrides = repair_decisions.repair_decision_inputs(
            RepairDecision(parent.batch_order, parent.order, inherited), prepared_parent)
        assert internal_overrides == {3: ("MC-ALT", "OP-ALT"), 4: ("MC-BENCH", "OP-BENCH")}
        assert counts == {"_decoded_rows": 1, "decoded_topological_order": 1, "resource_timeline_groups": 1}
        assert prepared_parent.inherited_resources == inherited
        assert prepared_parent.operation_order == parent.order
        assert all(portfolio.inherited_resources is prepared_parent.inherited_resources
                   for _profile, portfolio in elite["neighborhood"].variants)
    pure_decoded = decode(None, None, decision=pure_order[0][1], decoder_operations=mutable_operations,
                          parent=prepared_parent)
    pure_rows = {row.op_id: row for row in pure_decoded["results"]}
    assert pure_rows[99] == seed
    assert (pure_rows[3].machine_id, pure_rows[3].operator_id) == ("MC-ALT", "OP-ALT")
    assert (pure_rows[4].machine_id, pure_rows[4].operator_id) == ("MC-BENCH", "OP-BENCH")
    assert pure_rows[2].start_time >= pure_rows[1].end_time
    assert pure_rows[3].start_time >= downtime["MC-ALT"][0][1]

    # A resource-free point event contributes no invented pair; external rows and fixed seeds stay out.
    event_operations = deepcopy(mutable_operations)
    event_operations[3].source = "external"
    event_parent = dict(stale_parent, results=[replace(row, machine_id=None, operator_id=None, end_time=row.start_time)
                                             if row.op_id == 3 else row for row in alternative["results"]])
    event_prepared = prepare_repair_parent(
        event_parent, scope=prepare_repair_scope({op.id: op for op in event_operations}, preparation),
    )
    assert event_prepared.inherited_resources == ()
    assert list(iter_resource_decisions(batch_order=parent.batch_order,
                                        operation_order=parent.order, prepared_parent=event_prepared)) == []
    assert (operations, context, pool, seed) == original


def test_repair_positions_and_move_prefixes_preserve_exact_consumption(monkeypatch):
    from core.services.scheduler.run.optimizer import neighborhood_move_support, neighborhood_moves
    from core.services.scheduler.run.optimizer.graph import operation_neighbors

    order = tuple("B" + str(index) for index in range(10))
    batches = RepairNeighborhood(order, tuple(("adjacent_swap", index, index + 1) for index in range(9)))
    portfolio = RepairPortfolio(batches, (), ())
    profile = next(p for p in resolve_v2_profiles(seed=0, objective_name="min_overdue") if p.slug == "v2_seeded_micro_perturbation")
    expanded = []
    expand = RepairPortfolio._batch_decision

    def counted_expand(self, index):
        expanded.append(index)
        return expand(self, index)

    monkeypatch.setattr(RepairPortfolio, "_batch_decision", counted_expand)
    consumed = list(islice(portfolio.decisions(), 8))
    assert len(consumed) == 8 and expanded == list(range(8))
    expanded.clear()
    parent = ParentRepairPortfolio(((profile, portfolio),))
    ninth = next(parent.profiled_decisions({profile.feature_basis: 8}))
    assert expanded == [8] and ninth[1].batch_order == order[:8] + (order[9], order[8])
    other = replace(profile, feature_basis=SUCCESSOR_WORKLOAD_BASIS)
    added = parent.with_variant(other, portfolio)
    expanded.clear()
    stream = added.profiled_decisions({profile.feature_basis: 8, other.feature_basis: 0})
    assert next(stream) == ninth
    assert next(stream)[2] is other and expanded == [8, 0]
    assert added.candidate_count == 18 and parent.candidate_count == 9

    # The real elite visit also stops before expanding an unconsumed ninth move.
    from core.services.scheduler.run.optimizer.graph import repair

    empty_graph = {"schedulable_op_ids": set(), "fixed_op_ids": set(), "sort_key_by_op_id": {},
                   "predecessor_op_ids_by_op_id": {}, "successor_op_ids_by_op_id": {}}
    session = open_shared_search(
        objective_name="min_overdue", scheduler=_scheduler(), operations=[], batches={}, required_hours_by_op_id={},
        seed_results=[], downtime_map={}, resource_pool=DISABLED_RESOURCE_POOL, graph_ready_context=empty_graph, start_dt=START_DT,
        historical_occupancies=(),
        end_date=NO_END_DATE, readiness_gate_enabled=False,
        ledger=shared_process_ledger("min_overdue", deadline=10.0)).decode_session
    visit_report = detached_report("min_overdue")
    empty = GraphReadyFeatureViews(successor={}, baseline={})
    visit_pool = EliteRepairPool(
        limits=EliteRepairLimits(), objective_name="min_overdue",
        seed=0, best=None, report_state=visit_report, decode_session=session,
        decision_features=PreparedDecisionFeatures(empty),
    )
    visit_candidate = {"archive_ref": CandidateArchiveRef(1), "results": [],
                       "decoded_batch_order": ()}
    elite = {"neighborhood": parent, "candidate": visit_candidate, "prepared_parent": None, "decision_offset": 0,
             "stream_offsets": {}}

    def skipped_neighbor(**_kwargs):
        # A neighbour the shared session declines to decode (production skip reason) still yields once.
        raise SharedSearchSkip("seen_without_payload")

    visit_kwargs: Dict[str, Any] = dict(
        elite=elite, state=SimpleNamespace(best=None), evaluate=skipped_neighbor,
        report_state=visit_report,
        improved_elites=[],
        active_groups=([elite],),
    )
    expanded.clear()
    assert len(list(repair._repair_one_elite(visit_pool, **visit_kwargs))) == 8
    assert expanded == list(range(8))
    expanded.clear()
    assert len(list(repair._repair_one_elite(visit_pool, **visit_kwargs))) == 1
    assert expanded == [8] and elite["decision_offset"] == 9

    generated = []

    def family(kind):
        def moves(timeline, *args):
            for index in range(10):
                generated.append((kind, timeline[0].op_id, index))
                yield kind, index + 1, index + 2
        return moves

    monkeypatch.setattr(operation_neighbors, "_critical_block_moves", family("critical_block_swap"))
    monkeypatch.setattr(operation_neighbors, "_time_insert_moves", family("operation_time_insert"))
    rows = {op_id: make_schedule_result(op_id=op_id, machine_id=None, operator_id=None, start_time=START_DT, end_time=START_DT) for op_id in (1, 2)}
    moves = operation_neighbors._operation_moves([[rows[1]], [rows[2]]], rows, {}, START_DT, "min_overdue",
                                                 latest=START_DT)
    assert next(moves) == ("critical_block_swap", 1, 2)
    assert generated == [("critical_block_swap", 1, 0), ("operation_time_insert", 1, 0)]

    inspected = []

    def valid_moves():
        for target in range(3, 12):
            inspected.append(target)
            yield "operation_time_insert", 1, target

    operation_order = tuple(range(1, 13))
    ranks = {op_id: index for index, op_id in enumerate(operation_order)}
    predecessors = {op_id: set() for op_id in operation_order}
    assert len(list(operation_neighbors._bounded_operation_orders(operation_order, ranks, predecessors, valid_moves(), 8))) == 8
    assert inspected == list(range(3, 11))
    inspected.clear()

    blocked_order = tuple(range(1, 36))
    blocked_ranks = {op_id: index for index, op_id in enumerate(blocked_order)}
    blocked_predecessors = {op_id: ({1} if op_id > 1 else set()) for op_id in blocked_order}

    def invalid_moves():
        for target in range(3, 36):
            inspected.append(target)
            yield "operation_time_insert", 1, target

    assert list(operation_neighbors._bounded_operation_orders(
        blocked_order, blocked_ranks, blocked_predecessors, invalid_moves(), 8
    )) == []
    assert inspected == list(range(3, 35))

    # Ordinary moves retain adjacent-row vs known-type-identity counting and the historical 0/1 tardy diagnostic.
    results = [ScheduleResult(op_id=index + 1, op_code="R" + str(index + 1), batch_id=batch, seq=index, machine_id="M", operator_id=None, op_type_id=kind,
                              start_time=START_DT + timedelta(hours=index), end_time=START_DT + timedelta(hours=index + 1))
               for index, (batch, kind) in enumerate((("BA", "A"), ("blank", ""), ("BB", "B"), ("BC", "C")))]
    batch_map = {batch_id: make_batch(batch_id=batch_id, due_date=due)
                 for batch_id, due in (("BA", "2025-12-31"), ("BB", "2026-01-01"), ("BC", None))}
    counts = {"sort_key": 0, "tardy": 0}
    for name, key in (("result_time_key", "sort_key"), ("_most_tardy_batch", "tardy")):
        helper = getattr(neighborhood_move_support, name)

        def counted(*args, _key=key, _helper=helper, **kwargs):
            counts[_key] += 1
            return _helper(*args, **kwargs)

        monkeypatch.setattr(neighborhood_move_support, name, counted)
    # Due facts and batch finish times come prepared from evaluation; moves never rescan or parse due dates.
    evaluation_context = prepare_evaluation_context(batches=batch_map, expected_operations=[], seed_results=[])
    due_batches = evaluation_context.due_batches
    assert [(item.batch_id, item.due_date, item.due_exclusive) for item in due_batches] == [
        ("BA", date(2025, 12, 31), datetime(2026, 1, 1)), ("BB", date(2026, 1, 1), datetime(2026, 1, 2)),
        ("BC", None, None)]
    eval_metrics = compute_metrics(
        results, failure_details=(),
        seed_occupancies_by_op_id={}, historical_occupancies=(), prepared=evaluation_context,
    )
    result_facts = neighborhood_move_support.LocalSearchResultFacts(
        results, due_batches=due_batches, finish_by_batch=eval_metrics._finish_by_batch,
        seed_occupancies_by_op_id={}, historical_occupancies=(),
    )
    assert result_facts.finish_by_batch is eval_metrics._finish_by_batch
    changed = neighborhood_moves.changeover_block_move(["BA", "BB", "BC"], result_facts)
    assert changed.batch_order == ("BA", "BC", "BB")
    assert counts["sort_key"] == len(results)
    window = neighborhood_moves.time_window_move(["BC", "BB", "BA"], result_facts)
    assert window.batch_order == ("BA", "BC", "BB")
    tardy = neighborhood_moves.tardy_window_move(["BC", "BB", "BA"], result_facts)
    assert tardy.batch_order == window.batch_order
    assert counts["tardy"] == 1
    assert neighborhood_moves.tardy_window_move(["BC", "BB", "BA"], result_facts) == tardy
    assert counts["tardy"] == 1
    assert neighborhood_moves.changeover_block_move(["BA", "BB", "BC"], result_facts) == changed
    assert counts["sort_key"] == len(results)

    # LocalSearchState shares facts on identical results and switches whenever the results change.
    best_candidate = {
        "results": results, "metrics": eval_metrics, "order": ["BC", "BB", "BA"], "resource_pair_rank": {},
    }
    state = LocalSearchState.from_best(best_candidate, due_batches=due_batches, seed_occupancies_by_op_id={},
                                       historical_occupancies=())
    assert state.current_facts is state.best_facts
    assert state.current_facts.results is results
    assert state.current_facts.finish_by_batch is eval_metrics._finish_by_batch

    alt_results = results[:3]
    alt_metrics = compute_metrics(
        alt_results, failure_details=(),
        seed_occupancies_by_op_id={}, historical_occupancies=(), prepared=evaluation_context,
    )
    alt_candidate = dict(best_candidate, results=alt_results, metrics=alt_metrics, order=["BA", "BC", "BB"])
    state.accept_current(alt_candidate)
    assert state.current_facts is not state.best_facts
    assert state.current_facts.results is alt_results
    assert state.current_facts.finish_by_batch is alt_metrics._finish_by_batch
    assert state.best_facts.results is results
    assert state.best_facts.finish_by_batch is eval_metrics._finish_by_batch

    kept_current_facts = state.current_facts
    state.accept_current(dict(alt_candidate))
    assert state.current_facts is kept_current_facts
    # A restart reuses archived results with freshly computed metrics; their facts are kept.
    recomputed_metrics = compute_metrics(
        alt_results, failure_details=(),
        seed_occupancies_by_op_id={}, historical_occupancies=(), prepared=evaluation_context,
    )
    state.accept_current(dict(alt_candidate, metrics=recomputed_metrics))
    assert state.current_facts is kept_current_facts

    state.set_best(alt_candidate)
    assert state.best_facts is state.current_facts
    state.accept_current(alt_candidate)
    assert state.current_facts is state.best_facts

    # Graph repair timelines hold no point event, so a point never separates or switches its timed neighbours;
    # changeover signals do not bridge across unknown types and critical-block pairs need the same nonblank machine.
    from core.services.scheduler.run.optimizer.graph.repair_decisions import (
        _batch_changeovers,
        resource_timeline_groups,
    )

    t0, t1, t2, t3 = START_DT, START_DT + timedelta(hours=1), START_DT + timedelta(hours=2), START_DT + timedelta(hours=3)
    row_a = ScheduleResult(op_id=1, op_code="R1", batch_id="BA", seq=1, machine_id="M1", operator_id="O1",
                           op_type_id="TA", start_time=t0, end_time=t1)
    row_point = ScheduleResult(op_id=2, op_code="R2", batch_id="BP", seq=1, machine_id="M1", operator_id="O1",
                               op_type_id=None, start_time=t1, end_time=t1)
    row_unknown = ScheduleResult(op_id=3, op_code="R3", batch_id="BU", seq=1, machine_id="M1", operator_id="O1",
                                 op_type_id=None, start_time=t1, end_time=t2)
    row_b = ScheduleResult(op_id=4, op_code="R4", batch_id="BB", seq=1, machine_id="M1", operator_id="O1",
                           op_type_id="TB", start_time=t2, end_time=t3)
    row_b_touch = replace(row_b, start_time=t1, end_time=t2)
    row_other_machine = replace(row_b_touch, machine_id="M2")

    def timelines(*rows):
        return resource_timeline_groups(list(rows), seed_occupancies_by_op_id={}, historical_occupancies=())

    assert _batch_changeovers(timelines(row_a, row_unknown, row_b), frozenset({"BA", "BU", "BB"})) == {}
    around_point = timelines(row_point, row_b_touch, row_a)
    assert around_point == {("machine_id", "M1"): [row_a, row_b_touch], ("operator_id", "O1"): [row_a, row_b_touch]}
    assert _batch_changeovers(around_point, frozenset({"BA", "BP", "BB"})) == {"BA": 1.0, "BB": 1.0}
    plain_metrics = {op_id: {"is_on_critical_path": False} for op_id in (1, 4)}
    # An unknown-type point between the touching A and B neither separates them nor hides their critical block.
    machine_left, machine_right = around_point[("machine_id", "M1")]
    assert operation_neighbors._is_critical_block_pair(
        machine_left, machine_right, (1, 4), plain_metrics, t3, "min_changeover",
    )
    assert not operation_neighbors._is_critical_block_pair(
        row_a, row_other_machine, (1, 4), plain_metrics, t3, "min_changeover",
    )


def test_optimizer_changeover_signals_follow_type_identity_and_skip_point_events():
    from core.services.scheduler.run.optimizer import neighborhood_moves
    from core.services.scheduler.run.optimizer.graph.iterated_greedy_joint import _related, _WindowIndex
    from core.services.scheduler.run.optimizer.graph.iterated_greedy_screen import InsertionScreen
    from core.services.scheduler.run.optimizer.neighborhood_move_support import LocalSearchResultFacts

    hour = timedelta(hours=1)

    def row(op_id, type_id, name, start, hours=1, machine="M1", batch=None):
        begin = START_DT + start * hour
        return ScheduleResult(op_id=op_id, op_code="R" + str(op_id), batch_id=batch or "B" + str(op_id), seq=op_id,
                              machine_id=machine, operator_id="O1", op_type_id=type_id, op_type_name=name,
                              start_time=begin, end_time=begin + hours * hour)

    def changeover_pair(rows):
        metrics = prepared_metrics(
            rows, {}, expected_operations=[], failure_details=(), seed_occupancies_by_op_id={},
        )
        return LocalSearchResultFacts(
            rows, due_batches=(), finish_by_batch=metrics._finish_by_batch, seed_occupancies_by_op_id={},
            historical_occupancies=(),
        ).changeover_pair()

    # A point event of another type neither switches nor separates two timed rows of the same type.
    same_around_point = [row(1, "TA", "A", 0), row(2, "TB", "B", 1, hours=0), row(3, "TA", "A", 1)]
    assert changeover_pair(same_around_point) is None
    switched = same_around_point + [row(4, "TB", "B", 2)]
    assert changeover_pair(switched) == (switched[2], switched[3])
    # Identity, not the display label, decides a switch; an unknown identity blocks the bridge.
    assert changeover_pair([row(1, "T1", "SAME", 0), row(2, "T2", "SAME", 1)]) is not None
    assert changeover_pair([row(1, "T1", "N1", 0), row(2, "T1", "N2", 1)]) is None
    assert changeover_pair([row(1, "TA", "A", 0), row(2, None, "A", 1), row(3, "TB", "A", 2)]) is None

    # An empty-batch seed on the bottleneck machine is a safe no-op.
    unbatched = [row(1, "TA", "A", 0, batch=" "), row(2, "TA", "A", 1, batch=" ")]
    unbatched_metrics = prepared_metrics(
        unbatched, {}, expected_operations=[], failure_details=(), seed_occupancies_by_op_id={},
    )
    move = neighborhood_moves.bottleneck_machine_move(
        ["BA", "BB"],
        LocalSearchResultFacts(
            unbatched, due_batches=(), finish_by_batch=unbatched_metrics._finish_by_batch,
            seed_occupancies_by_op_id={}, historical_occupancies=(),
        ),
    )
    assert move.noop and move.batch_order == ("BA", "BB")

    # A point event holds no machine time: it neither pads its machine's row count nor ends the bottleneck's work.
    def bottleneck_row(rows):
        metrics = prepared_metrics(
            rows, {}, expected_operations=[], failure_details=(), seed_occupancies_by_op_id={},
        )
        return LocalSearchResultFacts(
            rows, due_batches=(), finish_by_batch=metrics._finish_by_batch, seed_occupancies_by_op_id={},
            historical_occupancies=(),
        ).bottleneck_latest_row()

    padded = [row(1, "TA", "A", 0, machine="MA"), row(2, "TA", "A", 1, hours=0, machine="MA"),
              row(3, "TA", "A", 1, hours=0, machine="MA"), row(4, "TA", "A", 0, machine="MB")]
    assert bottleneck_row(padded) is padded[3]
    trailing_point = [row(1, "TA", "A", 0, hours=2), row(2, "TA", "A", 3, hours=0)]
    assert bottleneck_row(trailing_point) is trailing_point[0]

    # Joint-window switch pressure: a point row keeps its row and DAG edges but holds no resource, so it neither
    # links nor separates its timed neighbours and never switches.
    rows = [row(1, "TA", "N1", 0), row(2, "TB", "N1", 1, hours=0), row(3, "TA", "N2", 1), row(4, "TB", "N2", 2),
            row(5, None, "N2", 3), row(6, "TA", "N2", 4)]
    reference = SimpleNamespace(order=(1, 2, 3, 4, 5, 6), candidate={"results": rows}, features={})
    window_search = SimpleNamespace(
        _require_budget=lambda: None,
        pool=SimpleNamespace(prepared_parent_or_none=lambda _candidate: None),
        decode_session=SimpleNamespace(native_preparation=SimpleNamespace(seed_occupancies_by_op_id={},
                                                                          historical_occupancies=())),
        parent=SimpleNamespace(predecessors={op_id: {1} if op_id == 2 else set() for op_id in reference.order},
                               successors={op_id: {3} if op_id == 2 else set() for op_id in reference.order}),
    )
    index = _WindowIndex(window_search, reference)
    assert {op_id: index.switches[op_id] for op_id in reference.order} == {1: 0, 2: 0, 3: 1, 4: 1, 5: 0, 6: 0}
    assert index.resources[2] == set() and not index.adjacent[2] and _related(window_search, index, 2) == {1, 3}
    assert index.adjacent[1] == {3} and index.adjacent[3] == {1, 4}

    # The insertion screen keeps point rows for successor readiness without occupying or switching.
    screen_metric = {
        "priority_weight": 1.0,
        "due_deadline_hours": 8.0,
        "due_pressure": 0.5,
        "weighted_due_pressure": 0.5,
        "weighted_processing_hours": 1.0,
    }
    search = SimpleNamespace(
        parent=SimpleNamespace(predecessors={1: set(), 2: {1}, 3: {2}, 4: set(), 5: set(), 6: set()}),
        metrics={op_id: dict(screen_metric) for op_id in reference.order},
        report={"objective_name": "min_changeover"},
    )
    screen = InsertionScreen(search, reference, features=reference.features)
    assert 2 in screen.rows and reference.features["insertion_screen"] == (screen.rows, screen.due, screen.weights)
    other_search = SimpleNamespace(parent=search.parent, metrics=search.metrics, report={"objective_name": "min_overdue"})
    reused_screen = InsertionScreen(other_search, reference, features=reference.features)
    assert reused_screen.search is other_search
    assert reused_screen.rows is screen.rows and reused_screen.due is screen.due and reused_screen.weights is screen.weights
    ends, machines, families = {}, {}, {}
    switches = screen._advance_state(reference.order, ends, machines, {}, {}, families, 0)
    assert ends[2] == 1.0 and ends[3] == 2.0
    assert switches == 1 and families == {"M1": "TA"}


def test_graph_ready_type_group_rank_follows_type_identity_not_label():
    operations, batches = graph_ready_benchmark_operations(), graph_ready_benchmark_batches()
    assert len(operations) >= 3
    operations[0].op_type_id, operations[0].op_type_name = "OT-A", "SAME"
    operations[1].op_type_id, operations[1].op_type_name = "OT-B", "SAME"
    operations[2].op_type_name = "RELABELLED"
    context = graph_ready_benchmark_context()
    preparation = prepare_native_schedule_inputs(
        {}, scheduler=_scheduler(), operations=operations, batches=batches,
        required_hours_by_op_id=required_hours_by_op_id(operations, batches), seed_results=[], resource_pool=DISABLED_RESOURCE_POOL,
        historical_occupancies=(),
        graph_ready_context=context)
    metrics = enrich_graph_ready_v2_metrics(
        context["node_metrics_by_op_id"], operations_by_id={op.id: op for op in operations}, batches=batches,
        start_dt=START_DT, graph_ready_context=context, calendar_service=ContinuousCalendar(),
        downtime_map={}, seed_results=[], readiness_gate_enabled=False, budget=unbounded_search_budget(),
        native_preparation=preparation,
    )
    assert metrics is not None
    rank = {op.id: metrics.successor[op.id]["changeover_family_rank"] for op in operations if op.id in metrics.successor}
    assert rank[operations[0].id] != rank[operations[1].id]
    assert {rank[op.id] for op in operations[2:] if op.id in rank} == {2}


def _same_content_decodes():
    """Separate resources make every priority order decode one schedule, enumerated in its own pick order."""
    from core.services.scheduler.run.optimizer.multi_start import _evaluate_multi_start_candidate

    operations, batches = graph_ready_benchmark_operations(), graph_ready_benchmark_batches()
    context = graph_ready_benchmark_context()
    for op in operations:
        op.machine_id, op.operator_id = f"M-{op.id}", f"O-{op.id}"
    session = open_shared_search(
        objective_name="min_overdue", scheduler=_scheduler(), operations=operations, batches=batches,
        required_hours_by_op_id=required_hours_by_op_id(operations, batches), seed_results=[], downtime_map={},
        historical_occupancies=(),
        resource_pool=DISABLED_RESOURCE_POOL, graph_ready_context=context, start_dt=START_DT, end_date=NO_END_DATE,
        readiness_gate_enabled=False,
        ledger=shared_process_ledger("min_overdue", deadline=10.0)).decode_session
    archive = session.archive
    metrics = enrich_graph_ready_v2_metrics(
        context["node_metrics_by_op_id"], operations_by_id=session.operations_by_id, batches=batches,
        start_dt=START_DT, seed_results=[], downtime_map={}, graph_ready_context=context,
        calendar_service=ContinuousCalendar(), readiness_gate_enabled=False, budget=unbounded_search_budget(),
        native_preparation=session.native_preparation,
    )
    assert metrics is not None
    features = PreparedDecisionFeatures(metrics)
    plain = _evaluate_multi_start_candidate(
        strategy=SortStrategy.PRIORITY_FIRST, params=None, order=list(batches),
        dispatch_mode="batch_order", dispatch_rule="slack", objective_name="min_overdue",
        graph_enabled=False, decode_session=session,
    )
    report = detached_report("min_overdue")
    pool = EliteRepairPool(
        limits=EliteRepairLimits(), objective_name="min_overdue", seed=0, best=plain,
        report_state=report, decode_session=session, decision_features=features,
    )
    profile = next(item for item in resolve_v2_profiles(seed=0, objective_name="min_overdue")
                   if item.slug == "v2_successor_edd")
    evaluate = partial(
        evaluate_graph_ready_candidate, strategy=SortStrategy.PRIORITY_FIRST, params=None, dispatch_rule="slack",
        objective_name="min_overdue", version=0, prepared_decision_features=features, decode_session=session,
    )
    return SimpleNamespace(archive=archive, session=session, batches=batches, context=context, metrics=metrics.successor,
                           plain=plain, report=report, pool=pool, profile=profile, evaluate=evaluate)


def test_same_content_parents_share_one_preparation_whatever_their_enumeration_order():
    case = _same_content_decodes()
    plain, pool = case.plain, case.pool
    graph = case.evaluate(profile=case.profile, order=list(case.batches))
    # One content identity reached by an ordinary and a graph decode, each in its own native enumeration.
    assert schedule_content_key(plain["results"]) == schedule_content_key(graph["results"])
    assert plain["archive_ref"].entry_id is not None
    assert plain["archive_ref"].entry_id == graph["archive_ref"].entry_id
    assert [row.op_id for row in plain["results"]] != [row.op_id for row in graph["results"]]
    assert plain["results"] is not graph["results"]

    pool.observe(graph, case.profile, fingerprint=pool.fingerprint(graph))
    elite = pool.elites[0]
    assert elite["candidate"] is graph
    assert pool.prepare_parent(plain) is elite["prepared_parent"]
    assert len(pool._prepared_parents) == 1


def test_full_validation_keeps_its_own_enumeration_when_its_content_is_archived(monkeypatch):
    """A resumed trial reaching archived content in another enumeration still validates bit for bit."""
    case = _same_content_decodes()
    plain, archive = case.plain, case.archive
    entry_id = plain["archive_ref"].entry_id
    parent = parent_from_candidate(plain, prepared=case.pool.prepare_parent(plain))
    assert parent is not None
    search = IteratedGreedySearch(
        limits=IteratedGreedyLimits(due_date_seed=False, checkpoint_count=3, max_decodes=20), parent=parent,
        profile=ig_decode_profile(case.profile), pool=case.pool, evaluate=case.evaluate,
        metrics_by_op_id=case.metrics, seed=0, report_state=case.report, report=new_iterated_greedy_report(objective_name="min_overdue"),
        decode_session=case.session,
    )
    search.best = plain
    reference = search._decode_entry((1, 2, 3, 4))
    assert reference is not None
    trial_order = (1, 3, 2, 4)
    resume = search.checkpoints.best_for(reference.checkpoints, base_order=reference.order, trial_order=trial_order)
    assert resume is not None and resume.prefix_length == 1
    observed, observe = [], search.incumbent.observe_trial

    def observe_trial(candidate):
        observed.append(candidate)
        return observe(candidate)

    monkeypatch.setattr(search.incumbent, "observe_trial", observe_trial)
    search._score_trial(trial_order, reference)
    (trial,) = observed
    assert not trial["decode_receipt"]["verified"]
    # The resumed trial reaches the archived content, but enumerates it differently from the archived decode.
    archived = archive.results(entry_id)
    assert trial["archive_ref"].entry_id == entry_id
    assert schedule_content_key(trial["results"]) == schedule_content_key(archived)
    assert [row.op_id for row in trial["results"]] != [row.op_id for row in archived]

    verified = search._decode_entry(trial_order)
    assert verified is not None
    assert verified.candidate["decode_receipt"]["execution_kind"] == "validation_decode"
    assert verified.candidate["archive_ref"].entry_id == entry_id
    assert verified.candidate["results"] is not archived
    assert [row.op_id for row in verified.candidate["results"]] == [row.op_id for row in trial["results"]]
    assert search.pending_output is None


def test_zero_duration_features_and_effective_efficiency_preserve_ig_priority_weights(caplog):
    import logging
    import math
    import sys

    from core.algorithms.greedy.scheduler import GreedyScheduler
    from core.services.scheduler.run.optimizer.graph.iterated_greedy_joint import _index_for, _pressure
    from core.services.scheduler.run.optimizer.graph.iterated_greedy_screen import InsertionScreen
    from tests._support.algo_operations import make_algo_op
    from tests._support.optimizer_graph_ready_benchmark import _default_config
    from tests._support.schedule_decode import production_decode

    class HalfEfficiencyCalendar(ContinuousCalendar):
        def add_effective_hours(self, start: datetime, hours: float, priority: Any = None, operator_id: Any = None) -> datetime:
            return start + timedelta(hours=float(hours) * 2.0)

        def get_efficiency(self, dt: datetime, *, operator_id: Any = None) -> float:
            return 0.5

        def capacity_fraction_between(
            self, start: datetime, end: datetime, *, priority: Any = None, operator_id: Any = None,
        ) -> Fraction:
            return super().capacity_fraction_between(
                start, end, priority=priority, operator_id=operator_id,
            ) * Fraction(1, 2)

    start = datetime(2026, 1, 2, 0, 0, 0)
    batches = {
        "B_OVERDUE": make_batch(batch_id="B_OVERDUE", part_no="P1", due_date="2025-12-31", priority="critical"),
        "B_EXACT": make_batch(batch_id="B_EXACT", part_no="P2", due_date="2026-01-01", priority="urgent"),
        "B_ZERO_FUTURE": make_batch(batch_id="B_ZERO_FUTURE", part_no="P3", due_date="2026-01-03", priority="critical"),
        "B_CHAIN": make_batch(batch_id="B_CHAIN", part_no="P4", due_date="2026-01-02", priority="urgent"),
        "B_NODUE": make_batch(batch_id="B_NODUE", part_no="P5", due_date=None, priority="normal"),
    }
    operations = [
        make_algo_op(id=1, op_code="OP-1", batch_id="B_OVERDUE", seq=10, machine_id="M-1", operator_id="O-1",
                     setup_hours=0.0, unit_hours=0.0, op_type_id="OT-1", op_type_name="T1"),
        make_algo_op(id=2, op_code="OP-2", batch_id="B_EXACT", seq=10, machine_id="M-2", operator_id="O-2",
                     setup_hours=0.0, unit_hours=0.0, op_type_id="OT-1", op_type_name="T1"),
        make_algo_op(id=3, op_code="OP-3", batch_id="B_ZERO_FUTURE", seq=10, machine_id="M-3", operator_id="O-3",
                     setup_hours=0.0, unit_hours=0.0, op_type_id="OT-1", op_type_name="T1"),
        make_algo_op(id=4, op_code="OP-4", batch_id="B_CHAIN", seq=10, machine_id="M-4", operator_id="O-4",
                     setup_hours=2.0, unit_hours=0.0, op_type_id="OT-1", op_type_name="T1"),
        make_algo_op(id=5, op_code="OP-5", batch_id="B_CHAIN", seq=20, machine_id="M-4", operator_id="O-4",
                     setup_hours=0.0, unit_hours=0.0, op_type_id="OT-1", op_type_name="T1"),
        make_algo_op(id=6, op_code="OP-6", batch_id="B_NODUE", seq=10, machine_id="M-6", operator_id="O-6",
                     setup_hours=1.0, unit_hours=0.0, op_type_id="OT-1", op_type_name="T1"),
    ]
    op_ids = {op.id for op in operations}
    node_metrics = {
        op_id: {
            "is_on_critical_path": False,
            "critical_path_rank": None,
            "impact_count": 1 if op_id == 4 else 0,
            "generation_index": 1 if op_id == 5 else 0,
            "downstream_critical_minutes": 0,
            "bottleneck_machine_score": 1.0,
        }
        for op_id in op_ids
    }
    predecessors = {op_id: ({4} if op_id == 5 else set()) for op_id in op_ids}
    successors = {op_id: ({5} if op_id == 4 else set()) for op_id in op_ids}
    context = {
        "schedulable_op_ids": op_ids,
        "fixed_op_ids": set(),
        "predecessor_op_ids_by_op_id": predecessors,
        "successor_op_ids_by_op_id": successors,
        "sort_key_by_op_id": {op_id: (0, op_id, op_id) for op_id in op_ids},
        "graph_priority_key_by_op_id": {op_id: (float(op_id),) for op_id in op_ids},
        "node_metrics_by_op_id": node_metrics,
    }
    pool = ResourcePool(
        enabled=True,
        machines_by_op_type={"OT-1": tuple(f"M-{idx}" for idx in (1, 2, 3, 4, 6))},
        machines_by_operator={},
        operators_by_machine={f"M-{idx}": (f"O-{idx}",) for idx in (1, 2, 3, 4, 6)},
        pair_rank={}, operator_skills=None,
    )
    calendar = HalfEfficiencyCalendar()
    scheduler = GreedyScheduler(calendar_service=calendar, config_service=_default_config())
    preparation = prepare_native_schedule_inputs(
        {}, scheduler=scheduler, operations=operations, batches=batches,
        required_hours_by_op_id=required_hours_by_op_id(operations, batches), seed_results=[], resource_pool=pool,
        historical_occupancies=(),
        graph_ready_context=context)
    with caplog.at_level(logging.WARNING):
        metrics = enrich_graph_ready_v2_metrics(
            node_metrics, operations_by_id={op.id: op for op in operations}, batches=batches, start_dt=start,
            calendar_service=calendar, downtime_map={}, seed_results=[],
            graph_ready_context=context, readiness_gate_enabled=False, budget=unbounded_search_budget(),
            native_preparation=preparation,
        )
    assert metrics is not None
    assert caplog.records == []

    # True zero-duration fidelity across overdue / exact-due / positive-due / no-due regimes.
    assert metrics.successor[1]["remaining_due_burden_hours"] == 0.0
    assert metrics.successor[1]["weighted_processing_hours"] == 0.0
    assert metrics.successor[1]["saveability"] == 0.0
    assert metrics.successor[1]["critical_ratio"] == -math.inf
    assert metrics.successor[2]["remaining_due_burden_hours"] == 0.0
    assert metrics.successor[2]["saveability"] == 0.0
    assert metrics.successor[2]["critical_ratio"] == 0.0
    assert metrics.successor[3]["remaining_due_burden_hours"] == 0.0
    assert metrics.successor[3]["due_pressure"] == 0.0 and metrics.successor[3]["weighted_due_pressure"] == 0.0
    assert metrics.successor[3]["saveability"] == 1.0 and metrics.successor[3]["sacrifice_penalty"] == 0.0
    assert metrics.successor[3]["critical_ratio"] == sys.float_info.max
    assert metrics.successor[6]["critical_ratio"] == math.inf

    # Workload release advances via add_effective_hours (2h work / 0.5 eff = 4h wall clock -> 20h * 0.5 = 10h left,
    # whereas batch-workload baseline offsets raw work hours 2h -> 22h * 0.5 = 11h left).
    assert metrics.successor[5]["due_budget_hours"] == 10.0
    assert metrics.baseline[5]["due_budget_hours"] == 11.0

    ranks = build_v2_common_rank_cache(metrics)[SUCCESSOR_WORKLOAD_BASIS]["critical_ratio_rank01"]
    assert ranks[1] < ranks[2] < ranks[4] < ranks[3] == ranks[5] < ranks[6] == 1.0

    # Decoded wall-clock span under 0.5 efficiency is 4h on op 4, while op 3 has zero duration and zero pressure.
    decoded = production_decode(
        scheduler, operations=operations, batches=batches, start_dt=start,
        strategy=SortStrategy.PRIORITY_FIRST, strategy_params=None, dispatch_mode="sgs", dispatch_rule="slack",
        resource_pool=pool, graph_ready_context=dict(context, score_enabled=True),
    )
    order = (1, 2, 3, 4, 5, 6)
    features = {"signals": {op_id: (2.5 if op_id == 3 else 0.0) for op_id in order}}
    reference = SimpleNamespace(order=order, candidate={"results": decoded.results}, features=features)
    ig_search = SimpleNamespace(
        parent=SimpleNamespace(order=order, predecessors=predecessors, successors=successors),
        pool=SimpleNamespace(prepared_parent_or_none=lambda _candidate: None),
        metrics=metrics.successor,
        start_dt=start,
        report={"objective_name": "min_weighted_tardiness"},
        decode_session=SimpleNamespace(native_preparation=preparation),
        _require_budget=lambda: None,
    )
    screen = InsertionScreen(ig_search, reference, features=features)
    assert screen.weights == {
        "B_OVERDUE": 3.0,
        "B_EXACT": 2.0,
        "B_ZERO_FUTURE": 3.0,
        "B_CHAIN": 2.0,
        "B_NODUE": 1.0,
    }
    index = _index_for(ig_search, reference, features)
    assert _pressure(ig_search, index, features, 3) == (-7.5, -0.0, -2.5, -index.positions[3])


def _occupancy_decode(operations, batches, *, seed_results, historical_occupancies):
    """A plain batch-order decode in a graph run holding ``seed_results`` and ``outside_occupancies``."""
    from core.services.scheduler.run.optimizer.multi_start import _evaluate_multi_start_candidate

    op_ids = {op.id for op in operations}
    seed_ids = {seed.op_id for seed in seed_results}
    context = {
        "schedulable_op_ids": op_ids, "fixed_op_ids": seed_ids,
        "predecessor_op_ids_by_op_id": {op_id: set() for op_id in op_ids | seed_ids},
        "successor_op_ids_by_op_id": {op_id: set() for op_id in op_ids | seed_ids},
        "sort_key_by_op_id": {op.id: (0, op.seq, op.id) for op in operations},
    }
    session = open_shared_search(
        objective_name="min_overdue", scheduler=_scheduler(), operations=operations, batches=batches,
        required_hours_by_op_id=required_hours_by_op_id(operations, batches), seed_results=seed_results,
        historical_occupancies=historical_occupancies, downtime_map={}, resource_pool=DISABLED_RESOURCE_POOL,
        graph_ready_context=context, start_dt=START_DT, end_date=NO_END_DATE, readiness_gate_enabled=False,
        ledger=shared_process_ledger("min_overdue", deadline=10.0)).decode_session
    candidate = _evaluate_multi_start_candidate(
        strategy=SortStrategy.PRIORITY_FIRST, params=None, order=list(batches), dispatch_mode="batch_order",
        dispatch_rule="slack", objective_name="min_overdue", graph_enabled=False, decode_session=session)
    preparation = session.native_preparation
    repair_parent = prepare_repair_parent(
        candidate, scope=prepare_repair_scope(session.operations_by_id, preparation))
    local_facts = LocalSearchState.from_best(
        candidate, due_batches=session.evaluation_context.due_batches,
        seed_occupancies_by_op_id=preparation.seed_occupancies_by_op_id,
        historical_occupancies=preparation.historical_occupancies).current_facts
    return {row.op_id: row for row in candidate["results"]}, repair_parent, local_facts, session, candidate


def test_repair_and_local_search_see_a_seed_actual_segments_on_each_machine():
    """A seed done first on M1, then on M2, and an operation of another type right after it on M2: both repair
    and local search see that M2 switch, which the seed's single arranged row on M1 hides."""
    from core.algorithm_runtime.seed_results import with_seed_resource_segments
    from core.services.scheduler.run.optimizer.neighborhood_moves import changeover_block_move
    from tests._support.algo_operations import make_algo_op

    hour = timedelta(hours=1)
    batches = {batch_id: make_batch(batch_id=batch_id) for batch_id in ("BA", "BB")}
    operations = [
        make_algo_op(id=1, batch_id="BA", seq=2, op_type_id="TA", op_type_name="A", machine_id="M1",
                     operator_id="O1", setup_hours=1.0, unit_hours=0.0),
        make_algo_op(id=2, batch_id="BB", seq=1, op_type_id="TB", op_type_name="B", machine_id="M2",
                     operator_id="O2", setup_hours=3.0, unit_hours=0.0),
    ]
    arranged = make_schedule_result(op_id=99, batch_id="BA", seq=1, machine_id="M1", operator_id="O1",
                                    op_type_id="TA", op_type_name="A", start_time=START_DT,
                                    end_time=START_DT + 4 * hour)
    seed = with_seed_resource_segments(arranged, (
        (START_DT, START_DT + 2 * hour, "M1", "O1"), (START_DT + 2 * hour, START_DT + 4 * hour, "M2", "O1")))
    rows, repair_parent, local_facts, _session, _candidate = _occupancy_decode(operations, batches, seed_results=[seed],
                                                                               historical_occupancies=())
    assert rows[99] == arranged
    assert rows[2].start_time == START_DT + 4 * hour and rows[2].machine_id == "M2"
    m2_segment = replace(arranged, start_time=START_DT + 2 * hour, machine_id="M2")

    # Repair: the seed's M1 and M2 segments sit on their own timelines, and the M2 switch counts for both batches.
    seed_rows = {(row.machine_id, row.start_time, row.end_time)
                 for timeline in repair_parent.resource_timeline_groups.values()
                 for row in timeline if row.op_id == 99}
    assert seed_rows == {("M1", START_DT, START_DT + 2 * hour), ("M2", START_DT + 2 * hour, START_DT + 4 * hour)}
    assert repair_parent.changeovers_by_batch == {"BA": 1.0, "BB": 1.0}

    # Local search: the same M2 pair, and the changeover move puts BB before BA.
    assert local_facts.changeover_pair() == (m2_segment, rows[2])
    assert changeover_block_move(["BA", "BB"], local_facts).batch_order == ("BB", "BA")


def test_outside_occupancies_load_machines_and_set_types_without_naming_a_batch_to_move():
    from core.algorithm_contracts.resource_occupancy import ResourceOccupancy
    from core.services.scheduler.run.optimizer.neighborhood_moves import (
        bottleneck_machine_move,
        changeover_block_move,
    )
    from tests._support.algo_operations import make_algo_op

    hour = timedelta(hours=1)
    batches = {batch_id: make_batch(batch_id=batch_id) for batch_id in ("BD", "BC")}
    operations = [
        make_algo_op(id=3, batch_id="BC", seq=1, op_type_id="TY", op_type_name="Y", machine_id="M3",
                     operator_id="O3", setup_hours=1.0, unit_hours=0.0),
        make_algo_op(id=4, batch_id="BD", seq=1, op_type_id="TY", op_type_name="Y", machine_id="M5",
                     operator_id="O4", setup_hours=1.0, unit_hours=0.0),
    ]
    # Outside work of another type holds M3 before operation 3; heavier outside work holds M9 alone.
    outside = (
        ResourceOccupancy(500, "TX", "X", START_DT, START_DT + 5 * hour, "M3", "O9"),
        ResourceOccupancy(501, "TX", "X", START_DT, START_DT + 10 * hour, "M9", "O8"),
    )
    rows, repair_parent, local_facts, _session, _candidate = _occupancy_decode(operations, batches, seed_results=[],
                                                                               historical_occupancies=outside)
    assert rows[3].start_time == START_DT + 5 * hour and set(rows) == {3, 4}

    # Repair: the outside type switch on M3 counts for operation 3's batch only.
    assert repair_parent.changeovers_by_batch == {"BC": 1.0}
    assert any(row.op_id == 500 and row.batch_id == ""
               for timeline in repair_parent.resource_timeline_groups.values()
               for row in timeline)

    # Local search: no batch pair to reorder; the bottleneck is the busiest machine with a batch (M3, not M9).
    assert local_facts.changeover_pair() is None
    assert changeover_block_move(["BD", "BC"], local_facts).batch_order == ("BC", "BD")
    assert local_facts.bottleneck_latest_row() is rows[3]
    assert bottleneck_machine_move(["BD", "BC"], local_facts).batch_order == ("BC", "BD")


def test_large_ig_window_queues_hold_outside_work_between_mutable_operations():
    """Outside MILL work holds M1/O1 between two CUT operations: the joint window reads the real queues, so each CUT
    switches once against the MILL and neither becomes the other's resource neighbour across it, as repair counts."""
    from core.algorithm_contracts.resource_occupancy import ResourceOccupancy
    from core.services.scheduler.run.optimizer.graph.iterated_greedy_joint import _WindowIndex
    from tests._support.algo_operations import make_algo_op

    hour = timedelta(hours=1)
    batches = {batch_id: make_batch(batch_id=batch_id) for batch_id in ("BA", "BB")}
    operations = [
        make_algo_op(id=op_id, batch_id=batch_id, seq=1, op_type_id="TC", op_type_name="CUT", machine_id="M1",
                     operator_id="O1", setup_hours=1.0, unit_hours=0.0)
        for op_id, batch_id in ((1, "BA"), (2, "BB"))
    ]
    outside = (ResourceOccupancy(500, "TM", "MILL", START_DT + hour, START_DT + 2 * hour, "M1", "O1"),)
    rows, repair_parent, _local_facts, session, candidate = _occupancy_decode(operations, batches, seed_results=[],
                                                                              historical_occupancies=outside)
    assert [(rows[op_id].start_time, rows[op_id].end_time) for op_id in (1, 2)] == [
        (START_DT, START_DT + hour), (START_DT + 2 * hour, START_DT + 3 * hour)]

    pool = EliteRepairPool(
        limits=EliteRepairLimits(), objective_name="min_overdue", seed=0, best=candidate,
        report_state=detached_report("min_overdue"), decode_session=session, decision_features=None,
    )
    cached_parent = pool.prepare_parent(candidate)
    assert pool.prepared_parent_or_none(candidate) is cached_parent

    reference = SimpleNamespace(order=cached_parent.operation_order, candidate=candidate, features={})
    # Cached candidate in EliteRepairPool reuses prepared.resource_timeline_groups without touching decode_session.
    no_recompute_search = SimpleNamespace(
        decode_session=None,
        pool=pool,
        _require_budget=lambda: None,
    )
    index = _WindowIndex(no_recompute_search, reference)
    assert reference.order == (1, 2) and dict(index.switches) == {1: 1, 2: 1}
    assert not index.adjacent[1] and not index.adjacent[2]
    assert index.resources == {op_id: {("machine_id", "M1"), ("operator_id", "O1")} for op_id in (1, 2)}
    assert repair_parent.changeovers_by_batch == {"BA": 1.0, "BB": 1.0}

    # Uncached reference.candidate misses EliteRepairPool and builds fresh timelines lazily for the new candidate.
    swapped_rows = [
        replace(rows[2], start_time=START_DT, end_time=START_DT + hour, op_type_id="TM", op_type_name="MILL"),
        replace(rows[1], start_time=START_DT + 2 * hour, end_time=START_DT + 3 * hour),
    ]
    switched_candidate = {**candidate, "archive_ref": SimpleNamespace(entry_id=999999), "results": swapped_rows}
    assert pool.prepared_parent_or_none(switched_candidate) is None
    switched_reference = SimpleNamespace(order=(2, 1), candidate=switched_candidate, features={})
    search_stub = SimpleNamespace(decode_session=session, pool=pool, _require_budget=lambda: None)
    switched_index = _WindowIndex(search_stub, switched_reference)
    assert dict(switched_index.switches) == {1: 1}
    assert not switched_index.adjacent[1] and not switched_index.adjacent[2]


def test_time_insert_moves_skips_unmovable_anchors_while_advancing_previous_end():
    from core.services.scheduler.run.optimizer.graph import operation_neighbors

    fixed_anchor = SimpleNamespace(op_id=900, start_time=START_DT + timedelta(hours=1), end_time=START_DT + timedelta(hours=3))
    movable_anchor = SimpleNamespace(op_id=1, start_time=START_DT + timedelta(hours=3), end_time=START_DT + timedelta(hours=4))
    movable_after_gap = SimpleNamespace(op_id=2, start_time=START_DT + timedelta(hours=5), end_time=START_DT + timedelta(hours=6))
    target_row = SimpleNamespace(op_id=3, start_time=START_DT + timedelta(hours=6), end_time=START_DT + timedelta(hours=7))
    timeline = [fixed_anchor, movable_anchor, movable_after_gap, target_row]
    movable_rows = {1: movable_anchor, 2: movable_after_gap, 3: target_row}
    dummy_metrics = {op_id: {"due_deadline_hours": 1.0, "due_pressure": 1.0, "weighted_due_pressure": 1.0} for op_id in movable_rows}
    insert_moves = list(operation_neighbors._time_insert_moves(timeline, movable_rows, dummy_metrics, START_DT, "min_tardiness"))
    assert all(anchor_id in movable_rows for _, _, anchor_id in insert_moves)
    assert ("operation_time_insert", 3, 900) not in insert_moves
    assert ("operation_time_insert", 3, 1) not in insert_moves
    assert ("operation_time_insert", 3, 2) in insert_moves


def test_insertion_screen_ranked_positions_reuses_orders_and_preserves_seeded_tie_order():
    """OD-28：ranked_positions 直接返回已拼接候选序列与缓存命中最优序列，保持严格 < 首胜与同种子打平顺序。"""
    import random

    from core.services.scheduler.run.optimizer.graph.iterated_greedy_screen import InsertionScreen

    hour = timedelta(hours=1)
    rows = [
        ScheduleResult(
            op_id=op_id, op_code=f"R{op_id}", batch_id=f"B{op_id}", seq=1,
            machine_id="M1", operator_id="O1", op_type_id="T1", op_type_name="A",
            start_time=START_DT + (op_id - 1) * hour, end_time=START_DT + op_id * hour,
        )
        for op_id in (1, 2, 3)
    ]
    predecessors = {1: set(), 2: set(), 3: set()}
    metric = {"due_deadline_hours": 10.0, "priority_weight": 1.0}
    reused_calls = []

    def build_screen(seed, scores):
        search = SimpleNamespace(
            parent=SimpleNamespace(predecessors=predecessors),
            metrics={1: metric, 2: metric, 3: metric},
            report={"objective_name": "min_overdue"},
            scores=scores,
            rnd=random.Random(seed),
            _require_budget=lambda: None,
            _record_local_reuse=reused_calls.append,
        )
        reference = SimpleNamespace(candidate={"results": rows})
        return InsertionScreen(search, reference, features={})

    # 缓存命中遵循严格 < 首胜，非缓存位置返回完整序列元组。
    scores = {
        (3, 1, 2): ((0, 5.0), True),
        (1, 3, 2): ((0, 5.0), True),
    }
    screen = build_screen(42, scores)
    queue, best_order, best_score = screen.ranked_positions([1, 2], 3, [0, 1, 2], anchor=2, diversify=False)
    assert queue == [(1, 2, 3)]
    assert best_order == (3, 1, 2) and best_score == (0, 5.0)
    assert reused_calls == ["local_trial_reused", "local_trial_reused"]

    # diversify=True 下，同估分层按同种子 rnd.shuffle 确定性复现。
    q1, b1, s1 = build_screen(12345, {}).ranked_positions([1, 2], 3, [0, 1, 2], anchor=1, diversify=True)
    q2, b2, s2 = build_screen(12345, {}).ranked_positions([1, 2], 3, [0, 1, 2], anchor=1, diversify=True)
    assert q1 == q2 and set(q1) == {(3, 1, 2), (1, 3, 2), (1, 2, 3)}
    assert b1 is b2 is None and s1 is s2 is None
