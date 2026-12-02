"""Checkpoint content comparisons preserve resumed decoding and calendar rollback checks."""

from collections import OrderedDict
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from core.algorithm_contracts.resource_pool import DISABLED_RESOURCE_POOL, ResourcePool
from core.algorithm_contracts.types import ScheduleResult, ScheduleSummary
from core.algorithm_runtime.owned_timeline import OwnedSegments
from core.algorithms.evaluation import compute_metrics, objective_score
from core.algorithms.greedy import schedule_preparation as native_preparation
from core.algorithms.greedy.dispatch.sgs_checkpoint import DecodeCheckpointRequest, decode_output_contents
from core.algorithms.greedy.dispatch.sgs_checkpoint_tail import DecodeTailReuse
from core.algorithms.greedy.scheduler import GreedyScheduler
from core.errors import ValidationError
from core.models.enums import SortStrategy
from core.services.scheduler.calendar import checkpoint_certificate
from core.services.scheduler.calendar.engine import CalendarEngine
from core.services.scheduler.run.optimizer.graph import iterated_greedy as ig_module
from core.services.scheduler.run.optimizer.graph.iterated_greedy_checkpoints import CheckpointStore
from core.services.scheduler.run.optimizer.graph.iterated_greedy_moves import parent_from_candidate
from core.services.scheduler.run.optimizer.graph.repair_decisions import (
    iter_resource_decisions,
    prepare_repair_parent,
    prepare_repair_scope,
    repair_decision_inputs,
)
from core.services.scheduler.run.optimizer.graph_ready_profiles import resolve_v2_profiles
from core.services.scheduler.run.optimizer.shared_archive import CandidateArchiveRef
from core.services.scheduler.run.optimizer.shared_decode import decode_and_metrics
from core.services.scheduler.run.schedule_shared_search import open_shared_search
from core.services.workbench.facts.calendar_inputs import calendar_inputs_from_capture
from core.services.workbench.facts.production_capture import ProductionFactsCapture
from tests._support.algo_operations import make_algo_op, make_batch
from tests._support.busy_block_case import BASE, at, native_calendar
from tests._support.schedule_decode import (
    NO_END_DATE,
    config_snapshot,
    decode_in_session,
    production_decode,
    required_hours_by_op_id,
    unbounded_search_budget,
)
from tests._support.shared_schedule_archive import detached_report


