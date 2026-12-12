"""Runtime preparation decomposition must equal the actual slot requirement."""

from copy import copy
from datetime import datetime, timedelta
from typing import Optional
from unittest.mock import MagicMock

import pytest

from core.algorithm_contracts.resource_pool import DISABLED_RESOURCE_POOL
from core.algorithm_runtime.internal_slot import estimate_internal_slot
from core.algorithm_runtime.operation_effort import external_operation_effort, internal_operation_effort
from core.algorithm_runtime.piece_input import operation_batch
from core.algorithms.greedy.dispatch.batch_order import _dispatch_one
from tests._support.algo_operations import make_algo_op, make_batch


class FixedEfficiencyCalendar:
    def adjust_to_working_time(self, dt, **kwargs):
        return dt

    def add_effective_hours(self, start, hours, **kwargs):
        return start + timedelta(hours=hours / 0.5)  # every window works at efficiency 0.5

    def advance_effective_hours(self, start, hours, *, priority=None, operator_id=None, finish_by=None):
        slot_start = self.adjust_to_working_time(start, priority=priority, operator_id=operator_id)
        if finish_by is not None and (slot_start > finish_by if hours == 0.0 else slot_start >= finish_by):
            return (slot_start, slot_start, "deadline_exceeded") if hours == 0.0 else (None, None, "deadline_exceeded")
        slot_end = self.add_effective_hours(slot_start, hours, priority=priority, operator_id=operator_id)
        if finish_by is not None and slot_end > finish_by:
            return slot_start, slot_end, "deadline_exceeded"
        return slot_start, slot_end, None

    def add_calendar_days(self, value, days):
        return value + timedelta(days=days)

    def working_hours_between(self, start, end, **kwargs):
        return (end - start).total_seconds() / 3600

    def certified_slot_window(self, dt, **kwargs):
        return None  # certifies no constant work window, so no busy block is ever skipped

    def get_efficiency(self, dt, **kwargs):
        return 0.5


@pytest.mark.parametrize("piece,setup,unit,quantity,required", [
    (None, 2, 0.5, 10, 7), ("piece-1", 2, 0.5, 10, 2.5), (None, 0, 0, 10, 0),
])
def test_effort_matches_slot_and_keeps_standard_hours_before_efficiency(piece, setup, unit, quantity, required):
    op = make_algo_op(piece_id=piece, setup_hours=setup, unit_hours=unit)
    batch = make_batch(quantity=quantity)
    work = operation_batch(op, batch)
    effort = internal_operation_effort(op, batch, remaining_quantity=work.quantity, slot_quantity=work.quantity)
    assert effort.required_standard_hours is not None
    start = datetime(2026, 10, 13, 8)
    slot = estimate_internal_slot(
        calendar=FixedEfficiencyCalendar(), op=op, batch=work, machine_id="M1", operator_id="O1",
        base_time=start, prev_end=start, machine_timeline=[], operator_timeline=[], end_dt_exclusive=None,
        machine_downtimes=[], last_op_type_by_machine=None, abort_after=None,
        total_hours_base=effort.required_standard_hours,
    )
    assert effort.required_standard_hours == required
    assert effort.setup_standard_hours == setup
    assert effort.processing_standard_hours == required - setup
    assert slot.end_time - slot.start_time == timedelta(hours=required * 2)
    assert slot.total_hours == required * 2
    assert effort.setup_state == "pending" and effort.effort_basis == "runtime_requirement_v1"
    assert effort.quantity_basis == ("piece" if piece else "batch")
    assert effort.target_quantity == effort.remaining_quantity == work.quantity
    assert type(effort.target_quantity) is int
    assert batch.quantity == quantity


def test_external_merged_cycle_is_separate_from_internal_preparation():
    op = make_algo_op(id=4, piece_id="piece-2", source="external", setup_hours=0.0, unit_hours=0.0,
                      ext_merge_mode="merged", ext_group_id="G1", ext_group_total_days=3)
    effort = external_operation_effort(op, make_batch(quantity=10), remaining_quantity=1)
    assert effort.setup_standard_hours == effort.processing_standard_hours == effort.required_standard_hours == 0
    assert effort.external_cycle_days == 3 and effort.external_group_id == "G1"
    assert effort.external_merge_mode == "merged" and effort.setup_state == "external"
    assert effort.target_quantity == 1 and effort.quantity_basis == "piece"


