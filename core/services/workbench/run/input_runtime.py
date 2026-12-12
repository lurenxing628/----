"""Reuse runtime resource/freeze builders without accepting their degraded path."""

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from functools import cached_property, partial
from time import monotonic
from typing import AbstractSet, Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple, cast

from core.algorithm_contracts.material_release import (
    FIXED_SUCCESSOR_DEADLINE_EXCEEDED,
    released_start,
    window_deadline_label,
)
from core.models.batch import RUSH_BATCH_PRIORITIES
from core.models.scheduler_public_errors import CALENDAR_NO_WORKING_TIME, build_supernode_topology
from core.models.workbench_execution import ExecutionProjection
from core.services.capacity.plan_calendar_limits import MAX_CALENDAR_DATES
from core.services.scheduler.calendar.engine import (
    PRIORITY_NORMAL_BIT,
    PRIORITY_URGENT_BIT,
    advance_effective_hours_bounded,
)
from core.services.scheduler.resource_pool_builder import (
    CapturedResourceFacts,
    build_resource_pool,
    extend_downtime_map_for_resource_pool,
    load_machine_downtimes,
)
from core.services.scheduler.run.baseline_retention_seeds import (
    BATCH_PINNED_SEED_SOURCE,
    build_pinned_batch_seeds,
)
from core.services.scheduler.run.freeze_window import (
    DISABLED_BY_CONFIG,
    NOT_HELD,
    FreezeWindowOutcome,
    build_freeze_window_seed,
)
from core.services.scheduler.run.schedule_input_contracts import SeedPreparation, SolverInput, SolverResources
from core.services.scheduler.run.schedule_input_runtime_support import prepare_runtime_seeds
from core.services.workbench.facts.archived_calendar import DowntimeIndexes
from core.services.workbench.facts.retention import RetentionSource
from core.services.workbench.facts.run_input_rows import fail
from core.shared.local_datetime import row_interval

from .input_execution import (
    AUTO_ASSIGN_MISSING_MACHINE_POOL,
    AUTO_ASSIGN_NO_OPERATOR_COMBINATION,
    OUTSIDE_OCCUPANCY_EXHAUSTED,
    UNPROVEN_RESOURCE_MESSAGE,
    ProvenAutoPairChecker,
)
from .input_piece import validate_piece_seed_precedence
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


class RuntimeResourceInputs:
    """One capture's stored runtime resource rows, each view prepared on its first use and shared by every reader of
    the capture (all strategy cards and the piece proof of one run): the solver's ``downtimes``, and ``downtime_index``
    for each check of a planned machine span (``archived_calendar.planned_machine_span``). Nothing reads
    ``MachineDowntimes`` before a reader asks for one of the two downtime views; the solver's resource facts are the
    capture's own (``ProductionFactsCapture.resource_facts``)."""

    def __init__(self, capture):
        self._capture = capture

    @cached_property
    def downtime_index(self) -> DowntimeIndexes:
        return DowntimeIndexes(self._capture.table("MachineDowntimes"))

    @cached_property
    def downtimes(self) -> Dict[str, List[Tuple[datetime, datetime]]]:
        """Each machine's active downtime sorted by start, the solver's input (``load_machine_downtimes``)."""
        downtimes: Dict[str, List[Tuple[datetime, datetime]]] = {}
        for machine_id, rows in self.downtime_index.rows_by_machine.items():
            # 已取消的不是停机。
            intervals = sorted((row_interval(row) for row in rows if row["status"] == "active"), key=lambda item: item[0])
            if intervals:
                downtimes[machine_id] = intervals
        return downtimes