def _saturated_case(batch_count=30, ops_per_batch=3):
    machines, operators = ["M1", "M2", "M3"], ["O1", "O2"]
    batches, operations, predecessors, successors = {}, [], {}, {}
    for b in range(batch_count):
        bid = f"B{b:03d}"
        batches[bid] = make_batch(batch_id=bid, priority="urgent" if b % 4 == 0 else "normal",
                                  due_date=(BASE + timedelta(days=2 + b % 9)).date(), quantity=1 + b % 3)
        for seq in range(ops_per_batch):
            oid = b * ops_per_batch + seq + 1
            operations.append(make_algo_op(
                id=oid, op_code=f"{bid}_{seq}", batch_id=bid, seq=seq,
                machine_id=machines[(b + seq) % 3], operator_id=operators[(b + 2 * seq) % 2],
                setup_hours=0.25 * (1 + oid % 3), unit_hours=0.2 + 0.1 * (oid % 4),
                op_type_id=f"T{oid % 2}", op_type_name=f"TYPE{oid % 2}"))
            predecessors[oid] = [oid - 1] if seq else []
            successors[oid] = [oid + 1] if seq + 1 < ops_per_batch else []
    context = {
        "schedulable_op_ids": list(predecessors), "fixed_op_ids": [], "score_enabled": True,
        "predecessor_op_ids_by_op_id": predecessors, "successor_op_ids_by_op_id": successors,
        "sort_key_by_op_id": {op.id: ((op.id - 1) // ops_per_batch, op.seq, op.id) for op in operations},
        "graph_priority_key_by_op_id": {op.id: (float((op.id * 7) % 11), float(op.id)) for op in operations},
    }
    return dict(operations=operations, batches=batches, start_dt=BASE, dispatch_mode="sgs", dispatch_rule="atc",
                graph_ready_context=context)


def _decode(scheduler, inputs, **changes):
    decoded = production_decode(scheduler, **inputs, **changes)
    return decoded.results, decoded.summary


def test_checkpoint_resumes_same_inputs_and_rejects_changed_type_or_prefix():
    case = _saturated_case(batch_count=2, ops_per_batch=2)
    seed = ScheduleResult(99, "SEED", "FROZEN", 1, "M1", "O1", at(-1), at(),
                          op_type_name="SAME LABEL", op_type_id="T0")
    case["seed_results"] = [seed]
    with native_calendar() as calendar:
        scheduler = GreedyScheduler(calendar_service=calendar, config_service=config_snapshot(auto_assign_enabled="no"))
        captured = []
        full = _decode(scheduler, case, decode_checkpoints=DecodeCheckpointRequest([1, 2, 4], captured.append))
        checkpoint = captured[0]
        assert len(captured) == 3 and isinstance(checkpoint.signature, tuple)
        resumed = _decode(scheduler, case, decode_resume=checkpoint)
        assert full[0] == resumed[0]
        contents = decode_output_contents(*full[:2])
        assert isinstance(contents, tuple) and contents == decode_output_contents(*resumed[:2])

        tail = DecodeTailReuse(captured)
        tail_result = _decode(
            scheduler, case, decode_resume=checkpoint,
            decode_checkpoints=DecodeCheckpointRequest([1, 2, 4], lambda item: None, tail_reuse=tail),
        )
        assert tail_result[0] == full[0]
        assert tail.reused_picks == 2

        changed = dict(case, seed_results=[replace(seed, op_type_id="T1")])
        with pytest.raises(ValidationError) as caught:
            _decode(scheduler, changed, decode_resume=checkpoint)
        assert caught.value.details["reason"] == "decode_checkpoint_signature_mismatch"
        changed_rows = [replace(row, op_type_id="OTHER") if row.op_id == 99 else row for row in full[0]]
        assert decode_output_contents(changed_rows, full[1]) != contents
        summary = deepcopy(full[1])
        summary.failure_details = [{"op_id": 99, "reasons": ["original"]}]
        frozen = decode_output_contents(full[0], summary)
        saved_summary = deepcopy(summary)
        summary.failure_details[0]["reasons"].append("changed")
        assert frozen == decode_output_contents(full[0], saved_summary)
        assert frozen != decode_output_contents(full[0], summary)

        changed = deepcopy(case)
        first = checkpoint.prefix_op_ids[0]
        changed["graph_ready_context"]["graph_priority_key_by_op_id"][first] = (999.0, 999.0)
        with pytest.raises(ValidationError) as caught:
            _decode(scheduler, changed, decode_resume=checkpoint)
        assert caught.value.details["reason"] == "decode_checkpoint_prefix_mismatch"

        # A completed request owns no checkpoint sink: a cached resumed result is verified,
        # while an explicit fresh capture still performs a real full decode.
        owned = dict(case, machine_downtimes={}, resource_pool=DISABLED_RESOURCE_POOL, batch_order_override=list(case["batches"]))

        def new_session(decoder):
            begin = perf_counter()
            return open_shared_search(
                objective_name="min_overdue", scheduler=decoder, operations=owned["operations"],
                batches=owned["batches"],
                required_hours_by_op_id=required_hours_by_op_id(owned["operations"], owned["batches"]),
                seed_results=owned["seed_results"], downtime_map=owned["machine_downtimes"], resource_pool=DISABLED_RESOURCE_POOL,
                outside_occupancies=(),
                graph_ready_context=owned["graph_ready_context"], start_dt=owned["start_dt"], end_date=NO_END_DATE,
                readiness_gate_enabled=False, clock=perf_counter, started_at=begin, deadline=begin + 10,
                configured_seconds=10).decode_session

        session = new_session(scheduler)
        archive = session.archive

        def decode(*, owner=session, decoder=scheduler, **extra):
            changes = dict(owned, **extra)
            context = changes.pop("graph_ready_context")
            for name in ("operations", "batches", "start_dt", "seed_results", "machine_downtimes", "resource_pool"):
                changes.pop(name, None)
            return decode_in_session(owner, graph_enabled=True, graph_score_enabled=context["score_enabled"],
                                     graph_priority_key_by_op_id=context["graph_priority_key_by_op_id"], **changes)

        def observe(decoded, elapsed):
            candidate = dict(results=decoded.results, summary=decoded.summary, metrics=decoded.metrics,
                             score=(float(decoded.summary.failed_ops),) + objective_score("min_overdue", decoded.metrics),
                             runtime_ms=7, decode_receipt=decoded.receipt)
            observation = decoded.archive_observation
            archive.finish_observation(observation, candidate, origin={"origin": "checkpoint-content"})
            assert observation.entry_id is not None
            session.bind_observation(decoded.receipt, observation.entry_id, True, candidate=candidate)
            return observation.entry_id

        calendar._decode_checkpoint_signature = None
        with patch("core.services.scheduler.run.optimizer.shared_decode.compute_metrics", wraps=compute_metrics) as metrics, \
                patch.object(native_preparation, "checkpoint_calendar_signature",
                             wraps=native_preparation.checkpoint_calendar_signature) as certificate, \
                patch.object(checkpoint_certificate, "calendar_checkpoint_signature",
                             wraps=checkpoint_certificate.calendar_checkpoint_signature) as signature_builder, \
                patch.object(native_preparation, "input_value", wraps=native_preparation.input_value) as input_encoding, \
                patch.object(scheduler, "schedule_prepared", wraps=scheduler.schedule_prepared) as native_decodes:
            def calendar_encodings():
                return sum(call.kwargs.get("field") == "calendar_signature" for call in input_encoding.call_args_list)
            first_capture = []
            ordinary = decode()
            entry_id = observe(ordinary, 1)
            assert certificate.call_count == calendar_encodings() == signature_builder.call_count == 0
            original = decode(decode_checkpoints=DecodeCheckpointRequest([1, 2], first_capture.append))
            assert observe(original, 2) == entry_id
            assert len(first_capture) == 2 and metrics.call_count == 2
            assert certificate.call_count == calendar_encodings() == signature_builder.call_count == 1
            component = first_capture[0].signature[9]
            assert component == checkpoint.signature[9]
            assert component is session.native_preparation.checkpoint_calendar_component()
            first_found = archive.entry(entry_id).first_found_elapsed_ms
            cached_sink = []
            reused = decode(decode_resume=first_capture[0],
                            decode_checkpoints=DecodeCheckpointRequest([1, 2], cached_sink.append))
            assert reused.receipt["execution_kind"] == "decision_reused" and reused.receipt["verified"]
            assert reused.receipt["actual_decoder_calls"] == 0 and not cached_sink
            assert reused.results == original.results and reused.metrics == original.metrics
            assert metrics.call_count == native_decodes.call_count == 2
            trial_context = dict(owned["graph_ready_context"])
            priority = dict(trial_context["graph_priority_key_by_op_id"])
            priority[4] = priority[2]
            trial_context["graph_priority_key_by_op_id"] = priority
            trial_sink = []
            trial = decode(graph_ready_context=trial_context, decode_resume=first_capture[0],
                           decode_checkpoints=DecodeCheckpointRequest([1, 2], trial_sink.append))
            assert trial.receipt["execution_kind"] == "trial_decode" and not trial.receipt["verified"]
            assert trial.receipt["actual_decoder_calls"] == 1 and metrics.call_count == 3
            assert trial_sink and all(item.signature[9] is component for item in trial_sink)
            recaptured_sink = []
            recaptured = decode(redecode_reason="capture_checkpoints",
                                decode_checkpoints=DecodeCheckpointRequest([1, 2], recaptured_sink.append))
            assert recaptured.receipt["execution_kind"] == "capture_checkpoints"
            assert len(recaptured_sink) == 2 and metrics.call_count == 4
            assert observe(recaptured, 9) == entry_id
            assert archive.entry(entry_id).first_found_elapsed_ms == first_found
            assert session.actual_decoder_calls == native_decodes.call_count == 4
            assert session.new_decisions == session.reused_decisions == 1
            assert certificate.call_count == calendar_encodings() == signature_builder.call_count == 1
            assert all(item.signature[9] is component for item in recaptured_sink)

            next_owner = new_session(scheduler)
            assert next_owner.native_preparation is not session.native_preparation
            next_capture = []
            decode(owner=next_owner, decode_checkpoints=DecodeCheckpointRequest([1], next_capture.append))
            assert certificate.call_count == calendar_encodings() == 2 and signature_builder.call_count == 1
            assert next_capture[0].signature[9] == component


def test_ig_pending_contents_bound_memory_expire_scores_and_verify_full_decode(monkeypatch):
    from tests._support.optimizer_graph_ready_benchmark import ContinuousCalendar

    search = object.__new__(ig_module.IteratedGreedySearch)
    profile = next(p for p in resolve_v2_profiles(seed=0, objective_name="min_overdue") if p.slug == "balanced")
    search.profile = ig_module.ig_decode_profile(profile)
    search.parent = SimpleNamespace(batch_order=("B1",), order=(1,), inherited=(), prepared=None)
    search.scores, search.pending_output, search.decoded_entries = {}, None, OrderedDict()
    search.scored_decodes = 0
    search.checkpoints = CheckpointStore(1)
    monkeypatch.setattr(search.checkpoints, "best_for", lambda *args, **kwargs: SimpleNamespace(position=1))
    search.solution_pool = SimpleNamespace(size=3)
    oracle_scheduler = GreedyScheduler(calendar_service=ContinuousCalendar(), config_service=config_snapshot())
    search.decode_session = open_shared_search(
        objective_name="min_overdue", scheduler=oracle_scheduler, operations=[], batches={},
        required_hours_by_op_id={}, seed_results=[], downtime_map={}, resource_pool=DISABLED_RESOURCE_POOL, graph_ready_context=None,
        outside_occupancies=(),
        start_dt=BASE, end_date=NO_END_DATE, readiness_gate_enabled=False, clock=lambda: 0.0, started_at=0.0,
        deadline=10.0, configured_seconds=10).decode_session
    search.budget = search.decode_session.budget
    search.limits = SimpleNamespace(max_decodes=100)
    search.report = {"objective_name": "min_overdue", "decodes": 0}
    search.incumbent = SimpleNamespace(
        best={"score": (0.0,)}, observe_trial=lambda candidate: None,
        report_state=detached_report("min_overdue"))
    accepted, evaluations = [], []
    search._consider_for_incumbent = lambda candidate, *, capture_of: accepted.append(candidate)
    # 续排试算总会带回断点已排的前缀行，每次只留最新的一个待验结果。
    rows = [ScheduleResult(index, "OP", "B1", index, "M1", "O1", at(), at(1), op_type_id="T1")
            for index in range(1, 20001)]
    template = {"results": rows, "summary": ScheduleSummary(True, 20000, 20000, 0, [], [], 0.0), "score": (10.0,)}

    def evaluate(**kwargs):
        resumed = "decode_resume" in kwargs
        decision, _parent = kwargs["repair"]
        evaluations.append((decision.operation_order, resumed))
        # Same receipt shape as the shared decode session: one real decode, verified unless resumed.
        request_id = len(evaluations)
        return {"results": list(template["results"]), "summary": deepcopy(template["summary"]), "score": template["score"],
                "archive_ref": CandidateArchiveRef(request_id),
                "decode_receipt": {"request_id": request_id, "actual_decoder_calls": 1, "verified": not resumed}}

    search.evaluate = evaluate
    reference = SimpleNamespace(checkpoints=[], order=(1,))
    first, second = tuple(range(1, 20001)), (2, 1) + tuple(range(3, 20001))
    assert search._score_trial(first, reference) == ((10.0,), True)
    assert search._score_trial(second, reference) == ((10.0,), True)
    assert search.pending_output is not None and search.pending_output.order == second
    assert first not in search.scores
    entry = search._decode_entry(second)
    assert entry is not None and entry.score == (10.0,)
    assert search.pending_output is None
    assert search.scores[second] == ((10.0,), True)
    assert len(accepted) == 1 and evaluations[-1] == (second, False)
    # 被顶替的试算分数随之作废：再评分会重新续排一次。
    assert search._score_trial(first, reference) == ((10.0,), True)
    assert evaluations.count((first, True)) == 2

    for index, changed in enumerate(("output", "score"), 30000):
        template.update(results=[rows[0]], summary=ScheduleSummary(True, 1, 1, 0, [], [], 0.0), score=(10.0,))
        order = (index,)
        search._score_trial(order, reference)
        if changed == "output":
            template["results"] = [replace(rows[0], op_type_id="T2")]
        else:
            template["score"] = (11.0,)
        with pytest.raises(ValidationError) as caught:
            search._decode_entry(order)
        assert caught.value.details["reason"] == "decode_checkpoint_equivalence_violation"
        assert search.pending_output is None and order not in search.scores
        assert len(accepted) == 1

    template.update(score=(10.0,))
    search._score_trial((40000,), reference)
    search._set_parent(SimpleNamespace(batch_order=("B2",), order=(1,), inherited=(), prepared=None), profile)
    assert search.pending_output is None
    assert not search.scores and not search.decoded_entries

    # Keep the existing bounded-content oracle above, then exercise the new shared path
    # with native decoding, native metrics and the real archive observer.
    from core.services.scheduler.graph.analysis_service import ScheduleGraphAnalysisService
    from core.services.scheduler.graph.types import OperationGraphEdge, OperationGraphNode
    from core.services.scheduler.run.optimizer.graph.candidates import (
        PreparedDecisionFeatures,
        evaluate_graph_ready_candidate,
    )
    from core.services.scheduler.run.optimizer.graph.iterated_greedy_contract import (
        IteratedGreedyLimits,
        new_iterated_greedy_report,
    )
    from core.services.scheduler.run.optimizer.graph.iterated_greedy_moves import parent_from_candidate
    from core.services.scheduler.run.optimizer.graph.repair import EliteRepairPool
    from core.services.scheduler.run.optimizer.graph.repair_contract import EliteRepairLimits
    from core.services.scheduler.run.optimizer.graph.repair_decisions import (
        RepairDecision,
        prepare_repair_parent,
        prepare_repair_scope,
    )
    from core.services.scheduler.run.optimizer.graph.v2_features import enrich_graph_ready_v2_metrics

    def native_search(calendar):
        clock = perf_counter
        case = _saturated_case(batch_count=2, ops_per_batch=2)
        operations, batches, context = case["operations"], case["batches"], case["graph_ready_context"]
        case.update(seed_results=[], machine_downtimes={}, resource_pool=DISABLED_RESOURCE_POOL,
                    batch_order_override=list(batches), dispatch_rule="slack")
        nodes = [OperationGraphNode(node_id=str(op.id), op_id=op.id, batch_id=op.batch_id, op_code=op.op_code,
                                    seq=op.seq,
                                    duration_minutes=round((op.setup_hours + op.unit_hours * batches[op.batch_id].quantity) * 60),
                                    machine_id=op.machine_id)
                 for op in operations]
        edges = [OperationGraphEdge(str(parent), str(child))
                 for child, parents in context["predecessor_op_ids_by_op_id"].items() for parent in parents]
        node_metrics = ScheduleGraphAnalysisService().analyze_precedence(
            nodes, edges, metrics_mode="full"
        ).node_metrics
        context["node_metrics_by_op_id"] = {int(key): value for key, value in node_metrics.items()}
        scheduler = GreedyScheduler(calendar_service=calendar, config_service=config_snapshot(auto_assign_enabled="no"))
        started = clock()
        native_decodes = Mock(wraps=scheduler.schedule_prepared)
        monkeypatch.setattr(scheduler, "schedule_prepared", native_decodes)
        owner = open_shared_search(
            objective_name="min_overdue", scheduler=scheduler, operations=operations, batches=batches,
            required_hours_by_op_id=required_hours_by_op_id(operations, batches), seed_results=case["seed_results"],
            outside_occupancies=(),
            downtime_map=case["machine_downtimes"], resource_pool=DISABLED_RESOURCE_POOL, graph_ready_context=context,
            start_dt=case["start_dt"], end_date=NO_END_DATE, readiness_gate_enabled=False, clock=clock,
            started_at=started, deadline=started + 10, configured_seconds=10)
        session = owner.decode_session
        metrics = enrich_graph_ready_v2_metrics(context["node_metrics_by_op_id"],
                                                operations_by_id=session.operations_by_id,
                                                batches=batches, start_dt=case["start_dt"], calendar_service=calendar,
                                                graph_ready_context=context, downtime_map={}, seed_results=[],
                                                readiness_gate_enabled=False, budget=unbounded_search_budget(),
                                                native_preparation=session.native_preparation)
        assert metrics is not None
        features = PreparedDecisionFeatures(metrics)
        view = owner.open_view("min_overdue")
        report = view.report
        decode_profile = ig_module.ig_decode_profile(profile)

        def evaluate(**kwargs):
            return evaluate_graph_ready_candidate(
                prepared_decision_features=features, strategy=SortStrategy.PRIORITY_FIRST, params=None,
                dispatch_rule="slack", objective_name="min_overdue", version=0, decode_session=session, **kwargs)

        # An explicit decision comes from a decoded parent; decode it outside the counted session and scheduler.
        plain = production_decode(GreedyScheduler(calendar_service=calendar,
                                                  config_service=config_snapshot(auto_assign_enabled="no")), **case)
        decision = RepairDecision(tuple(batches), tuple(op.id for op in operations), ())
        source = evaluate(profile=decode_profile, order=list(decision.batch_order),
                          repair=(decision, prepare_repair_parent(
                              {"results": plain.results, "decoded_batch_order": plain.decoded_batch_order},
                              scope=prepare_repair_scope(session.operations_by_id, session.native_preparation))))
        report.mark_candidate_evaluated(source, origin="baseline")
        owner.sync(view)
        source = view.candidate
        parent = parent_from_candidate(source,
                                       prepared=prepare_repair_parent(
                                           source,
                                           scope=prepare_repair_scope(
                                               session.operations_by_id, session.native_preparation)))
        limits = IteratedGreedyLimits(due_date_seed=False, checkpoint_count=3, max_decodes=20)
        pool = EliteRepairPool(limits=EliteRepairLimits(), objective_name="min_overdue",
                               seed=0, best=source, report_state=report, decode_session=session,
                               decision_features=features)
        search = ig_module.IteratedGreedySearch(
            limits=limits, parent=parent, profile=decode_profile, pool=pool, evaluate=evaluate,
            metrics_by_op_id=metrics.successor, seed=0, report_state=report,
            report=new_iterated_greedy_report(objective_name="min_overdue"), decode_session=session)
        search.best = source
        return search, owner, session, native_decodes

    with native_calendar() as calendar:
        native, owner, session, native_decodes = native_search(calendar)
        source_entry = native.best["archive_ref"].entry_id
        reference = native._decode_entry((1, 2, 3, 4), redecode_reason="capture_checkpoints")
        assert reference is not None and len(reference.checkpoints) == 3
        trial_order = (1, 3, 2, 4)
        # An actual DAG alternative preserves the first pick, so its native continuation
        # remains a trial until a full decode verifies its contents.
        resume = native.checkpoints.best_for(reference.checkpoints, base_order=reference.order,
                                              trial_order=trial_order)
        assert resume is not None and resume.prefix_length == 1
        known_entries, before_new = (source_entry, reference.candidate["archive_ref"].entry_id), session.new_decisions
        assert all(entry_id in owner.archive for entry_id in known_entries)
        observed, observe = [], native.incumbent.observe_trial

        def observe_trial(candidate):
            # What the archive and the session hold when the search observes the trial, before any full decode.
            observed.append((candidate, candidate["archive_ref"].entry_id in owner.archive, session.new_decisions))
            return observe(candidate)

        monkeypatch.setattr(native.incumbent, "observe_trial", observe_trial)
        # The trial improves on the best, so scoring it runs the full decode that must reproduce it.
        trial_score = native._score_trial(trial_order, reference)
        ((trial, archived_when_observed, decisions_when_observed),) = observed
        assert not trial["decode_receipt"]["verified"]
        assert trial["decode_receipt"]["execution_kind"] == "trial_decode"
        assert not archived_when_observed and decisions_when_observed == before_new
        assert all(entry_id in owner.archive for entry_id in known_entries)
        assert type(trial["archive_ref"].entry_id) is int and not trial["decode_receipt"].get("observation_bound")
        verified = native.decoded_entries[trial_order]
        assert trial_score == (verified.score, True)
        assert verified.candidate["decode_receipt"]["verified"]
        assert verified.candidate["decode_receipt"]["execution_kind"] == "validation_decode"
        assert verified.candidate["decode_receipt"]["observation_bound"]
        assert native.pending_output is None
        assert session.actual_decoder_calls == native_decodes.call_count == 4
        assert session.new_decisions == 2 and owner.archive.entry(source_entry).first_found_elapsed_ms >= 0

        # Expired phase-local scores do not turn a known full result back into a trial.
        native.scores.pop(trial_order)
        native.decoded_entries.pop(trial_order)
        before_calls = session.actual_decoder_calls
        assert native._score_trial(trial_order, reference) == (verified.score, True)
        assert session.actual_decoder_calls == before_calls and session.reused_decisions == 1
        assert native.pending_output is None
        assert session.stats()["execution_counts"]["trial_decode"] == 1


def test_calendar_content_cache_does_not_reuse_rolled_back_transaction(schema_conn):
    conn = schema_conn
    conn.execute(
        "INSERT INTO WorkCalendar (date,day_type,efficiency,allow_normal,allow_urgent,periods_json) "
        "VALUES ('2026-09-08','workday',1,'yes','yes','[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]')"
    )
    conn.commit()
    calendar = CalendarEngine(calendar_inputs_from_capture(ProductionFactsCapture(conn), operator_ids=()))
    original_reader = checkpoint_certificate.calendar_checkpoint_signature
    with patch.object(checkpoint_certificate, "calendar_checkpoint_signature",
                      side_effect=original_reader) as reader:
        original = calendar.certified_decode_checkpoint_snapshot()
        assert original[0] == "calendar-business-v1" and isinstance(original[1], tuple)
        assert calendar.certified_decode_checkpoint_snapshot() is original
        assert reader.call_count == 1

        conn.execute("BEGIN")
        conn.execute("UPDATE WorkCalendar SET efficiency=0.5 WHERE date='2026-09-08'")
        tx_calendar = CalendarEngine(calendar_inputs_from_capture(ProductionFactsCapture(conn), operator_ids=()))
        changed = tx_calendar.certified_decode_checkpoint_snapshot()
        before_rollback = conn.total_changes
        assert changed != original
        assert calendar.certified_decode_checkpoint_snapshot() is original
        conn.rollback()
        conn.execute("BEGIN")
        assert conn.total_changes == before_rollback
        rolled_back = CalendarEngine(calendar_inputs_from_capture(ProductionFactsCapture(conn), operator_ids=()))
        assert rolled_back.certified_decode_checkpoint_snapshot() == original
        assert reader.call_count == 3
        conn.rollback()

        conn.execute("PRAGMA query_only=ON")
        readonly_calendar = CalendarEngine(calendar_inputs_from_capture(ProductionFactsCapture(conn), operator_ids=()))
        readonly = readonly_calendar.certified_decode_checkpoint_snapshot()
        assert readonly == original and readonly_calendar.certified_decode_checkpoint_snapshot() is readonly
        assert reader.call_count == 4

    broken = CalendarEngine(replace(calendar._inputs, public_days=None))
    with pytest.raises(ValidationError) as caught:
        broken.certified_decode_checkpoint_snapshot()
    assert caught.value.field == "decode_checkpoint"
    assert caught.value.details["reason"] == "decode_checkpoint_calendar_unavailable"


def test_shared_preparation_reuses_seed_resource_hours_and_checkpoint_records():
    case = _saturated_case(batch_count=2, ops_per_batch=2)
    operations, batches = case["operations"], case["batches"]
    seeds = [ScheduleResult(99, "SEED", "FROZEN", 1, "M1", "O1", at(-1), at())]
    links = {"machines_by_op_type": {}, "operators_by_machine": {}, "machines_by_operator": {}}
    for op in operations:
        links["machines_by_op_type"].setdefault(op.op_type_id, []).append(op.machine_id)
        links["operators_by_machine"].setdefault(op.machine_id, []).append(op.operator_id)
        links["machines_by_operator"].setdefault(op.operator_id, []).append(op.machine_id)
    pool = ResourcePool(enabled=True, pair_rank={}, operator_skills=None, **{
        name: {key: tuple(values) for key, values in mapping.items()} for name, mapping in links.items()})
    operations[0].machine_id = None
    with native_calendar() as calendar, \
            patch.object(
                native_preparation,
                "prepare_resource_candidates",
                wraps=native_preparation.prepare_resource_candidates,
            ) as qualify, \
            patch.object(native_preparation, "input_record", wraps=native_preparation.input_record) as records:
        scheduler = GreedyScheduler(calendar_service=calendar, config_service=config_snapshot(auto_assign_enabled="yes"))
        hours = required_hours_by_op_id(operations, batches)
        session = open_shared_search(
            objective_name="min_overdue", scheduler=scheduler, operations=operations, batches=batches,
            required_hours_by_op_id=hours, seed_results=seeds, downtime_map={}, resource_pool=pool,
            outside_occupancies=(),
            graph_ready_context=case["graph_ready_context"], start_dt=case["start_dt"], end_date=NO_END_DATE,
            readiness_gate_enabled=False, clock=lambda: 0.0, started_at=0.0, deadline=100.0,
            configured_seconds=100).decode_session
        # The session takes the run input's standard hours as they are; no decode recomputes them.
        assert session.native_preparation.total_hours_by_op_id == hours
        changes = dict(objective_name="min_overdue", strategy=SortStrategy.FIFO, strategy_params=None,
                       dispatch_mode="sgs", graph_enabled=True, graph_score_enabled=True,
                       batch_order_override=list(batches),
                       graph_priority_key_by_op_id=case["graph_ready_context"]["graph_priority_key_by_op_id"])
        first = decode_in_session(session, dispatch_rule="slack",
                                  decode_checkpoints=DecodeCheckpointRequest([1], lambda item: None), **changes)
        prepared_counts = qualify.call_count, records.call_count
        assert prepared_counts[0] > 0
        assert prepared_counts[1] == len(operations) + len(batches)
        second = decode_in_session(session, dispatch_rule="cr",
                                   decode_checkpoints=DecodeCheckpointRequest([1], lambda item: None), **changes)
        assert session.actual_decoder_calls == 2
        assert (qualify.call_count, records.call_count) == prepared_counts
        assert first.used_params["dispatch_rule"] == "slack" and second.used_params["dispatch_rule"] == "cr"
        reused = decode_in_session(session, dispatch_rule="cr", **changes)
        assert reused.receipt["execution_kind"] == "decision_reused" and session.actual_decoder_calls == 2
        assert reused.results is second.results
        scope = prepare_repair_scope(session.operations_by_id, session.native_preparation)
        parent = prepare_repair_parent(
            {"results": first.results, "decoded_batch_order": first.decoded_batch_order},
            scope=scope,
        )
        ig_parent = parent_from_candidate({"summary": first.summary}, prepared=parent)
        assert ig_parent is not None
        decision = next(
            iter_resource_decisions(
                batch_order=ig_parent.batch_order,
                operation_order=ig_parent.order,
                prepared_parent=parent,
            )
        )
        priority_keys, operation_resources = repair_decision_inputs(decision, parent)
        assert operation_resources == {1: ("M2", "O1")}
        variant = decode_and_metrics(
            decode_session=session, objective_name="min_overdue", strategy=SortStrategy.FIFO,
            strategy_params=None, batch_order_override=list(decision.batch_order),
            dispatch_mode="sgs", dispatch_rule="slack", graph_enabled=True, graph_score_enabled=True,
            graph_priority_key_by_op_id=priority_keys, operation_resources=operation_resources,
            resource_pair_rank={}, decode_checkpoints=DecodeCheckpointRequest([1], lambda item: None),
        )
        assert variant.receipt["execution_kind"] == "new_decision" and session.actual_decoder_calls == 3
        assert records.call_count == prepared_counts[1] + 1


def test_resumed_decode_captures_carry_the_checkpoint_prefix_picks():
    case = _saturated_case(batch_count=3, ops_per_batch=2)
    with native_calendar() as calendar:
        scheduler = GreedyScheduler(calendar_service=calendar, config_service=config_snapshot(auto_assign_enabled="no"))
        full_captures = []
        full = _decode(scheduler, case, decode_checkpoints=DecodeCheckpointRequest([1, 3, 5], full_captures.append))
        resumed_captures = []
        resumed = _decode(scheduler, case, decode_resume=full_captures[0],
                          decode_checkpoints=DecodeCheckpointRequest([3, 5], resumed_captures.append))
        assert resumed[0] == full[0]
        # A capture taken while resuming describes the whole decode so far, exactly like the full decode's.
        assert [(item.position, item.picked_op_ids, item.prefix_op_ids) for item in resumed_captures] == [
            (item.position, item.picked_op_ids, item.prefix_op_ids) for item in full_captures[1:]]


def test_tail_reuse_after_swapped_independent_picks_replaces_type_rows_in_place():
    case = _saturated_case(batch_count=3, ops_per_batch=1)
    for batch in case["batches"].values():
        batch.priority, batch.quantity = "normal", 1
    for op in case["operations"]:
        op.machine_id, op.operator_id, op.setup_hours, op.unit_hours = "M1", "O1", 1.0, 0.0
        op.op_type_id = op.op_type_name = "T1"
    case["graph_ready_context"]["graph_priority_key_by_op_id"] = {1: (1.0, 0.0), 2: (2.0, 0.0), 3: (3.0, 0.0)}
    trial = deepcopy(case)
    trial["graph_ready_context"]["graph_priority_key_by_op_id"] = {1: (2.0, 0.0), 2: (1.0, 0.0), 3: (3.0, 0.0)}
    with native_calendar() as calendar:
        scheduler = GreedyScheduler(calendar_service=calendar, config_service=config_snapshot(auto_assign_enabled="no"))
        captured = []
        reference = _decode(scheduler, case, decode_checkpoints=DecodeCheckpointRequest([2, 3], captured.append))
        full_trial = _decode(scheduler, trial)
        tail = DecodeTailReuse(captured)
        with patch.object(OwnedSegments, "__setitem__", autospec=True, side_effect=OwnedSegments.__setitem__) as writes:
            reused = _decode(scheduler, trial,
                             decode_checkpoints=DecodeCheckpointRequest([2, 3], lambda item: None, tail_reuse=tail))
    assert [row.op_id for row in reference[0]] == [1, 2, 3]
    assert [row.op_id for row in full_trial[0]] == [2, 1, 3]
    # After two swapped picks the state reconverges with the reference except for the op ids in
    # the machine's type history; the installed tail replaces exactly those rows by index.
    assert tail.reused_picks == 1 and tail.reason == "exact_state_reconvergence"
    assert reused[0] == full_trial[0]
    assert [(call.args[1], call.args[2][2]) for call in writes.call_args_list] == [(0, 2), (1, 1)]


def test_seed_resource_segments_belong_to_the_checkpoint_signature():
    from core.algorithm_runtime.seed_results import with_seed_resource_segments

    case = _saturated_case(batch_count=2, ops_per_batch=2)
    seed = ScheduleResult(99, "SEED", "FROZEN", 1, "M1", "O1", at(-2), at(), op_type_name="SAME LABEL", op_type_id="T0")
    first_half = (at(-2), at(-1), "M1", "O1")
    seeded = dict(case, seed_results=[with_seed_resource_segments(seed, (first_half, (at(-1), at(), "M2", "O2")))])
    moved = dict(case, seed_results=[with_seed_resource_segments(seed, (first_half, (at(-1), at(), "M3", "O2")))])
    with native_calendar() as calendar:
        scheduler = GreedyScheduler(calendar_service=calendar, config_service=config_snapshot(auto_assign_enabled="no"))
        captured = []
        full = _decode(scheduler, seeded, decode_checkpoints=DecodeCheckpointRequest([1], captured.append))
        assert _decode(scheduler, seeded, decode_resume=captured[0])[0] == full[0]
        with pytest.raises(ValidationError) as caught:
            _decode(scheduler, moved, decode_resume=captured[0])
        assert caught.value.details["reason"] == "decode_checkpoint_signature_mismatch"


def test_pool_content_belongs_to_the_checkpoint_signature(schema_conn):
    from core.services.scheduler import resource_pool_builder
    from core.services.workbench.run.input_runtime import runtime_resource_inputs
    from core.services.workbench.run.preflight_facts import PreflightFacts

    conn = schema_conn
    conn.executemany("INSERT INTO OpTypes(op_type_id, name) VALUES (?, ?)", [("T0", "T0"), ("T1", "T1")])
    conn.executemany("INSERT INTO Machines(machine_id, name) VALUES (?, ?)", [("M1", "M1"), ("M2", "M2")])
    conn.executemany("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES (?, ?)",
                     [("M1", "T0"), ("M1", "T1"), ("M2", "T1")])
    conn.executemany("INSERT INTO Operators(operator_id, name) VALUES (?, ?)", [("O1", "O1"), ("O2", "O2")])
    conn.executemany(
        "INSERT INTO OperatorMachine(operator_id, machine_id, skill_level, is_primary) VALUES (?, ?, ?, ?)",
        [("O1", "M1", "expert", "yes"), ("O2", "M1", "normal", "yes"), ("O2", "M2", "normal", "no")],
    )
    conn.commit()
    case = _saturated_case(batch_count=2, ops_per_batch=2)
    for op in case["operations"]:
        op.machine_id = op.operator_id = None

    def build_pool():
        with PreflightFacts.open(conn) as facts:
            return resource_pool_builder.build_resource_pool(
                cfg=SimpleNamespace(auto_assign_enabled=True), algo_ops=case["operations"],
                resource_facts=runtime_resource_inputs(facts).resources,
            )

    pool, rebuilt = build_pool(), build_pool()
    assert rebuilt is not pool and rebuilt == pool
    ranked = pool.with_pair_rank({("O2", "M1"): pool.rank("O2", "M1") + 1})
    with native_calendar() as calendar:
        scheduler = GreedyScheduler(calendar_service=calendar, config_service=config_snapshot(auto_assign_enabled="yes"))
        captured = []
        full = _decode(scheduler, dict(case, resource_pool=pool),
                       decode_checkpoints=DecodeCheckpointRequest([2], captured.append))
        # The same captured facts built again resume; one different pair rank is a different decode input.
        assert _decode(scheduler, dict(case, resource_pool=rebuilt), decode_resume=captured[0])[0] == full[0]
        with pytest.raises(ValidationError) as caught:
            _decode(scheduler, dict(case, resource_pool=ranked), decode_resume=captured[0])
        assert caught.value.details["reason"] == "decode_checkpoint_signature_mismatch"
