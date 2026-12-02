"""Reuse runtime resource/freeze builders without accepting their degraded path."""

from dataclasses import dataclass
from datetime import datetime
from functools import partial
from time import monotonic
from typing import Dict, List, Optional, Tuple

from core.algorithm_contracts.types import ScheduleResult
from core.services.scheduler.resource_pool_builder import (
    CapturedResourceFacts,
    build_resource_pool,
    extend_downtime_map_for_resource_pool,
    load_machine_downtimes,
)
from core.services.scheduler.run.freeze_window import FreezeWindowOutcome, build_freeze_window_seed
from core.services.scheduler.run.schedule_input_contracts import SeedPreparation, SolverResources
from core.services.scheduler.run.schedule_input_runtime_support import prepare_runtime_seeds
from core.services.workbench.facts.run_input_rows import fail
from core.shared.local_datetime import row_interval

from .input_execution import UNPROVEN_RESOURCE_MESSAGE, ProvenAutoPairChecker
from .input_piece import validate_piece_seed_precedence
from .input_points import read_point_freeze_rows
from .schedule_occupancy_constraints import find_held_occupancy_conflicts


class _ScopedResourceFacts:
    """CapturedResourceFacts 的只读视图，剔除范围外零时长报工导致可用时刻不明的设备与人员。"""

    def __init__(self, base: CapturedResourceFacts, excluded_machines, excluded_operators):
        self._base = base
        self.machines = [m for m in base.machines if m.machine_id not in excluded_machines]
        self.operators = {oid: row for oid, row in base.operators.items() if oid not in excluded_operators}
        self.links = [
            row
            for row in base.links
            if row["machine_id"] not in excluded_machines and row["operator_id"] not in excluded_operators
        ]

    def qualifications_for(self, operator_ids):
        return self._base.qualifications_for(operator_ids)


@dataclass(frozen=True)
class RuntimeResourceInputs:
    resources: CapturedResourceFacts
    downtimes: Dict[str, List[Tuple[datetime, datetime]]]


def stored_point_validator(facts, version):
    work = None

    def validate(row):
        nonlocal work
        if work is None:
            context = facts.official_source(version)
            reader = context["point_work"] if context is not None else None
            work = reader() if reader is not None else {}
        item = work.get(row.op_id)
        if item is None or not item["witness"].matches(row):
            fail("point_evidence_unproven", "有零工时工序在正式计划里找不到对应依据，这次排产没有开始。请重新做排产检查后再排。", op_id=row.op_id)
        return item["witness"]

    return validate


def _occupies_machine(seed):
    # 外协和零工时安排不占设备时段，采用复核也不按停机检查。设备号来自排程外键或已准入的实际报工，非空即真实设备。
    return seed["source"] == "internal" and seed["machine_id"] is not None and seed["start_time"] < seed["end_time"]


def _overlaps(seed, intervals):
    return [(start, end) for start, end in intervals if start < seed["end_time"] and end > seed["start_time"]]


def held_machine_downtimes(seeds, *, facts):
    """保留安排所用设备的有效停机，与候选采用同一口径：按安排自己的设备，从最早一条安排起读。"""
    internal = [seed for seed in seeds if _occupies_machine(seed)]
    if not internal:
        return {}
    return load_machine_downtimes(algo_ops=[ScheduleResult(**seed) for seed in internal],
                                  start_dt=min(seed["start_time"] for seed in internal),
                                  downtimes=runtime_resource_inputs(facts).downtimes)


def downtime_overlap(seed, downtimes):
    """保留的原安排排产时原样保留、不会避开停机；采用时却按停机复核，两者重叠的候选都采用不了。

    返回第一段压在这条安排上的停机；外协和零工时安排不占设备，返回 None。
    """
    if not _occupies_machine(seed):
        return None
    overlaps = _overlaps(seed, downtimes.get(seed["machine_id"], ()))
    return overlaps[0] if overlaps else None