@dataclass(frozen=True)
class RetainedArrangements:
    """一次排产检查/业务准备从在用底盘物化的保留安排：钉死批次种子 + 不重排时段冻结结果（无重叠，钉死优先）。"""

    pinned_op_ids: FrozenSet[int] = frozenset()
    pinned_seed_results: Tuple[Dict[str, Any], ...] = ()
    freeze: FreezeWindowOutcome = NOT_HELD
    seed_results: Tuple[Dict[str, Any], ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.pinned_seed_results:
            merged = self.freeze.seed_results
        elif not self.freeze.seed_results:
            merged = self.pinned_seed_results
        else:
            merged = tuple(
                sorted(
                    (*self.pinned_seed_results, *self.freeze.seed_results),
                    key=lambda row: (row["start_time"], row["op_id"]),
                )
            )
        object.__setattr__(self, "seed_results", merged)

    @property
    def retained_op_ids(self) -> FrozenSet[int]:
        return self.pinned_op_ids | self.freeze.frozen_op_ids


def retained_from_plan_rows(
    *,
    operations: Sequence[Any],
    operation_refs: Mapping[int, str],
    execution_projections: Mapping[str, ExecutionProjection],
    closed_out_op_ids: AbstractSet[int],
    pinned_batch_ids: FrozenSet[str],
    pin_rows_by_op_id: Mapping[int, Mapping[str, Any]],
    window_rows_by_op_id: Optional[Mapping[int, Mapping[str, Any]]],
    start_dt: datetime,
    hold_window: Optional[Tuple[datetime, datetime]],
) -> RetainedArrangements:
    """从给定的钉死行映射与不重排时段行映射物化保留安排：先扣减已结案与已报工（由执行处置接管）成员，
    再认钉死批次优先、其余未钉死批次按不重排时段筛选前缀。``hold_window`` 为 ``None`` 时窗口为
    ``DISABLED_BY_CONFIG``；启用窗口但 ``window_rows_by_op_id`` 为 ``None`` 表示无可用基准版本（``NOT_HELD``）。"""
    if not pinned_batch_ids:
        if hold_window is None:
            return RetainedArrangements(freeze=DISABLED_BY_CONFIG)
        if window_rows_by_op_id is None:
            return RetainedArrangements(freeze=NOT_HELD)
    # 调用方交来的都是同一捕获里的活工序，永久身份直接按主键索引；一趟划分为钉死与未钉死分区。
    pinned_ops: List[Any] = []
    unpinned_ops: List[Any] = []
    for op in operations:
        if op.id in closed_out_op_ids or execution_projections[operation_refs[op.id]].reports:
            continue
        if op.batch_id in pinned_batch_ids:
            pinned_ops.append(op)
        else:
            unpinned_ops.append(op)
    if pinned_ops:
        pinned_op_ids, pinned_seeds = build_pinned_batch_seeds(
            pinned_ops,
            pinned_batch_ids=pinned_batch_ids,
            plan_rows=pin_rows_by_op_id,
        )
    else:
        pinned_op_ids, pinned_seeds = frozenset(), []
    if hold_window is None:
        freeze = DISABLED_BY_CONFIG
    elif window_rows_by_op_id is None:
        freeze = NOT_HELD
    else:
        freeze = build_freeze_window_seed(
            start_dt=start_dt,
            reschedulable_operations=unpinned_ops,
            plan_rows=window_rows_by_op_id,
            hold_window=hold_window,
        )
    return RetainedArrangements(
        pinned_op_ids=pinned_op_ids,
        pinned_seed_results=tuple(pinned_seeds),
        freeze=freeze,
    )


def retained_arrangements(
    *,
    facts,
    prev_version: int,
    start_dt: datetime,
    operations: Sequence[Any],
    execution_projections: Mapping[str, ExecutionProjection],
    closed_out_op_ids: AbstractSet[int],
    pinned_batch_ids: FrozenSet[str],
    hold_window,
) -> RetainedArrangements:
    """从存活底盘原行先选出必须保留的原预约集合：先扣减已结案与已报工（由执行处置接管）成员，再认钉死批次优先、
    其余未钉死批次按不重排时段筛选前缀；齐套、停机、资源与前后道在选中后逐一复核。"""
    if prev_version <= 0:
        return RetainedArrangements(freeze=DISABLED_BY_CONFIG if hold_window is None else NOT_HELD)
    if not pinned_batch_ids and hold_window is None:
        return RetainedArrangements(freeze=DISABLED_BY_CONFIG)
    plan_rows = facts.active_chassis_scope(prev_version).plan_rows
    return retained_from_plan_rows(
        operations=operations,
        operation_refs=facts.operation_refs,
        execution_projections=execution_projections,
        closed_out_op_ids=closed_out_op_ids,
        pinned_batch_ids=pinned_batch_ids,
        pin_rows_by_op_id=plan_rows,
        window_rows_by_op_id=None if hold_window is None else plan_rows,
        start_dt=start_dt,
        hold_window=hold_window,
    )


def runtime_resource_inputs(facts) -> RuntimeResourceInputs:
    """The one ``RuntimeResourceInputs`` of ``facts``' production capture."""
    capture = facts.capture
    if capture.runtime_resources is None:
        capture.runtime_resources = RuntimeResourceInputs(capture)
    return capture.runtime_resources


def resolve_retained_arrangements(
    held: Optional[RetainedArrangements],
    *,
    facts,
    prev_version: int,
    start_dt: datetime,
    operations: Sequence[Any],
    execution_projections: Mapping[str, ExecutionProjection],
    closed_out_op_ids: AbstractSet[int],
    pinned_batch_ids: FrozenSet[str],
    hold_window,
) -> RetainedArrangements:
    """复用上游已物化的保留安排，或在无预检交接时统一从存活底盘物化一次。"""
    if held is None:
        return retained_arrangements(
            facts=facts,
            prev_version=prev_version,
            start_dt=start_dt,
            operations=operations,
            execution_projections=execution_projections,
            closed_out_op_ids=closed_out_op_ids,
            pinned_batch_ids=pinned_batch_ids,
            hold_window=hold_window,
        )
    return held


def prepare_seed_preparation(
    *,
    facts,
    operations,
    algo_ops,
    completed_ids,
    continuation_ids,
    execution_seeds,
    execution_facts,
    execution_resource_segments,
    actual_group_intervals,
    historical_occupancies,
    allow_all_seeded: bool,
    piece_scope,
    retained: RetainedArrangements,
) -> SeedPreparation:
    seed_validator = partial(validate_piece_seed_precedence, scope=piece_scope) if piece_scope is not None else None
    resources = facts.capture.resource_facts()
    execution_fixed = completed_ids | continuation_ids
    algo_op_ids = {op.id for op in algo_ops}
    missing_from_algo = (retained.retained_op_ids - execution_fixed) - algo_op_ids
    if missing_from_algo:
        missing_op_id = min(missing_from_algo)
        if missing_op_id in retained.pinned_op_ids:
            fail(
                "locked_operation_excluded",
                "已钉死批次的保留原安排按当前条件无法进入排产，排产没有开始。请核对该批次齐套、物料和资料，或先解除钉死。",
                op_id=missing_op_id,
            )
        fail(
            "locked_operation_excluded",
            "不重排时段保留的原安排按当前条件无法进入排产，排产没有开始。请核对齐套、物料和资料，或到排产检查把不重排时段改短或不设。",
            op_id=missing_op_id,
        )
    retained_seeds = [seed for seed in retained.seed_results if seed["op_id"] not in execution_fixed]
    held_conflicts = find_held_occupancy_conflicts(retained_seeds, execution_resource_segments)
    if held_conflicts:
        conflict = held_conflicts[min(held_conflicts)]
        conflict_seed = next(seed for seed in retained_seeds if seed["op_id"] == conflict.op_id)
        resource_label = (
            f"设备 {conflict.resource_id}"
            if conflict.resource_kind == "machine_id"
            else f"人员 {conflict.resource_id}"
        )
        actual_span = f"{conflict.other_start.isoformat(sep=' ')} 至 {conflict.other_end.isoformat(sep=' ')}"
        if conflict_seed["seed_source"] == BATCH_PINNED_SEED_SOURCE:
            fail(
                "locked_execution_resource_overlap",
                f"钉死批次保留的原安排与{resource_label}在 {actual_span} 的实际生产占用重叠，"
                "排出的方案不能采用。请核对现场记录，或先解除该批次钉死。",
                op_id=conflict.op_id,
            )
        fail(
            "locked_execution_resource_overlap",
            f"不重排时段保留的原安排与{resource_label}在 {actual_span} 的实际生产占用重叠，"
            "排出的方案不能采用。请核对现场记录，或到排产检查把不重排时段改短或不设。",
            op_id=conflict.op_id,
        )
    execution_topology_starts = {
        op_id: fact.first_actual_start
        for op_id, fact in execution_facts.items()
        if fact.first_actual_start is not None
    }
    frozen, seeds, to_schedule, external_intervals = prepare_runtime_seeds(
        operations=operations, algo_ops=algo_ops,
        frozen_op_ids=retained.retained_op_ids, freeze_seed_results=retained.seed_results,
        execution_completed_op_ids=completed_ids,
        execution_continuation_op_ids=continuation_ids,
        execution_seed_results=execution_seeds,
        actual_group_intervals=actual_group_intervals,
        raise_schedule_empty_result_fn=lambda message, *, reason: fail(reason, message),
        validate_completed_seed_constraints_fn=seed_validator,
        validate_fixed_operator_qualifications_fn=resources.validate_fixed,
        allow_all_seeded=allow_all_seeded or bool(retained.retained_op_ids),
        execution_topology_starts=execution_topology_starts,
    )
    retention_source_by_op_id = {
        op.id: (
            RetentionSource.WIP_CONTINUATION
            if op.id in continuation_ids
            else RetentionSource.BATCH_PINNED
            if op.id in retained.pinned_op_ids
            else RetentionSource.HOLD_WINDOW
            if op.id in retained.freeze.frozen_op_ids
            else RetentionSource.NONE
        )
        for op in operations
    }
    return SeedPreparation(
        frozen_op_ids=frozen,
        seed_results=seeds,
        freeze=retained.freeze,
        to_schedule=to_schedule,
        unscheduled_external_seed_by_op=external_intervals,
        historical_occupancies=historical_occupancies,
        retention_source_by_op_id=retention_source_by_op_id,
    )


def seed_uses_unproven_resource(
    seed: Mapping[str, Any],
    *,
    completed: AbstractSet[int],
    unproven_machines: AbstractSet[str],
    unproven_operators: AbstractSet[str],
) -> bool:
    """判断单条固定种子是否占用可用时刻不明的本厂资源（已完工实绩豁免，零时长计划点仍须证明）。"""
    return (
        seed["source"] == "internal"
        and seed["op_id"] not in completed
        and (seed["machine_id"] in unproven_machines or seed["operator_id"] in unproven_operators)
    )


def prepare_solver_resources(business, solver_input) -> SolverResources:
    runtime = runtime_resource_inputs(business.facts)
    resources = business.facts.capture.resource_facts()
    unproven_machines = business.execution_guard.unproven_machine_ids
    unproven_operators = business.execution_guard.unproven_operator_ids
    required_op_type_ids = (
        frozenset(
            op.op_type_id
            for op in solver_input.to_schedule
            if op.source == "internal" and (op.machine_id is None or op.operator_id is None)
        )
        if business.config.auto_assign_enabled
        else frozenset()
    )
    pair_checker = (
        ProvenAutoPairChecker(resources, required_op_type_ids=required_op_type_ids)
        if required_op_type_ids
        else None
    )
    if unproven_machines or unproven_operators or pair_checker is not None:
        completed = business.execution_guard.execution_completed_op_ids
        for op in solver_input.to_schedule:
            if op.source != "internal":
                continue
            if op.machine_id in unproven_machines or op.operator_id in unproven_operators:
                fail("execution_resource_interval_unknown", UNPROVEN_RESOURCE_MESSAGE, op_id=op.id)
            if pair_checker is not None and (op.machine_id is None or op.operator_id is None):
                diag = pair_checker.diagnose(
                    op.op_type_id,
                    machine_id=op.machine_id,
                    operator_id=op.operator_id,
                    excluded_machines=unproven_machines,
                    excluded_operators=unproven_operators,
                )
                if diag == OUTSIDE_OCCUPANCY_EXHAUSTED:
                    fail("execution_resource_interval_unknown", UNPROVEN_RESOURCE_MESSAGE, op_id=op.id)
                if diag == AUTO_ASSIGN_MISSING_MACHINE_POOL:
                    fail(
                        AUTO_ASSIGN_MISSING_MACHINE_POOL,
                        f"工种「{op.op_type_name}」在系统中没有已启用的可用设备，自动分配无法排入。请到基础资料 → 设备维护。",
                        op_id=op.id,
                    )
                if diag == AUTO_ASSIGN_NO_OPERATOR_COMBINATION:
                    fail(
                        AUTO_ASSIGN_NO_OPERATOR_COMBINATION,
                        f"工种「{op.op_type_name}」没有具备资格且获授权的在岗设备人员组合，自动分配无法排入。请到基础资料 → 人员维护。",
                        op_id=op.id,
                    )
        if unproven_machines or unproven_operators:
            for seed in business.seeds.seed_results:
                if seed_uses_unproven_resource(
                    seed,
                    completed=completed,
                    unproven_machines=unproven_machines,
                    unproven_operators=unproven_operators,
                ):
                    fail("execution_resource_interval_unknown", UNPROVEN_RESOURCE_MESSAGE, op_id=seed["op_id"])
    resource_facts = (
        _ScopedResourceFacts(resources, unproven_machines, unproven_operators)
        if unproven_machines or unproven_operators
        else resources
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


def _calendar_failure_detail(op: Any, *, code: str, failed_op_code: Optional[str] = None) -> Dict[str, Any]:
    detail: Dict[str, Any] = {
        "code": code,
        "batch_id": op.batch_id,
        "op_id": op.id,
        "op_code": op.op_code,
        "seq": op.seq,
        "source": op.source,
    }
    if failed_op_code is not None:
        detail["failed_op_code"] = failed_op_code
    return detail


def _fixed_successor_failure_detail(
    op: Any,
    *,
    finish_by: datetime,
    estimated_end: Optional[datetime] = None,
    ext_group_id: Optional[str] = None,
) -> Dict[str, Any]:
    detail = _calendar_failure_detail(op, code=FIXED_SUCCESSOR_DEADLINE_EXCEEDED)
    detail["deadline"] = window_deadline_label(
        FIXED_SUCCESSOR_DEADLINE_EXCEEDED,
        end_dt_exclusive=None,
        finish_by=finish_by,
    )
    if estimated_end is not None:
        detail["estimated_end_time"] = estimated_end.strftime("%Y-%m-%d %H:%M")
    if ext_group_id is not None:
        detail["ext_merge_mode"] = "merged"
        detail["ext_group_id"] = ext_group_id
    return detail


def prove_solver_calendar_reachability(
    business: Any,
    solver_input: SolverInput,
    resources: SolverResources,
) -> Tuple[SolverInput, SolverResources]:
    """求解前人员/人机对班段与固定后道可达性准入证明：按工艺超节点拓扑序与 ``MAX_CALENDAR_DATES`` 视界统一核验。

    - 固定人员自制工序：在视界内无可用班段或所需轮班档已停用时隔离记录 ``CALENDAR_NO_WORKING_TIME``，
      真实工作班段证明越过 ``fixed_finish_by`` 时隔离记录 ``FIXED_SUCCESSOR_DEADLINE_EXCEEDED``，并向必经后序传播 ``predecessor_excluded``；
    - 自动派工自制工序：有健康人员时仅剔除 ``calendar_exhausted`` 人员（保留固定截止竞争项交原生求解器判定）；
      全部候选均失败时只要任一候选触发 ``deadline_exceeded`` 即归因 ``FIXED_SUCCESSOR_DEADLINE_EXCEEDED``，全耗尽才记 ``CALENDAR_NO_WORKING_TIME``；
    - 单道外协与可移动合并外协组：按整组最紧 ``fixed_finish_by`` 核验最早完工，超界则隔离记录 ``FIXED_SUCCESSOR_DEADLINE_EXCEEDED`` 并向后序传播。
    """
    if not solver_input.to_schedule:
        return solver_input, resources

    active_op_ids = {op.id for op in solver_input.algo_ops}
    active_rows = [row for row in business.dispositions if row["op_id"] in active_op_ids]
    to_schedule_by_id = {op.id: op for op in solver_input.to_schedule}
    seed_finish_by_op = {seed["op_id"]: seed["end_time"] for seed in solver_input.seeds.seed_results}
    group_by_op_id = business.topology.group_by_op_id
    movable_groups = {
        op.id: group_by_op_id[op.id]
        for op in solver_input.to_schedule
        if op.source == "external" and op.id in group_by_op_id
    }
    topo = build_supernode_topology(active_rows, movable_group_by_op_id=movable_groups)

    calendar = resources.calendar_engine
    max_probe_day = solver_input.start.date() + timedelta(days=MAX_CALENDAR_DATES - 1)
    probe_cache: Dict[
        Tuple[str, int, float, datetime, Optional[datetime]],
        Tuple[Optional[datetime], Optional[str]],
    ] = {}

    def _probe_operator(
        oid: str,
        priority_bit: int,
        req_hours: float,
        lower: datetime,
        finish_by: Optional[datetime],
    ) -> Tuple[Optional[datetime], Optional[str]]:
        key = (oid, priority_bit, req_hours, lower, finish_by)
        if key not in probe_cache:
            _slot_start, slot_end, stop_reason = advance_effective_hours_bounded(
                lower,
                req_hours,
                priority_bit=priority_bit,
                calendar=calendar,
                operator_id=oid,
                max_day=max_probe_day,
                finish_by=finish_by,
            )
            probe_cache[key] = (slot_end, stop_reason)
        return probe_cache[key]

    def _op_lower_bound(op: Any, outside_preds: Sequence[str], earliest_finish: Mapping[str, datetime]) -> datetime:
        lower = released_start(op, solver_input.start)
        if solver_input.readiness_gate_enabled:
            ready_day = solver_input.batches[op.batch_id].ready_date
            if ready_day is not None:
                ready_dt = datetime.fromisoformat(ready_day)
                if ready_dt > lower:
                    lower = ready_dt
        for pred_ref in outside_preds:
            pred_end = earliest_finish.get(pred_ref)
            if pred_end is not None and pred_end > lower:
                lower = pred_end
        return lower

    pool = resources.resource_pool
    earliest_finish: Dict[str, datetime] = {}
    excluded_root_by_ref: Dict[str, str] = {}
    excluded_op_ids: Set[int] = set()
    new_failures: List[Dict[str, Any]] = []
    excluded_ops_by_op_id: Dict[int, FrozenSet[str]] = {}

    for key in topo.topo_nodes:
        members = topo.node_members[key]
        outside_preds = topo.outside_preds_by_node[key]
        failed_pred_code = next(
            (excluded_root_by_ref[pred_ref] for pred_ref in outside_preds if pred_ref in excluded_root_by_ref),
            None,
        )

        if key[0] == "group":
            if failed_pred_code is not None:
                for member in members:
                    op_id = member["op_id"]
                    op_ref = member["operation_ref"]
                    excluded_root_by_ref[op_ref] = failed_pred_code
                    op = to_schedule_by_id[op_id]
                    excluded_op_ids.add(op_id)
                    new_failures.append(
                        _calendar_failure_detail(op, code="predecessor_excluded", failed_op_code=failed_pred_code)
                    )
                continue
            member_ops = [to_schedule_by_id[m["op_id"]] for m in members]
            lower = max(_op_lower_bound(op, outside_preds, earliest_finish) for op in member_ops)
            ext_days = float(cast(float, member_ops[0].ext_group_total_days))
            finish_dt = lower + timedelta(days=ext_days)
            group_finish_by = min(
                (m.fixed_finish_by for m in member_ops if m.fixed_finish_by is not None),
                default=None,
            )
            if group_finish_by is not None and finish_dt > group_finish_by:
                group_id = member_ops[0].ext_group_id
                for member, op in zip(members, member_ops):
                    op_ref = member["operation_ref"]
                    excluded_root_by_ref[op_ref] = op.op_code
                    excluded_op_ids.add(op.id)
                    new_failures.append(
                        _fixed_successor_failure_detail(
                            op,
                            finish_by=group_finish_by,
                            estimated_end=finish_dt,
                            ext_group_id=group_id,
                        )
                    )
                continue
            for member in members:
                earliest_finish[member["operation_ref"]] = finish_dt
            continue

        row = members[0]
        op_id = row["op_id"]
        op_ref = row["operation_ref"]
        seed_end = seed_finish_by_op.get(op_id)
        if seed_end is not None:
            earliest_finish[op_ref] = seed_end
            continue
        op = to_schedule_by_id[op_id]
        if failed_pred_code is not None:
            excluded_root_by_ref[op_ref] = failed_pred_code
            excluded_op_ids.add(op_id)
            new_failures.append(
                _calendar_failure_detail(op, code="predecessor_excluded", failed_op_code=failed_pred_code)
            )
            continue

        lower = _op_lower_bound(op, outside_preds, earliest_finish)
        if op.source != "internal":
            finish_dt = lower + timedelta(days=float(cast(float, op.ext_days)))
            if op.fixed_finish_by is not None and finish_dt > op.fixed_finish_by:
                excluded_root_by_ref[op_ref] = op.op_code
                excluded_op_ids.add(op_id)
                new_failures.append(
                    _fixed_successor_failure_detail(
                        op,
                        finish_by=op.fixed_finish_by,
                        estimated_end=finish_dt,
                    )
                )
                continue
            earliest_finish[op_ref] = finish_dt
            continue

        batch = solver_input.batches[op.batch_id]
        req_hours = solver_input.required_hours_by_op_id[op_id]
        priority_bit = PRIORITY_URGENT_BIT if batch.priority in RUSH_BATCH_PRIORITIES else PRIORITY_NORMAL_BIT
        if op.operator_id is not None:
            slot_end, stop_reason = _probe_operator(
                op.operator_id, priority_bit, req_hours, lower, op.fixed_finish_by
            )
            if stop_reason is None:
                assert slot_end is not None
                earliest_finish[op_ref] = slot_end
            elif stop_reason == "deadline_exceeded":
                assert op.fixed_finish_by is not None
                excluded_root_by_ref[op_ref] = op.op_code
                excluded_op_ids.add(op_id)
                new_failures.append(
                    _fixed_successor_failure_detail(
                        op,
                        finish_by=op.fixed_finish_by,
                        estimated_end=slot_end,
                    )
                )
            else:
                excluded_root_by_ref[op_ref] = op.op_code
                excluded_op_ids.add(op_id)
                new_failures.append(_calendar_failure_detail(op, code=CALENDAR_NO_WORKING_TIME))
            continue

        if not pool.enabled:
            continue
        cand_machines = pool.static_machine_candidates(op.machine_id, None, op.op_type_id)
        candidate_ops = tuple(
            dict.fromkeys(
                oid
                for mid in cand_machines
                for oid in pool.qualified_operators_for_machine(mid, op.op_type_id)
            )
        )
        exhausted_ops: List[str] = []
        best_finish: Optional[datetime] = None
        best_deadline_end: Optional[datetime] = None
        saw_deadline = False
        for oid in candidate_ops:
            slot_end, stop_reason = _probe_operator(oid, priority_bit, req_hours, lower, op.fixed_finish_by)
            if stop_reason is None:
                assert slot_end is not None
                if best_finish is None or slot_end < best_finish:
                    best_finish = slot_end
            elif stop_reason == "deadline_exceeded":
                saw_deadline = True
                if slot_end is not None and (best_deadline_end is None or slot_end < best_deadline_end):
                    best_deadline_end = slot_end
            else:
                exhausted_ops.append(oid)
        if best_finish is None:
            excluded_root_by_ref[op_ref] = op.op_code
            excluded_op_ids.add(op_id)
            if saw_deadline:
                assert op.fixed_finish_by is not None
                new_failures.append(
                    _fixed_successor_failure_detail(
                        op,
                        finish_by=op.fixed_finish_by,
                        estimated_end=best_deadline_end,
                    )
                )
            else:
                new_failures.append(_calendar_failure_detail(op, code=CALENDAR_NO_WORKING_TIME))
        else:
            earliest_finish[op_ref] = best_finish
            if exhausted_ops:
                excluded_ops_by_op_id[op_id] = frozenset(exhausted_ops)

    proven_resources = (
        replace(resources, resource_pool=pool.with_excluded_operators_by_op_id(excluded_ops_by_op_id))
        if excluded_ops_by_op_id
        else resources
    )
    if not excluded_op_ids:
        return solver_input, proven_resources

    proven_to_schedule = [op for op in solver_input.to_schedule if op.id not in excluded_op_ids]
    proven_algo_ops = [op for op in solver_input.algo_ops if op.id not in excluded_op_ids]
    proven_predecessors = (
        {
            oid: tuple(pred for pred in preds if pred not in excluded_op_ids)
            for oid, preds in solver_input.predecessors.items()
            if oid not in excluded_op_ids
        }
        if solver_input.predecessors
        else {}
    )
    proven_seeds = replace(solver_input.seeds, to_schedule=proven_to_schedule)
    base_expected = tuple(solver_input.expected_operations)
    proven_input = replace(
        solver_input,
        algo_ops=proven_algo_ops,
        to_schedule=proven_to_schedule,
        seeds=proven_seeds,
        predecessors=proven_predecessors,
        expected_to_schedule=base_expected,
        pre_excluded_failures=(*solver_input.pre_excluded_failures, *new_failures),
    )
    return proven_input, proven_resources
