from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Callable, Dict, FrozenSet, List, Mapping, Sequence, Set, Tuple

from core.algorithm_contracts.changeover_events import EMPTY_CHANGEOVER_BACKGROUND, MachineChangeoverBackground
from core.algorithm_contracts.resource_occupancy import ResourceOccupancy
from core.algorithm_contracts.resource_pool import ResourcePool
from core.algorithm_contracts.types import OpForScheduleAlgo
from core.models.batch import Batch
from core.models.schedule_config_runtime_snapshot import ScheduleConfigSnapshot
from core.services.scheduler.calendar.engine import CalendarEngine
from core.services.scheduler.execution.execution_fact_provider import ExecutionFact

from .freeze_window import FreezeWindowOutcome

if TYPE_CHECKING:
    from core.services.workbench.facts.retention import RetentionSource


@dataclass(frozen=True)
class ExecutionGuardState:
    execution_facts: Mapping[int, ExecutionFact]
    #: 历史实占按资源排好的正时段 ``(开始, 结束, 工序)``：已报工本厂工序（完工、续占、暂停）的全部历史正时长段，
    #: 加上范围外实占；候选校验与采用复核（``collect_resource_segments``）把它们当历史实占，与新安排一起查重叠。
    execution_resource_segments: Mapping[Tuple[str, str], Sequence[Tuple[datetime, datetime, int]]]
    execution_completed_op_ids: Set[int]
    execution_continuation_op_ids: Set[int]
    execution_paused_op_ids: Set[int]
    execution_seed_results: Sequence[Dict[str, Any]]
    #: 求解器预先占住、但不推进批次进度也不出排程行的历史实占：范围外已完工实际 + 暂停让机工序的历史段。
    historical_occupancies: Tuple[ResourceOccupancy, ...]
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
    #: 求解器预先占住、但不推进进度也不出排程行的历史实占（范围外实占 + 暂停工序历史段）。
    historical_occupancies: Tuple[ResourceOccupancy, ...]
    #: 种子准备为每道工序定型的保留来源（供 ``facts/retention.retention_reason`` 与 ``operation_effort`` 唯一消费）。
    retention_source_by_op_id: Mapping[int, RetentionSource]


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
    # Required standard hours of every internal operation in algo_ops, taken from the run's
    # operation efforts (the one standard-work formula); decoder and graph builder read them, never recompute.
    required_hours_by_op_id: Mapping[int, float]
    predecessors: Mapping[int, Sequence[int]] = field(default_factory=dict)
    #: 按设备分桶去重排序的已准入有效内制历史实占（含暂停截断段），仅作换型左邻背景。
    changeover_background: MachineChangeoverBackground = EMPTY_CHANGEOVER_BACKGROUND
    #: 求解前班段准入证明隔离之前的完整待排工序集合（空元组表示与 ``to_schedule`` 相同），供完整率核算。
    expected_to_schedule: Tuple[OpForScheduleAlgo, ...] = ()
    #: 求解前班段与固定后道准入证明隔离排除的结构化失败明细（``calendar_no_working_time`` / ``fixed_successor_deadline_exceeded`` 及级联 ``predecessor_excluded``）。
    pre_excluded_failures: Tuple[Dict[str, Any], ...] = ()

    @property
    def expected_operations(self) -> Sequence[OpForScheduleAlgo]:
        return self.expected_to_schedule if self.expected_to_schedule else self.to_schedule