def held_arrangements(*, facts, prev_version, start_dt, reschedulable_operations, hold_window) -> FreezeWindowOutcome:
    """排产会原样保留的原安排：落在本次不重排时段里的（含同批次一起保留的前道）；与排产计算同一口径、同样严格。

    只按本次的不重排时段保留原安排。正式计划里的锁定标记（旧版「锁定近期排程」顺带打上的）不再起作用：
    已开工、做完的工序由报工记录保护，其余工序要不要保持原安排，每次排产由不重排时段决定。

    前道原安排不在排产起日之后（排产起日前还没报工，或者没排过）的批次整批前后顺序保不住：
    这批本次不保留、照常重排，记进结果的 ``skipped_batch_ids`` 由排产检查事先提醒；
    零工时原安排的依据对不上抛 CandidateRunInputError（point_evidence_unproven）。
    """
    return build_freeze_window_seed(
        # 试调在来源排产起日上准备这份冻结结果，与来源排产同一口径。
        prev_version=prev_version,
        start_dt=start_dt,
        reschedulable_operations=reschedulable_operations,
        # 零工时点事件的见证在冻结前缀校验时取一次，随 seed 的 _point_evidence 带出。
        point_validator=stored_point_validator(facts, prev_version),
        schedule_rows_reader=partial(read_point_freeze_rows, facts=facts),
        # 工作台的配置副本已关掉按天数冻结；不重排时段为 None 时这里就不保留任何时段内的原安排。
        hold_window=hold_window,
    )


def runtime_resource_inputs(facts) -> RuntimeResourceInputs:
    """Prepare each stored runtime row once under its production capture owner."""
    capture = facts.capture
    if capture.runtime_resources is None:
        downtimes: Dict[str, List[Tuple[datetime, datetime]]] = {}
        for row in capture.table("MachineDowntimes"):
            # 已取消的不是停机；停机的设备号是 NOT NULL 外键，按库里原值分组。
            if row["status"] == "active":
                downtimes.setdefault(row["machine_id"], []).append(row_interval(row))
        for intervals in downtimes.values():
            intervals.sort(key=lambda interval: interval[0])
        capture.runtime_resources = RuntimeResourceInputs(
            resources=capture.resource_facts(),
            downtimes=downtimes,
        )
    return capture.runtime_resources


def prepare_seed_preparation(
    *,
    facts,
    prev_version,
    start_dt,
    operations,
    mutable,
    algo_ops,
    completed_ids,
    execution_seeds,
    execution_resource_segments,
    actual_group_intervals,
    outside_occupancies,
    hold_window,
    piece_scope,
    held: Optional[FreezeWindowOutcome] = None,
) -> SeedPreparation:
    seed_validator = partial(validate_piece_seed_precedence, scope=piece_scope) if piece_scope is not None else None
    resources = facts.capture.resource_facts()
    if held is None:
        held = held_arrangements(
            facts=facts, prev_version=prev_version, start_dt=start_dt,
            reschedulable_operations=mutable, hold_window=hold_window)
    held_conflicts = find_held_occupancy_conflicts(
        [seed for seed in held.seed_results if seed["op_id"] not in completed_ids],
        execution_resource_segments,
    )
    if held_conflicts:
        conflict = held_conflicts[min(held_conflicts)]
        resource_label = (
            f"设备 {conflict.resource_id}"
            if conflict.resource_kind == "machine_id"
            else f"人员 {conflict.resource_id}"
        )
        actual_span = f"{conflict.other_start.isoformat(sep=' ')} 至 {conflict.other_end.isoformat(sep=' ')}"
        fail(
            "locked_execution_resource_overlap",
            f"不重排时段保留的原安排与{resource_label}在 {actual_span} 的实际生产占用重叠，"
            "排出的方案不能采用。请核对现场记录，或到排产检查把不重排时段改短或不设。",
            op_id=conflict.op_id,
        )
    frozen, seeds, to_schedule, external_intervals = prepare_runtime_seeds(
        operations=operations, algo_ops=algo_ops,
        frozen_op_ids=held.frozen_op_ids, freeze_seed_results=held.seed_results,
        execution_completed_op_ids=completed_ids,
        execution_seed_results=execution_seeds,
        actual_group_intervals=actual_group_intervals,
        raise_schedule_empty_result_fn=lambda message, *, reason: fail(reason, message),
        validate_completed_seed_constraints_fn=seed_validator,
        validate_fixed_operator_qualifications_fn=resources.validate_fixed,
    )
    return SeedPreparation(
        frozen_op_ids=frozen,
        seed_results=seeds,
        freeze=held,
        to_schedule=to_schedule,
        unscheduled_external_seed_by_op=external_intervals,
        outside_occupancies=outside_occupancies,
    )


