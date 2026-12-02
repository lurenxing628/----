from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Sequence, Set, Tuple

from core.algorithm_contracts.resource_occupancy import ResourceOccupancy
from core.algorithm_contracts.resource_pool import ResourcePool
from core.algorithm_contracts.types import OpForScheduleAlgo
from core.models.batch import Batch
from core.models.schedule_config_runtime_snapshot import ScheduleConfigSnapshot
from core.services.scheduler.calendar.engine import CalendarEngine
from core.services.scheduler.execution.execution_fact_provider import ExecutionFact

from .freeze_window import FreezeWindowOutcome


@dataclass(frozen=True)
class ExecutionGuardState:
    execution_facts: Mapping[int, ExecutionFact]
    #: 历史实占按资源排好的正时段 ``(开始, 结束, 工序)``：多段完工的执行种子各段，加上范围外实占；
    #: 候选校验与采用复核（``collect_resource_segments``）把它们当历史实占，与新安排一起查重叠。
    execution_resource_segments: Mapping[Tuple[str, str], Sequence[Tuple[datetime, datetime, int]]]
    execution_completed_op_ids: Set[int]
    execution_seed_results: Sequence[Dict[str, Any]]
    #: 本次执行种子之外、排产起日之后仍占着本厂设备人员的已完工实际（input_execution.scan_outside_execution）；
    #: 也已并入 ``execution_resource_segments``。
    outside_occupancies: Tuple[ResourceOccupancy, ...]
    #: 范围外已完工非点事件在排产起日之后存在起止时间不成区间的报工，无法证明何时可用的设备与人员编号。
    unproven_machine_ids: FrozenSet[str]
    unproven_operator_ids: FrozenSet[str]
    execution_snapshot_op_ids: Tuple[int, ...]
    execution_snapshot_op_count: int


@dataclass(frozen=True)
class SeedPreparation:
    frozen_op_ids: Set[int]
    seed_results: List[Dict[str, Any]]
    freeze: FreezeWindowOutcome
    to_schedule: List[OpForScheduleAlgo]
    unscheduled_external_seed_by_op: Mapping[int, Tuple[datetime, datetime]]
    #: 求解器预先占住、但不出排程行的范围外实际占用（``ExecutionGuardState.outside_occupancies``）。
    outside_occupancies: Tuple[ResourceOccupancy, ...]


@dataclass(frozen=True)
class SolverResources:
    calendar_engine: CalendarEngine
    downtime_map: Dict[str, List[Tuple[datetime, datetime]]]
    resource_pool: ResourcePool
    optimizer_seed_version: int
    # The run's monotonic clock: the candidate comparison's budget runs on it (run_candidate_comparison).
    clock: Callable[[], float]


@dataclass(frozen=True)
class SolverInput:
    batches: Dict[str, Batch]
    algo_ops: List[OpForScheduleAlgo]
    to_schedule: List[OpForScheduleAlgo]
    config: ScheduleConfigSnapshot
    start: datetime
    end_date: date
    readiness_gate_enabled: bool
    seeds: SeedPreparation
    # Required standard hours of every internal operation this run schedules, taken from the run's
    # operation efforts (the one standard-work formula); the decoder reads them, never recomputes them.
    required_hours_by_op_id: Mapping[int, float]
    predecessors: Mapping[int, Sequence[int]] = field(default_factory=dict)