@pytest.mark.parametrize("source,callback", [("internal", "schedule_internal"), ("external", "schedule_external")])
def test_batch_order_dispatch_supplies_required_operation_input(source, callback):
    op = make_algo_op(id=1, batch_id="B1", piece_id="P1", op_type_id="turning", op_type_name="turning",
                      setup_hours=0, unit_hours=1)
    batch = make_batch(quantity=20)
    op.source = source
    ctx, state = MagicMock(), MagicMock()
    ctx.native_preparation.operation_batch.side_effect = operation_batch
    ctx.schedule_internal.return_value = ctx.schedule_external.return_value = (None, {"code": "schedule_window_exceeded"})
    _dispatch_one(
        ctx, op=op, batches={"B1": batch}, state=state, base_time=datetime(2026, 10, 13),
        end_dt_exclusive=None, machine_downtimes={}, resource_pool=DISABLED_RESOURCE_POOL,
    )
    sent = ctx.schedule_internal.call_args if callback == "schedule_internal" else ctx.schedule_external.call_args
    if source == "internal":
        assert ctx.native_preparation.operation_batch.call_count == 1
        assert sent.kwargs["batch"].quantity == 1
    else:
        assert ctx.native_preparation.operation_batch.call_count == 0
        assert "batch" not in sent.kwargs
    assert batch.quantity == 20


def test_sgs_scoring_of_an_external_operation_builds_no_piece_batch(monkeypatch):
    from core.algorithms.greedy import schedule_preparation as prep_module
    from core.algorithms.greedy.scheduler import GreedyScheduler
    from core.services.scheduler.run.schedule_shared_search import open_shared_search
    from tests._support.schedule_decode import (
        NO_END_DATE,
        config_snapshot,
        decode_in_session,
        required_hours_by_op_id,
        shared_process_ledger,
    )

    copied = MagicMock(side_effect=operation_batch)
    monkeypatch.setattr(prep_module, "operation_batch", copied)
    batch = make_batch(batch_id="B1", quantity=20)
    op = make_algo_op(
        id=1, batch_id="B1", piece_id="P1", op_code="EXT", source="external",
        setup_hours=0.0, unit_hours=0.0, ext_days=2.0,
    )
    scheduler = GreedyScheduler(FixedEfficiencyCalendar(), config_snapshot(auto_assign_enabled="no"))
    batches = {"B1": batch}
    session = open_shared_search(
        objective_name="min_overdue", scheduler=scheduler, operations=[op], batches=batches,
        required_hours_by_op_id=required_hours_by_op_id([op], batches), seed_results=[], downtime_map={},
        historical_occupancies=(),
        resource_pool=DISABLED_RESOURCE_POOL, graph_ready_context=None, start_dt=datetime(2026, 10, 13, 8), end_date=NO_END_DATE,
        readiness_gate_enabled=False, ledger=shared_process_ledger("min_overdue")).decode_session
    decode_calls = MagicMock(wraps=session.native_preparation.operation_batch)
    monkeypatch.setattr(session.native_preparation, "operation_batch", decode_calls)
    decoded = decode_in_session(session, dispatch_mode="sgs")
    assert decoded.summary.scheduled_ops == 1 and decoded.summary.failed_ops == 0
    assert copied.call_count == 0
    assert decode_calls.call_count == 0
    assert session.native_preparation.piece_batches == {}
    assert batch.quantity == 20


def test_graph_node_projection_and_effort_use_scalar_piece_quantity_without_batch_copy(monkeypatch):
    from core.algorithm_runtime import piece_input
    from core.services.scheduler.graph import input_adapter

    copy_calls = MagicMock(wraps=copy)
    monkeypatch.setattr(piece_input, "copy", copy_calls)

    batch = make_batch(batch_id="B1", quantity=20)
    ext_single = make_algo_op(
        id=1, batch_id="B1", piece_id="P1", op_code="EXT1", source="external",
        setup_hours=0.0, unit_hours=0.0, ext_days=2.0,
    )
    ext_merged = make_algo_op(
        id=2, batch_id="B1", piece_id="P1", op_code="EXT2", source="external",
        setup_hours=0.0, unit_hours=0.0, ext_merge_mode="merged", ext_group_id="G1", ext_group_total_days=3.0,
    )
    ext_nodes = input_adapter.build_operation_nodes_from_rows(
        [ext_single, ext_merged], required_hours_by_op_id={}, resource_pool=DISABLED_RESOURCE_POOL, frozen_op_ids=frozenset())
    assert copy_calls.call_count == 0
    assert [node.duration_minutes for node in ext_nodes] == [2 * 24 * 60, 3 * 24 * 60]
    assert [node.op_id for node in ext_nodes] == [1, 2]

    internal_piece = make_algo_op(
        id=3, batch_id="B1", piece_id="P1", source="internal", setup_hours=2.0, unit_hours=0.5,
    )
    int_effort = internal_operation_effort(internal_piece, batch, remaining_quantity=1, slot_quantity=1)
    internal_nodes = input_adapter.build_operation_nodes_from_rows(
        [internal_piece],
        required_hours_by_op_id={3: float(int_effort.required_standard_hours)},
        resource_pool=DISABLED_RESOURCE_POOL,
        frozen_op_ids=frozenset(),
    )
    assert copy_calls.call_count == 0
    assert internal_nodes[0].duration_minutes == 150
    assert batch.quantity == 20

    ext_effort = external_operation_effort(ext_merged, batch, remaining_quantity=1)
    assert copy_calls.call_count == 0
    assert int_effort.target_quantity == 1 and int_effort.required_standard_hours == 2.5
    assert ext_effort.target_quantity == 1 and ext_effort.external_cycle_days == 3.0
    assert batch.quantity == 20