def prepare_solver_resources(business, solver_input) -> SolverResources:
    runtime = runtime_resource_inputs(business.facts)
    unproven_machines = business.execution_guard.unproven_machine_ids
    unproven_operators = business.execution_guard.unproven_operator_ids
    if unproven_machines or unproven_operators:
        completed = business.execution_guard.execution_completed_op_ids
        required_op_type_ids = frozenset(
            op.op_type_id
            for op in solver_input.to_schedule
            if op.source == "internal" and (op.machine_id is None or op.operator_id is None)
        )
        pair_checker = (
            ProvenAutoPairChecker(runtime.resources, required_op_type_ids=required_op_type_ids)
            if business.config.auto_assign_enabled and required_op_type_ids
            else None
        )
        for op in solver_input.to_schedule:
            if op.source != "internal":
                continue
            if op.machine_id in unproven_machines or op.operator_id in unproven_operators:
                fail("execution_resource_interval_unknown", UNPROVEN_RESOURCE_MESSAGE, op_id=op.id)
            if (
                pair_checker is not None
                and (op.machine_id is None or op.operator_id is None)
                and not pair_checker.has_pair(
                    op.op_type_id,
                    machine_id=op.machine_id,
                    operator_id=op.operator_id,
                    excluded_machines=unproven_machines,
                    excluded_operators=unproven_operators,
                )
                and pair_checker.has_pair(
                    op.op_type_id,
                    machine_id=op.machine_id,
                    operator_id=op.operator_id,
                )
            ):
                fail("execution_resource_interval_unknown", UNPROVEN_RESOURCE_MESSAGE, op_id=op.id)
        for seed in business.seeds.seed_results:
            if (
                seed["source"] == "internal"
                and seed["op_id"] not in completed
                and (seed["machine_id"] in unproven_machines or seed["operator_id"] in unproven_operators)
            ):
                fail("execution_resource_interval_unknown", UNPROVEN_RESOURCE_MESSAGE, op_id=seed["op_id"])
    resource_facts = (
        _ScopedResourceFacts(runtime.resources, unproven_machines, unproven_operators)
        if unproven_machines or unproven_operators
        else runtime.resources
    )
    downtime = load_machine_downtimes(algo_ops=business.algo_ops, start_dt=business.start, downtimes=runtime.downtimes)
    pool = build_resource_pool(cfg=business.config, algo_ops=solver_input.to_schedule, resource_facts=resource_facts)
    downtime = extend_downtime_map_for_resource_pool(
        resource_pool=pool, downtime_map=downtime, start_dt=business.start, downtimes=runtime.downtimes,
    )
    operator_ids = frozenset(
        item
        for item in (
            *(op.operator_id for op in business.operations),
            *(seed["operator_id"] for seed in business.seeds.seed_results),
            *pool.machines_by_operator,
        )
        if item is not None
    )
    calendar_engine = business.facts.calendar(operator_ids)
    seed_version = business.baseline_version + 1
    return SolverResources(
        calendar_engine=calendar_engine,
        downtime_map=downtime,
        resource_pool=pool,
        optimizer_seed_version=seed_version,
        clock=monotonic,
    )
