"""Fixed resource blocking is shared while operation calendar windows stay dynamic."""

from datetime import datetime, timedelta
from fractions import Fraction

import pytest

from core.algorithm_contracts.resource_pool import ResourcePool
from core.algorithms.greedy.auto_assign import fixed_resource_inputs, prepare_resource_candidates
from core.algorithms.greedy.scheduler import GreedyScheduler, prepare_native_schedule_inputs
from core.services.scheduler.run.optimizer.graph import v2_capacity
from core.services.scheduler.run.optimizer.graph.v2_features import enrich_graph_ready_v2_metrics
from tests._support.algo_operations import make_algo_op, make_batch, make_schedule_result
from tests._support.busy_block_case import BASE, day_row, native_calendar
from tests._support.optimizer_graph_ready_benchmark import ContinuousCalendar
from tests._support.schedule_decode import config_snapshot, required_hours_by_op_id, unbounded_search_budget


def test_pair_blocking_is_prepared_once_across_feature_bases_and_operation_windows(monkeypatch):
    start = datetime(2026, 10, 14, 8)

    def at(hours):
        return start + timedelta(hours=hours)

    calls, merges = [], []

    class Calendar(ContinuousCalendar):
        def capacity_fraction_between(self, low, high, *, priority, operator_id):
            calls.append((low, high, priority, operator_id))
            scale = Fraction(1, 2) if priority == "urgent" else Fraction(1)
            return Fraction((high - low) // timedelta(microseconds=1), 3_600_000_000) * scale

    operations = [make_algo_op(id=number, batch_id=batch, seq=1, source="internal", setup_hours=0.0, unit_hours=2.0,
                               machine_id="M1", operator_id="O1", op_type_id="OT1", op_type_name="work")
                  for number, batch in ((1, "B1"), (2, "B2"))]
    batches = {"B1": make_batch(batch_id="B1", quantity=1, priority="normal", due_date="2026-10-14", ready_date=None),
               "B2": make_batch(batch_id="B2", quantity=1, priority="urgent", due_date="2026-10-15",
                                ready_date="2026-10-15")}
    seeds = [make_schedule_result(op_id=91, batch_id="B0", source="internal", machine_id="M1", operator_id="O2",
                                  start_time=at(1), end_time=at(3)),
             make_schedule_result(op_id=92, batch_id="B0", source="internal", machine_id="M2", operator_id="O1",
                                  start_time=at(2), end_time=at(4))]
    downtime = {"M1": [(at(4), at(5))]}
    pool = ResourcePool(enabled=True, machines_by_op_type={"OT1": ("M1",)}, operators_by_machine={"M1": ("O1",)},
                        machines_by_operator={}, pair_rank={}, operator_skills={"O1": frozenset({"OT1"})})
    original_merge = v2_capacity._merge_segments

    def merge(values):
        merges.append(list(values))
        return original_merge(values)

    calendar = Calendar()
    scheduler = GreedyScheduler(calendar_service=calendar, config_service=config_snapshot())
    preparation = prepare_native_schedule_inputs(
        {}, scheduler=scheduler, operations=operations, batches=batches,
        required_hours_by_op_id=required_hours_by_op_id(operations, batches), seed_results=seeds,
        historical_occupancies=(),
        resource_pool=pool, graph_ready_context=None)
    with monkeypatch.context() as scoped:
        scoped.setattr(v2_capacity, "_merge_segments", merge)
        result = enrich_graph_ready_v2_metrics(
            {1: {"bottleneck_machine_score": 1}, 2: {"bottleneck_machine_score": 1}},
            operations_by_id={op.id: op for op in operations}, batches=batches, start_dt=start,
            calendar_service=calendar, seed_results=seeds,
            downtime_map=downtime,
            graph_ready_context={"predecessor_op_ids_by_op_id": {1: set(), 2: set()}},
            readiness_gate_enabled=True, budget=unbounded_search_budget(), native_preparation=preparation)
    assert result is not None

    assert len(merges) == 1
    assert len(calls) == 5 and calls.count((start, at(16), "normal", "O1")) == 1
    assert (at(16), at(40), "urgent", "O1") in calls and (start, at(40), "urgent", "O1") in calls
    fields = ("residual_capacity_window_hours", "residual_capacity_pressure")
    views = (result.successor[1], result.successor[2], result.baseline[2])
    assert [row["due_budget_hours"] for row in views] == [16.0, 12.0, 20.0]
    assert all(key not in row for row in views for key in fields + ("residual_capacity_start_offset_hours",))

    seed_occupancies = [occ for app in preparation.seed_applications for occ in app.occupancies]
    prepared_blocking = v2_capacity.FixedResourceBlockingFacts(
        downtime_map=downtime, occupancies=seed_occupancies,
        resource_candidates_for=preparation.resource_candidates_for,
    )
    # (window, residual) hours: the pressure is the exact window share the fixed blocking takes (2/20 is 0.1, not
    # the 1.0 - 0.9 float drift).
    windows = (
        (operations[0], start, at(16), (16, 12)),
        (operations[1], at(16), at(40), (12, 12)),
        (operations[1], start, at(40), (20, 18)),
    )
    for op, window_start, window_end, (window_hours, residual_hours) in windows:
        cands = prepared_blocking.resource_candidates_for(op)
        standalone = v2_capacity.residual_capacity_for_operation(
            op, batch=batches[op.batch_id], start_dt=window_start,
            window_end=window_end, calendar_service=calendar,
            prepared=prepared_blocking,
            resource_candidates=cands,
            machine_operators=prepared_blocking.machine_operators(op, candidates=cands))
        assert tuple(standalone[key] for key in fields) == (window_hours, (window_hours - residual_hours) / window_hours)
    no_downtime_blocking = v2_capacity.FixedResourceBlockingFacts(
        downtime_map={}, occupancies=seed_occupancies,
        resource_candidates_for=preparation.resource_candidates_for)
    no_downtime_cands = no_downtime_blocking.resource_candidates_for(operations[0])
    changed = v2_capacity.residual_capacity_for_operation(
        operations[0], batch=batches["B1"], start_dt=start, window_end=at(16), calendar_service=calendar,
        prepared=no_downtime_blocking,
        resource_candidates=no_downtime_cands,
        machine_operators=no_downtime_blocking.machine_operators(operations[0], candidates=no_downtime_cands))
    # Without the downtime only the 3 seed hours block the 16-hour window.
    assert tuple(changed[key] for key in fields) == (16.0, 3 / 16)

    no_due_batches = {"B1": make_batch(batch_id="B1", quantity=1, priority="normal", due_date=None, ready_date=None)}
    no_due_preparation = prepare_native_schedule_inputs(
        {}, scheduler=scheduler, operations=[operations[0]], batches=no_due_batches,
        required_hours_by_op_id=required_hours_by_op_id([operations[0]], no_due_batches), seed_results=seeds,
        historical_occupancies=(),
        resource_pool=pool, graph_ready_context=None)
    calls.clear()
    no_due_result = enrich_graph_ready_v2_metrics(
        {1: {"bottleneck_machine_score": 1}},
        operations_by_id={operations[0].id: operations[0]},
        batches=no_due_batches,
        start_dt=start, calendar_service=calendar, seed_results=seeds,
        downtime_map=downtime,
        graph_ready_context={"predecessor_op_ids_by_op_id": {1: set()}},
        readiness_gate_enabled=True, budget=unbounded_search_budget(), native_preparation=no_due_preparation)
    assert no_due_result is not None
    assert calls == []
    assert no_due_result.successor[1]["bottleneck_due_gate"] == no_due_result.baseline[1]["bottleneck_due_gate"] == 0.0


def test_graph_nodes_take_static_machine_candidates_from_the_pool():
    from core.services.scheduler.graph import input_adapter

    rows = [make_algo_op(id=op_id, batch_id="B1", op_code="OP" + str(op_id), seq=op_id, source="internal",
                         setup_hours=0.0, unit_hours=1.0, op_type_id="T2" if op_id == 4 else "T1",
                         machine_id="M2" if op_id == 3 else None, operator_id=None) for op_id in range(1, 6)]
    batches = {"B1": make_batch(quantity=2)}
    pool = ResourcePool(enabled=True, machines_by_op_type={"T1": ("M1", "M2"), "T2": ("M1",)},
                        machines_by_operator={},
                        operators_by_machine={"M1": ("O1",), "M2": ("O2",)},
                        pair_rank={}, operator_skills={"O1": frozenset({"T1"}), "O2": frozenset({"T1"})})

    req_hours = required_hours_by_op_id(rows, batches)
    full = input_adapter.build_operation_nodes_from_rows(rows, required_hours_by_op_id=req_hours, resource_pool=pool,
                                                         frozen_op_ids=frozenset())
    per_operation = [input_adapter.build_operation_nodes_from_rows([row], required_hours_by_op_id=req_hours, resource_pool=pool,
                                                                   frozen_op_ids=frozenset())[0] for row in rows]
    assert per_operation == full
    assert full[0].candidate_machine_ids == full[1].candidate_machine_ids == full[4].candidate_machine_ids == ("M1", "M2")
    assert full[2].candidate_machine_ids == ("M2",)
    assert full[3].candidate_machine_ids == ("M1",)


def test_multi_segment_seed_result_blocks_each_resource_only_during_its_segment():
    from core.algorithm_contracts.resource_occupancy import (
        PreparedSeedApplication,
        project_internal_occupancies,
    )
    from core.algorithm_contracts.types import ScheduleResult
    from core.algorithm_runtime.seed_results import seed_resource_segments, with_seed_resource_segments

    start = datetime(2026, 10, 14, 8)
    at = lambda hours: start + timedelta(hours=hours)
    seed_base = ScheduleResult(
        op_id=91, op_code="OP-SEED", batch_id="B0", seq=1,
        machine_id="M1", operator_id="O1",
        start_time=at(0), end_time=at(4), source="internal",
    )
    seed = with_seed_resource_segments(
        seed_base,
        [(at(0), at(2), "M1", "O1"), (at(2), at(4), "M2", "O2")],
    )
    seed_app = PreparedSeedApplication(
        seed,
        project_internal_occupancies(seed, actual_segments=seed_resource_segments(seed) or ()),
    )
    pool = ResourcePool(
        enabled=True,
        machines_by_op_type={"OT1": ("M1", "M2")},
        machines_by_operator={},
        operators_by_machine={"M1": ("O1",), "M2": ("O2",)},
        pair_rank={}, operator_skills={"O1": frozenset({"OT1"}), "O2": frozenset({"OT1"})},
    )
    prepared = v2_capacity.FixedResourceBlockingFacts(
        downtime_map={},
        occupancies=seed_app.occupancies,
        resource_candidates_for=lambda op: prepare_resource_candidates(fixed_resource_inputs(op), pool),
    )
    batch = make_batch(batch_id="B1", quantity=1, priority="normal", due_date="2026-10-14", ready_date=None)
    for machine_id, operator_id in (("M1", "O1"), ("M2", "O2")):
        op = make_algo_op(
            id=1, batch_id="B1", seq=1, source="internal", setup_hours=0.0, unit_hours=2.0,
            machine_id=machine_id, operator_id=operator_id, op_type_id="OT1", op_type_name="work",
        )
        cands = prepared.resource_candidates_for(op)
        cap = v2_capacity.residual_capacity_for_operation(
            op, batch=batch, start_dt=start, window_end=at(8),
            calendar_service=ContinuousCalendar(), prepared=prepared,
            resource_candidates=cands,
            machine_operators=prepared.machine_operators(op, candidates=cands),
        )
        # Each pair is blocked only during its own 2-hour segment of the 8-hour window.
        assert cap["residual_capacity_window_hours"] == 8.0
        assert cap["residual_capacity_pressure"] == 0.25


def test_full_downtime_over_fractional_efficiency_days_yields_exact_zero_residual_capacity():
    rows = [
        day_row(day, efficiency=0.3, periods_json='[{"start":"08:00","end":"09:00","day_offset":0}]')
        for day in range(3)
    ]
    downtime = {
        "M1": [(BASE + timedelta(days=day), BASE + timedelta(days=day, hours=1)) for day in range(3)]
    }
    pool = ResourcePool(
        enabled=True,
        machines_by_op_type={"OT1": ("M1",)},
        machines_by_operator={},
        operators_by_machine={"M1": ("O1",)},
        pair_rank={}, operator_skills={"O1": frozenset({"OT1"})},
    )
    op = make_algo_op(
        id=1, batch_id="B1", seq=1, source="internal", setup_hours=0.0, unit_hours=1.0,
        machine_id="M1", operator_id="O1", op_type_id="OT1", op_type_name="work",
    )
    batch = make_batch(batch_id="B1", quantity=1, priority="normal", due_date="2026-09-10", ready_date=None)
    prepared = v2_capacity.FixedResourceBlockingFacts(
        downtime_map=downtime,
        occupancies=(),
        resource_candidates_for=lambda op: prepare_resource_candidates(fixed_resource_inputs(op), pool),
    )
    window_end = datetime(2026, 9, 11, 0, 0)
    with native_calendar(rows=rows) as calendar:
        cands = prepared.resource_candidates_for(op)
        cap = v2_capacity.residual_capacity_for_operation(
            op, batch=batch, start_dt=BASE, window_end=window_end,
            calendar_service=calendar, prepared=prepared,
            resource_candidates=cands,
            machine_operators=prepared.machine_operators(op, candidates=cands),
        )
    exact_hours = 3 * Fraction(*(0.3).as_integer_ratio())
    assert cap["residual_capacity_window_hours"] == float(exact_hours) == pytest.approx(0.9)
    # The downtime blocks the whole window: the pair's exact (window, residual) leaves a zero.
    assert prepared.window_capacity(("M1", "O1", "normal", BASE, window_end)) == (exact_hours, 0)
    assert cap["residual_capacity_pressure"] == 1.0


def test_graph_capacity_cache_preserves_per_op_excluded_operators():
    """R6-A2：同设备同工种同交期窗口下，短工序含短班人员（8h）与长工序排除短班人员（4h）两层缓存均不串值。"""
    start = datetime(2026, 10, 14, 8)
    at = lambda hours: start + timedelta(hours=hours)

    class TwoOperatorCalendar(ContinuousCalendar):
        def capacity_fraction_between(self, low, high, *, priority, operator_id):
            if operator_id == "O_SHORT":
                return Fraction(8, 1)
            if operator_id == "O_LONG":
                return Fraction(4, 1)
            return super().capacity_fraction_between(low, high, priority=priority, operator_id=operator_id)

    op_short = make_algo_op(
        id=1, batch_id="B1", seq=1, source="internal", setup_hours=0.0, unit_hours=2.0,
        machine_id=None, operator_id=None, op_type_id="OT1", op_type_name="work",
    )
    op_long = make_algo_op(
        id=2, batch_id="B2", seq=1, source="internal", setup_hours=0.0, unit_hours=6.0,
        machine_id=None, operator_id=None, op_type_id="OT1", op_type_name="work",
    )
    batches = {
        "B1": make_batch(batch_id="B1", quantity=1, priority="normal", due_date="2026-10-14", ready_date=None),
        "B2": make_batch(batch_id="B2", quantity=1, priority="normal", due_date="2026-10-14", ready_date=None),
    }
    pool = ResourcePool(
        enabled=True,
        machines_by_op_type={"OT1": ("M1",)},
        operators_by_machine={"M1": ("O_SHORT", "O_LONG")},
        machines_by_operator={"O_SHORT": ("M1",), "O_LONG": ("M1",)},
        pair_rank={},
        operator_skills={"O_SHORT": frozenset({"OT1"}), "O_LONG": frozenset({"OT1"})},
        excluded_operators_by_op_id={2: frozenset({"O_SHORT"})},
    )
    calendar = TwoOperatorCalendar()
    scheduler = GreedyScheduler(calendar_service=calendar, config_service=config_snapshot())

    for order in ([op_short, op_long], [op_long, op_short]):
        preparation = prepare_native_schedule_inputs(
            {}, scheduler=scheduler, operations=order, batches=batches,
            required_hours_by_op_id=required_hours_by_op_id(order, batches), seed_results=[],
            historical_occupancies=(), resource_pool=pool, graph_ready_context=None,
        )
        metrics = enrich_graph_ready_v2_metrics(
            {op.id: {"bottleneck_machine_score": 1.0} for op in order},
            operations_by_id={op.id: op for op in order},
            batches=batches,
            start_dt=start,
            calendar_service=calendar,
            downtime_map={},
            seed_results=[],
            graph_ready_context={"predecessor_op_ids_by_op_id": {1: set(), 2: set()}},
            readiness_gate_enabled=False,
            budget=unbounded_search_budget(),
            native_preparation=preparation,
        )
        assert metrics is not None
        assert metrics.successor[1]["due_budget_hours"] == 8.0
        assert metrics.successor[2]["due_budget_hours"] == 4.0
        assert metrics.baseline[1]["due_budget_hours"] == 8.0
        assert metrics.baseline[2]["due_budget_hours"] == 4.0

        prepared_blocking = v2_capacity.FixedResourceBlockingFacts(
            downtime_map={},
            occupancies=(),
            resource_candidates_for=preparation.resource_candidates_for,
        )
        cands_first = prepared_blocking.resource_candidates_for(order[0])
        cap_first = v2_capacity.residual_capacity_for_operation(
            order[0], batch=batches[order[0].batch_id], start_dt=start, window_end=at(16),
            calendar_service=calendar, prepared=prepared_blocking,
            resource_candidates=cands_first,
            machine_operators=prepared_blocking.machine_operators(order[0], candidates=cands_first),
        )
        cands_second = prepared_blocking.resource_candidates_for(order[1])
        cap_second = v2_capacity.residual_capacity_for_operation(
            order[1], batch=batches[order[1].batch_id], start_dt=start, window_end=at(16),
            calendar_service=calendar, prepared=prepared_blocking,
            resource_candidates=cands_second,
            machine_operators=prepared_blocking.machine_operators(order[1], candidates=cands_second),
        )
        by_id = {order[0].id: cap_first, order[1].id: cap_second}
        assert by_id[1]["residual_capacity_window_hours"] == 8.0
        assert by_id[2]["residual_capacity_window_hours"] == 4.0


def test_workload_gross_finish_uses_candidate_operator_and_survives_calendar_exhaustion():
    """R6-A1 图前序估算：自动派工前序优先用候选人员日历，遇视界耗尽不抛 6006。"""
    from core.errors import BusinessError, ErrorCode

    start = datetime(2026, 10, 14, 8)
    seen_operators = []

    class BoundedPersonalCalendar(ContinuousCalendar):
        def add_effective_hours(self, dt, hours, *, priority=None, operator_id=None):
            seen_operators.append(operator_id)
            if operator_id is None:
                return dt + timedelta(days=5)
            if operator_id == "O_EXHAUSTED":
                raise BusinessError(ErrorCode.CALENDAR_ERROR, "exhausted")
            if operator_id == "O_FIXED" and dt >= start + timedelta(days=1):
                raise BusinessError(ErrorCode.CALENDAR_ERROR, "past single personal shift")
            return dt + timedelta(hours=float(hours))

    op_pred = make_algo_op(
        id=1, batch_id="B1", seq=1, source="internal", setup_hours=0.0, unit_hours=2.0,
        machine_id="M1", operator_id=None, op_type_id="OT1", op_type_name="work",
    )
    op_succ = make_algo_op(
        id=2, batch_id="B1", seq=2, source="internal", setup_hours=0.0, unit_hours=2.0,
        machine_id="M1", operator_id="O_FIXED", op_type_id="OT1", op_type_name="work",
    )
    op_dead = make_algo_op(
        id=3, batch_id="B2", seq=1, source="internal", setup_hours=0.0, unit_hours=2.0,
        machine_id="M1", operator_id="O_EXHAUSTED", op_type_id="OT1", op_type_name="work",
    )
    op_dead_succ = make_algo_op(
        id=4, batch_id="B2", seq=2, source="internal", setup_hours=0.0, unit_hours=2.0,
        machine_id="M1", operator_id="O_FIXED", op_type_id="OT1", op_type_name="work",
    )
    ops = [op_pred, op_succ, op_dead, op_dead_succ]
    batches = {
        "B1": make_batch(batch_id="B1", quantity=1, priority="normal", due_date="2026-10-15", ready_date=None),
        "B2": make_batch(batch_id="B2", quantity=1, priority="normal", due_date="2026-10-15", ready_date=None),
    }
    pool = ResourcePool(
        enabled=True,
        machines_by_op_type={"OT1": ("M1",)},
        operators_by_machine={"M1": ("O_EXHAUSTED", "O_CAND")},
        machines_by_operator={"O_EXHAUSTED": ("M1",), "O_CAND": ("M1",)},
        pair_rank={},
        operator_skills={"O_EXHAUSTED": frozenset({"OT1"}), "O_CAND": frozenset({"OT1"})},
    )
    calendar = BoundedPersonalCalendar()
    scheduler = GreedyScheduler(calendar_service=calendar, config_service=config_snapshot())
    preparation = prepare_native_schedule_inputs(
        {}, scheduler=scheduler, operations=ops, batches=batches,
        required_hours_by_op_id=required_hours_by_op_id(ops, batches), seed_results=[],
        historical_occupancies=(), resource_pool=pool, graph_ready_context=None,
    )
    metrics = enrich_graph_ready_v2_metrics(
        {op.id: {"bottleneck_machine_score": 1.0} for op in ops},
        operations_by_id={op.id: op for op in ops},
        batches=batches,
        start_dt=start,
        calendar_service=calendar,
        downtime_map={},
        seed_results=[],
        graph_ready_context={"predecessor_op_ids_by_op_id": {1: set(), 2: {1}, 3: set(), 4: {3}}},
        readiness_gate_enabled=False,
        budget=unbounded_search_budget(),
        native_preparation=preparation,
    )
    assert metrics is not None
    assert None not in seen_operators
    assert "O_CAND" in seen_operators