def test_piece_operation_dispatch_state_prev_end_uses_operation_release_floor():
    from core.algorithm_runtime.piece_input import operation_dispatch_state
    from core.algorithm_runtime.run_state import ScheduleRunState

    base = datetime(2026, 10, 13, 8, 0)
    piece_end = datetime(2026, 10, 13, 10, 0)
    batch_end = datetime(2026, 10, 13, 16, 0)
    state = ScheduleRunState(base_time=base)
    state.batch_progress["B1"] = batch_end
    graph_state = {
        "end_time_by_op_id": {1: piece_end},
        "predecessor_op_ids_by_op_id": {2: {1}, 3: set()},
    }
    dependent = operation_dispatch_state(state, graph_state, make_algo_op(id=2))
    independent = operation_dispatch_state(state, graph_state, make_algo_op(id=3))
    assert dependent.prev_end("B1") == piece_end
    assert independent.prev_end("B1") == base
    assert state.prev_end("B1") == batch_end


def _external_op(*, merged, total_days=3.0, material_ready_date: Optional[datetime] = datetime(2026, 10, 16)):
    # 与排产输入构建一致：合并组只带整组周期，单道外协只带自己的周期。
    return make_algo_op(id=5, op_code="EXT", source="external", setup_hours=0.0, unit_hours=0.0,
                        material_ready_date=material_ready_date, ext_days=None if merged else 2.0,
                        ext_merge_mode="merged" if merged else None, ext_group_id="G1" if merged else None,
                        ext_group_total_days=total_days if merged else None)


class _NaturalDayCalendar:
    def add_calendar_days(self, value, days):
        return value + timedelta(days=days)


@pytest.mark.parametrize("merged", [False, True])
def test_external_candidate_window_waits_for_material_like_the_placement(merged):
    from core.algorithm_runtime.piece_input import external_group_key
    from core.algorithm_runtime.run_state import ScheduleRunState
    from core.algorithms.greedy.dispatch.sgs_due_span import external_candidate_window
    from core.algorithms.greedy.external_groups import schedule_external

    base = datetime(2026, 10, 13, 8)
    op, calendar = _external_op(merged=merged), _NaturalDayCalendar()
    state = ScheduleRunState(base_time=base)
    window = external_candidate_window(calendar, state.external_group_cache, op=op, prev_end=base)
    result, blocked = schedule_external(calendar=calendar, op=op, batch_progress={},
                                        external_group_cache={}, base_time=base, end_dt_exclusive=None)
    assert result is not None and not blocked and window == (result.start_time, result.end_time)
    assert window[0] == datetime(2026, 10, 16)
    if merged:
        # An already placed group block is shared as-is, even when it started before this member's material.
        placed = (base, base + timedelta(days=3))
        state.external_group_cache[external_group_key(op)] = placed
        assert external_candidate_window(calendar, state.external_group_cache, op=op, prev_end=base) == placed


def test_merged_external_group_is_cached_only_when_it_fits_the_window():
    from core.algorithm_runtime.piece_input import external_group_key
    from core.algorithms.greedy.external_groups import schedule_external

    base = datetime(2026, 10, 13, 8)
    op, calendar = _external_op(merged=True, total_days=5.0, material_ready_date=None), _NaturalDayCalendar()
    cache = {}
    result, blocked = schedule_external(calendar=calendar, op=op, batch_progress={}, external_group_cache=cache, base_time=base,
                                        end_dt_exclusive=base + timedelta(days=2))
    assert result is None and blocked is not None and blocked["code"] == "schedule_window_exceeded"
    assert cache == {}
    result, blocked = schedule_external(calendar=calendar, op=op, batch_progress={}, external_group_cache=cache, base_time=base,
                                        end_dt_exclusive=base + timedelta(days=10))
    assert result is not None and not blocked
    assert cache == {external_group_key(op): (result.start_time, result.end_time)}
