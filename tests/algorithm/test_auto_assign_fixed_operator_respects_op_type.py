"""回归测试：GreedyScheduler 自动选机时，固定 operator_id 而 machine_id 缺省的工序，只能选中 op_type_id 匹配的设备（M_OK），不得选用同人可操作但工种不符的 M_BAD，且 operator_id 保持固定值。"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

import pytest

from core.algorithm_contracts.resource_pool import ResourcePool
from tests._support.algo_operations import make_algo_op, make_batch
from tests._support.schedule_decode import config_snapshot, production_decode, required_hours_by_op_id


@dataclass
class _StubCalendarService:
    def adjust_to_working_time(self, dt: datetime, priority=None, operator_id: Optional[str] = None) -> datetime:  # noqa: D401
        return dt

    def add_effective_hours(self, start: datetime, hours: float, priority=None, operator_id: Optional[str] = None) -> datetime:
        return start + timedelta(hours=float(hours))  # round the clock at efficiency 1.0

    def advance_effective_hours(
        self, start: datetime, hours: float, *, priority=None, operator_id: Optional[str] = None, finish_by=None
    ):
        slot_start = self.adjust_to_working_time(start, priority=priority, operator_id=operator_id)
        if finish_by is not None and (slot_start > finish_by if hours == 0.0 else slot_start >= finish_by):
            return (slot_start, slot_start, "deadline_exceeded") if hours == 0.0 else (None, None, "deadline_exceeded")
        slot_end = self.add_effective_hours(slot_start, hours, priority=priority, operator_id=operator_id)
        if finish_by is not None and slot_end > finish_by:
            return slot_start, slot_end, "deadline_exceeded"
        return slot_start, slot_end, None

    def working_hours_between(self, start: datetime, end: datetime, priority=None, operator_id: Optional[str] = None) -> float:
        return (end - start).total_seconds() / 3600.0

    def certified_slot_window(self, dt: datetime, *, priority=None, operator_id: Optional[str] = None):
        return None  # certifies no constant work window, so no busy block is ever skipped

    def get_efficiency(self, dt: datetime, *, operator_id: Optional[str] = None) -> float:
        return 1.0

    def add_calendar_days(self, dt: datetime, days: float) -> datetime:
        return dt + timedelta(days=float(days or 0.0))


def test_auto_assign_fixed_operator_respects_op_type() -> None:

    from core.algorithms.greedy.scheduler import GreedyScheduler

    batches = {"B001": make_batch(batch_id="B001")}

    # 固定 operator_id，machine_id 缺省：应自动选机，且必须匹配 op_type_id
    op = make_algo_op(
        id=1,
        op_code="OP1",
        batch_id="B001",
        machine_id=None,  # missing
        operator_id="O1",  # fixed
        setup_hours=1.0,
        unit_hours=0.0,
        op_type_id="OT_OK",
        op_type_name="车削",
    )

    # machines_by_operator 含一个“错误工种”的设备 M_BAD，以及正确设备 M_OK
    resource_pool = ResourcePool(
        enabled=True,
        machines_by_op_type={"OT_OK": ("M_OK",)},
        operators_by_machine={"M_OK": ("O1",), "M_BAD": ("O1",)},
        machines_by_operator={"O1": ("M_BAD", "M_OK")},
        pair_rank={}, operator_skills=None,
    )

    sched = GreedyScheduler(calendar_service=_StubCalendarService(), config_service=config_snapshot(auto_assign_enabled="yes"))
    decoded = production_decode(
        sched,
        operations=[op],
        batches=batches,
        start_dt=datetime(2026, 1, 1, 8, 0, 0),
        resource_pool=resource_pool,
        dispatch_mode="batch_order",
        dispatch_rule="slack",
    )
    results, summary, used_params = decoded.results, decoded.summary, decoded.used_params

    assert summary.success is True, f"排产应成功，summary={summary}"
    assert summary.failed_ops == 0, f"failed_ops 应为 0，summary={summary}"
    assert len(results) == 1, f"应只有 1 条结果，实际 {len(results)}"
    assert used_params.get("auto_assign_enabled") == "yes", f"used_params 留痕异常：{used_params}"

    r0 = results[0]
    assert r0.machine_id == "M_OK", f"自动选机应尊重 op_type_id，仅允许 M_OK，实际 {r0.machine_id!r}"
    assert r0.operator_id == "O1", f"operator_id 应保持为固定值 O1，实际 {r0.operator_id!r}"


@pytest.mark.parametrize("failure", ["machine", "qualification"])
def test_auto_assign_keeps_machine_hours_qualification_failure_order(failure):
    from core.algorithm_runtime.auto_assign_contract import (
        AUTO_ASSIGN_REASON_MISSING_MACHINE_POOL,
        AUTO_ASSIGN_REASON_NO_OPERATOR_CANDIDATE,
    )
    from core.algorithm_runtime.owned_timeline import OwnedTimeline
    from core.algorithm_runtime.resource_quality import MachineTypeState
    from core.algorithms.greedy.auto_assign import auto_assign_internal_resources_attempt
    from core.algorithms.greedy.scheduler import GreedyScheduler, prepare_native_schedule_inputs

    op = make_algo_op(id=1, batch_id="B1", op_type_id="T1", setup_hours=2.0, unit_hours=0.0)
    batch = make_batch(batch_id="B1", quantity=1)
    pool = ResourcePool(enabled=True, machines_by_op_type={"T1": () if failure == "machine" else ("M1",)},
                        operators_by_machine={"M1": ("O1",)}, machines_by_operator={},
                        pair_rank={}, operator_skills={"O1": frozenset()})
    scheduler = GreedyScheduler(calendar_service=_StubCalendarService(), config_service=config_snapshot(auto_assign_enabled="yes"))
    batches = {"B1": batch}
    preparation = prepare_native_schedule_inputs({}, scheduler=scheduler, operations=[op], batches=batches,
                                                 required_hours_by_op_id=required_hours_by_op_id([op], batches),
                                                 seed_results=[], historical_occupancies=(), resource_pool=pool,
                                                 graph_ready_context=None)
    fallback_counts = {}
    attempt = auto_assign_internal_resources_attempt(
        calendar=scheduler.calendar, fallback_counts=fallback_counts, op=op, batch=batch, batch_progress={},
        machine_timeline=OwnedTimeline(), operator_timeline=OwnedTimeline(), base_time=datetime(2026, 1, 1, 8),
        end_dt_exclusive=None, machine_downtimes=None, resource_pool=pool,
        last_op_type_by_machine=MachineTypeState(), machine_busy_hours={}, operator_busy_hours={},
        resource_preparation=preparation, overlap_reuse=None, score_cache=None,
    )
    expected = (AUTO_ASSIGN_REASON_MISSING_MACHINE_POOL if failure == "machine"
                else AUTO_ASSIGN_REASON_NO_OPERATOR_CANDIDATE)
    counter = ("auto_assign_missing_machine_pool_count" if failure == "machine"
               else "auto_assign_no_operator_candidate_count")
    assert attempt.reason == expected
    assert attempt.pair_tie_occurred is False
    assert attempt.estimate is None
    assert fallback_counts == {counter: 1}
