"""Prepare strictly scoped business input; solver resources are prepared separately."""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from datetime import date, datetime
from functools import cached_property
from typing import (
    TYPE_CHECKING,
    AbstractSet,
    Any,
    Callable,
    Dict,
    FrozenSet,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from core.algorithm_contracts.operation_effort import OperationEffort
from core.algorithm_contracts.types import OpForScheduleAlgo
from core.models.batch import Batch
from core.models.batch_operation import BatchOperation
from core.models.enums import ScheduleBasisKind, SourceType
from core.models.schedule_config_runtime_snapshot import ScheduleConfigSnapshot
from core.models.workbench_execution import ExecutionProjection
from core.models.workbench_piece_adoption import PieceAdoptionBlocked
from core.models.workbench_preflight import AdmittedRunInput, HoldWindowSpec, hold_window
from core.models.workbench_run_compute import CandidateRunInputError
from core.services.execution.ledger_reader import AdmittedExecutionProjections
from core.services.scheduler.execution.execution_ledger_adapter import operation_ledger_revision
from core.services.scheduler.run.fixed_topology import (
    RetentionFixedBounds,
    RetentionTopology,
    apply_fixed_windows,
    build_retention_fixed_bounds,
    build_retention_topology,
)
from core.services.scheduler.run.schedule_input_builder import build_algo_operations
from core.services.scheduler.run.schedule_input_contracts import (
    ExecutionGuardState,
    SeedPreparation,
    SolverInput,
)
from core.services.scheduler.run.schedule_input_seed_metadata import merged_actual_group_intervals
from core.services.workbench.facts.piece_scope import build_piece_adoption_scope
from core.services.workbench.facts.plan_closeout import (
    MERGED_CYCLE_SPLIT_CODE,
    OfficialScopeResult,
    closeout_scope,
    format_split_merged_cycle_message,
    official_scope,
)
from core.services.workbench.facts.run_input_rows import (
    admitted_classification,
    batch_model,
    batch_ready_date,
    classify_rows,
    fail,
    operation_model,
    preflight_classification,
)

from .input_config import candidate_config
from .input_effort import prepare_operation_efforts
from .input_execution import execution_guards, machine_changeover_background
from .input_external import execution_groups, external_execution_cycles, verified_external_contexts
from .input_runtime import RetainedArrangements, prepare_seed_preparation, resolve_retained_arrangements

if TYPE_CHECKING:
    from core.models.workbench_piece_adoption import PieceAdoptionScope

    from .preflight import PreparedPreflight
    from .preflight_facts import PreflightFacts

_CLASSIFY_CURRENT = object()


@dataclass(frozen=True)
class SelectedScope:
    """这次排产所选的范围，在一份事实快照里筛一次。

    ``raw_batches`` 是 ``PreflightFacts.selected`` 按所选编号返回的 Batches 行（带永久编号 ``ref``），``operations``
    是这些批次的全部 BatchOperations 行（按表内顺序），``piece_scope`` 是整份范围的分件前后关系，所选工序都没有
    分件号时为 None。排产检查交出它（``PreparedPreflight.selection``），不经排产检查的入口用 ``select_scope`` 筛出
    同一份；业务准备（``prepare_business_input``）只读它，不再筛。
    """

    raw_batches: List[Dict[str, Any]]
    operations: List[Mapping[str, Any]]
    piece_scope: Optional[PieceAdoptionScope]


def selected_rows(facts: PreflightFacts, batch_refs) -> Tuple[List[Dict[str, Any]], List[Mapping[str, Any]]]:
    """所选批次的 Batches 行与它们的全部 BatchOperations 行：排产检查与 ``select_scope`` 共用这一条筛法。"""
    raw_batches = facts.selected(batch_refs)
    batch_ids = {row["batch_id"] for row in raw_batches}
    return raw_batches, [row for row in facts.capture.business_table("BatchOperations") if row["batch_id"] in batch_ids]


def _selection_piece_scope(raw_batches, operations) -> Optional[PieceAdoptionScope]:
    """所选范围的分件前后关系，建不出来即拒绝这次排产；所选工序都没有分件号时为 None。"""
    if not any(row["piece_id"] is not None for row in operations):
        return None
    try:
        return build_piece_adoption_scope(
            operations,
            {row["batch_id"]: row["quantity"] for row in raw_batches},
        )
    except PieceAdoptionBlocked as exc:
        fail(exc.code, str(exc), batch_id=exc.batch_id)


def select_scope(facts: PreflightFacts, batch_refs) -> SelectedScope:
    """不经排产检查的入口（后台计算、候选与试调采用核对）筛出这次排产的范围。"""
    raw_batches, operations = selected_rows(facts, batch_refs)
    return SelectedScope(raw_batches, operations, _selection_piece_scope(raw_batches, operations))


@dataclass(frozen=True)
class PreparedBusinessInput:
    settings: Mapping[str, Any]
    facts: PreflightFacts
    normalized_batch_ids: List[str]
    batches: Dict[str, Batch]
    operations: List[BatchOperation]
    algo_ops: List[OpForScheduleAlgo]
    config: ScheduleConfigSnapshot
    start: datetime
    end_date: date
    readiness_gate_enabled: bool
    execution_guard: ExecutionGuardState
    execution_projections: Mapping[str, ExecutionProjection]
    seeds: SeedPreparation
    piece_scope: Optional[PieceAdoptionScope]
    has_piece_algo_ops: bool
    dispositions: List[Dict[str, Any]]
    #: ``dispositions`` 连成的真实工艺关系（普通链或分件图）：固定时窗、分件前道与底盘保留复核共用这一份。
    topology: RetentionTopology
    baseline_version: int
    #: 所选与上一版正式计划在用底盘批次中，在结案判定起点（候选是这次排产起日 00:00，试调采用是来源排产的起日 00:00）
    #: 已整批结案或已退出当前正式计划的批次；采用时退出新正式计划。
    closed_out_batch_ids: FrozenSet[str]
    #: ``operations`` 中属于 ``closed_out_batch_ids`` 的工序编号集合，供准入读模型与分件采用复核直接消费。
    closed_out_op_ids: FrozenSet[int]
    #: 上一版正式计划在用底盘的工序剔除已结案批次后的活跃正式范围；采用必须覆盖它。
    active_official_op_ids: FrozenSet[int]
    allowed_op_ids: Set[int]
    missing_internal_resource_op_ids: Set[int]
    operation_sources: Dict[int, str]
    operation_efforts: Sequence[OperationEffort]
    #: 每道所选工序采用后写入 ``Schedule.basis_kind`` 的基准类别：已完工沿用实际的是执行种子，
    #: 外协合并组按实际周期推出的未完工成员是组实际推导，其余（新排或按原计划保留）是计划行。
    basis_kind_by_op_id: Mapping[int, str]
    # Wall-clock start (time.monotonic) of the run summary's time_cost_ms, taken when this preparation is
    # complete; only build_result_summary subtracts from it, on the same clock. Not the search budget clock.
    t0: float

    @cached_property
    def fixed_bounds(self) -> RetentionFixedBounds:
        """当前种子集合一次求出的固定边界（最晚前道完工 + 最早异组固定后道身份），供复核、求解与诊断复用。"""
        return build_retention_fixed_bounds(
            self.topology,
            operations=self.operations,
            seed_results=self.seeds.seed_results,
            execution_facts=self.execution_guard.execution_facts,
        )


def _stamped_solver_seeds(business: PreparedBusinessInput) -> SeedPreparation:
    """只为最终进入求解的实绩/续占种子按需生成一次稳定修订指纹，不在预检/试调/未入选工序上提前哈希。"""
    raw_seeds = business.seeds.seed_results
    if not any(seed["seed_source"] in ("execution_fact", "wip_continuation") for seed in raw_seeds):
        return business.seeds
    execution_facts = business.execution_guard.execution_facts
    operation_refs = business.facts.operation_refs
    projections = business.execution_projections
    stamped = [
        {
            **seed,
            "state_revision": operation_ledger_revision(
                projections[operation_refs[seed["op_id"]]],
                execution_facts[seed["op_id"]],
            ),
        }
        if seed["seed_source"] in ("execution_fact", "wip_continuation")
        else seed
        for seed in raw_seeds
    ]
    return replace(business.seeds, seed_results=stamped)


def prepare_solver_input(
    business: PreparedBusinessInput,
    *,
    base_solver_input: Optional[SolverInput] = None,
) -> SolverInput:
    if base_solver_input is None:
        solver_op_ids = {op.id for op in business.algo_ops}
        predecessors = business.topology.predecessor_ids_by_op_id
        active_predecessors = (
            {op_id: tuple(p for p in predecessors[op_id] if p in solver_op_ids) for op_id in sorted(solver_op_ids)}
            if business.has_piece_algo_ops
            else {}
        )
        seeds = _stamped_solver_seeds(business)
        batches = {bid: b for bid, b in business.batches.items() if bid not in business.closed_out_batch_ids}
        background = machine_changeover_background(business.facts, business.execution_projections)
    else:
        # 策略卡基于已打过实绩修订指纹的硬底派生：直接复用硬底的活跃前序、在排批次、换型背景与已盖章实绩种子。
        active_predecessors = base_solver_input.predecessors
        seeds = business.seeds
        batches = base_solver_input.batches
        background = base_solver_input.changeover_background
    algo_ops = business.algo_ops
    if seeds.to_schedule:
        algo_ops, to_schedule = apply_fixed_windows(
            topology=business.topology,
            algo_ops=algo_ops,
            to_schedule=seeds.to_schedule,
            fixed_bounds=business.fixed_bounds,
        )
        if to_schedule is not seeds.to_schedule:
            seeds = replace(seeds, to_schedule=to_schedule)
    effort_by_op = {effort.op_id: effort for effort in business.operation_efforts}
    seed_by_op = {seed["op_id"]: seed for seed in seeds.seed_results}
    required_hours_by_op_id: Dict[int, float] = {}
    for op in algo_ops:
        if op.source != SourceType.INTERNAL.value:
            continue
        effort = effort_by_op[op.id]
        if effort.required_standard_hours is not None:
            required_hours_by_op_id[op.id] = float(effort.required_standard_hours)
        else:
            seed = seed_by_op[op.id]
            required_hours_by_op_id[op.id] = max(0.0, (seed["end_time"] - seed["start_time"]).total_seconds() / 3600.0)
    return SolverInput(
        batches=batches,
        algo_ops=algo_ops, to_schedule=seeds.to_schedule, config=business.config,
        start=business.start, end_date=business.end_date,
        readiness_gate_enabled=business.readiness_gate_enabled,
        seeds=seeds, required_hours_by_op_id=required_hours_by_op_id, predecessors=active_predecessors,
        changeover_background=background,
    )


def prepare_business_input(
    run_input: AdmittedRunInput,
    execution_projections: AdmittedExecutionProjections,
    *,
    facts: PreflightFacts,
    selection: SelectedScope,
    evaluated_at: datetime,
    config_snapshot: Optional[ScheduleConfigSnapshot] = None,
    baseline: Optional[Mapping[str, Any]] = None,
    held: Optional[RetainedArrangements] = None,
    preflight: Optional[PreparedPreflight] = None,
    admitted_dispositions: Any = _CLASSIFY_CURRENT,
    include_efforts: bool = True,
    include_outside_occupancies: bool = True,
    closeout_by_batch: Optional[Mapping[str, Sequence[int]]] = None,
    admitted_official_scope: Optional[OfficialScopeResult] = None,
    ready_dates: Optional[Mapping[str, Tuple[Optional[str], bool]]] = None,
    readiness_end_for: Optional[Callable[[str], str]] = None,
) -> PreparedBusinessInput:
    """Read-only business preparation. Caller supplies selected + last-official execution scope.

    ``run_input`` is admitted by its caller, through the submit side (``admit_preflight_input``), the stored side
    (``check_stored_input``) or a trial adoption's own construction (``trial.materials.adoption_input``); its dates
    and hold window are read from it, never parsed again. ``selection`` is its selected batches, their operations and
    piece scope in ``facts``' snapshot: the same request's preflight hands over its own (``PreparedPreflight.selection``),
    other callers take ``select_scope``. ``preflight`` is the same request's preflight for ``run_input`` (run
    admission): its task rows and batch ready dates are reused, with its official scope.
    ``admitted_official_scope`` is the official scope its caller already judged for this input (trial adoption judges
    closeout at its source run's start); without either, closeout is judged here at this input's own start date.
    ``ready_dates`` lets a caller that already parsed batch ready dates (trial adoption) reuse them without re-parsing.
    ``readiness_end_for`` is a trial adoption's day each operation's readiness is judged by, by operation ref
    (``trial.materials.trial_readiness_end``); a run without it classifies by its own settings.
    ``include_outside_occupancies`` skips candidate-level outside occupancy loading when trial adoption already
    validated occupancies through ``TrialValidator.evaluate``.
    """
    settings, dates = run_input.settings, run_input.dates
    if preflight is None:
        preflight_rows, resolved_ready_dates = None, ready_dates
    else:
        preflight_rows, resolved_ready_dates = preflight.evaluation_rows, preflight.ready_dates_by_batch
    with facts.read_snapshot():
        batches, operations, base_config, cfg, prev_version = (
            _prepare_scope_and_config(
                facts, settings, selection, config_snapshot, baseline, ready_dates=resolved_ready_dates
            )
        )
        projections = execution_projections.by_ref
        chassis = facts.active_chassis_scope(prev_version)
        if admitted_official_scope is not None:
            scope = admitted_official_scope
        elif preflight is not None:
            scope = preflight.official_scope
        else:
            resolved_closeout = (
                closeout_by_batch
                if closeout_by_batch is not None
                else closeout_scope(facts.tables["BatchOperations"], batches, chassis.batch_ids)
            )
            scope = official_scope(
                facts.tables["BatchOperations"],
                facts.operation_refs,
                chassis,
                projections,
                dates.start,
                context_verdicts=facts.context_verdicts,
                batches_by_id=facts.capture.index("Batches", "batch_id"),
                closeout_by_batch=resolved_closeout,
            )
        if scope.split_merged_cycles:
            first = scope.split_merged_cycles[0]
            raise CandidateRunInputError(
                MERGED_CYCLE_SPLIT_CODE,
                format_split_merged_cycle_message(first),
                issues=(),
            )
        closed_out, active_official = scope.closed_out_batch_ids, scope.active_official_op_ids
        if admitted_dispositions is _CLASSIFY_CURRENT and preflight is None and settings["ready_check"]:
            checks = facts.checks()
            for batch in selection.raw_batches:
                batch_id = batch["batch_id"]
                problems = checks.stage_problems(batch_id)
                if problems:
                    fail(
                        "material_stage_invalid",
                        problems[0]["message"],
                        batch_ref=batch["ref"],
                        batch_id=batch_id,
                    )
        closed_out_op_ids = frozenset(op.id for op in operations if op.batch_id in closed_out)
        pinned_batch_ids = frozenset(
            batch_id for batch_id, batch in batches.items() if batch.pinned and batch_id in chassis.batch_ids
        )
        allow_all_seeded = bool(chassis.batch_ids) and readiness_end_for is None
        guard, cycles, ext_groups, dispositions, mutable, guarded_ids, algo_ops, has_piece_algo_ops, seeds = (
            _prepare_execution_and_seeds(
                facts=facts, settings=settings, hold_spec=run_input.hold_spec, selection=selection, batches=batches,
                operations=operations, execution_projections=execution_projections, prev_version=prev_version,
                active_official=active_official, closed_out_op_ids=closed_out_op_ids,
                pinned_batch_ids=pinned_batch_ids, allow_all_seeded=allow_all_seeded,
                start=dates.start, evaluated_at=evaluated_at,
                include_outside_occupancies=include_outside_occupancies,
                base_config=base_config, held=held, preflight_rows=preflight_rows,
                admitted_dispositions=admitted_dispositions, readiness_end_for=readiness_end_for,
            )
        )
        if has_piece_algo_ops:
            cfg = replace(cfg, dispatch_mode="sgs")
        efforts = (
            prepare_operation_efforts(
                facts=facts, operations=operations, batches=batches, algo_ops=algo_ops,
                seeds=seeds, execution_facts=guard.execution_facts, projections=projections,
                closed_out_op_ids=closed_out_op_ids,
            )
            if include_efforts
            else ()
        )
        return PreparedBusinessInput(
            settings=settings, facts=facts,
            normalized_batch_ids=[row["batch_id"] for row in selection.raw_batches],
            batches=batches, operations=operations, algo_ops=algo_ops, config=cfg, start=dates.start,
            end_date=dates.end_date,
            readiness_gate_enabled=settings["ready_check"],
            execution_guard=guard, execution_projections=projections, seeds=seeds, piece_scope=selection.piece_scope,
            has_piece_algo_ops=has_piece_algo_ops, dispositions=dispositions,
            topology=build_retention_topology(dispositions, groups=ext_groups),
            baseline_version=prev_version,
            closed_out_batch_ids=closed_out, closed_out_op_ids=closed_out_op_ids,
            active_official_op_ids=active_official,
            allowed_op_ids={op.id for op in mutable} | guarded_ids,
            missing_internal_resource_op_ids=_missing_internal_resources(mutable),
            operation_sources={op.id: op.source for op in operations},
            operation_efforts=efforts,
            basis_kind_by_op_id=_basis_kinds(operations, guard.execution_completed_op_ids, cycles),
            t0=time.monotonic(),
        )


def _prepare_scope_and_config(
    facts: PreflightFacts,
    settings: Mapping[str, Any],
    selection: SelectedScope,
    config_snapshot: Optional[ScheduleConfigSnapshot],
    baseline: Optional[Mapping[str, Any]],
    *,
    ready_dates: Optional[Mapping[str, Tuple[Optional[str], bool]]],
):
    batches = {
        row["batch_id"]: batch_model(
            row,
            parsed_ready_date=batch_ready_date(row) if ready_dates is None else ready_dates[row["batch_id"]],
        )
        for row in selection.raw_batches
    }
    operations = [operation_model(row) for row in selection.operations]
    base_config = facts.configuration() if config_snapshot is None else config_snapshot
    cfg = candidate_config(settings, snapshot=base_config)
    prev_version = (
        max((row["version"] for row in facts.capture.table("ScheduleHistory")), default=0)
        if baseline is None
        else baseline["version"] or 0
    )
    return batches, operations, base_config, cfg, prev_version


def _prepare_execution_and_seeds(
    *,
    facts: PreflightFacts,
    settings: Mapping[str, Any],
    hold_spec: HoldWindowSpec,
    selection: SelectedScope,
    batches: Dict[str, Batch],
    operations: List[BatchOperation],
    execution_projections: AdmittedExecutionProjections,
    prev_version: int,
    active_official: FrozenSet[int],
    closed_out_op_ids: FrozenSet[int],
    pinned_batch_ids: FrozenSet[str],
    allow_all_seeded: bool,
    start: datetime,
    evaluated_at: datetime,
    include_outside_occupancies: bool,
    base_config: Optional[ScheduleConfigSnapshot],
    held: Optional[RetainedArrangements],
    preflight_rows: Optional[Sequence[Mapping[str, Any]]],
    admitted_dispositions: Any,
    readiness_end_for: Optional[Callable[[str], str]],
) -> Tuple[
    ExecutionGuardState, Mapping[int, Dict[str, Any]], Mapping[int, Any], List[Dict[str, Any]], List[BatchOperation],
    Set[int], List[OpForScheduleAlgo], bool, SeedPreparation,
]:
    piece_scope = selection.piece_scope
    projections = execution_projections.by_ref
    retained = resolve_retained_arrangements(
        held, facts=facts, prev_version=prev_version, start_dt=start, operations=operations,
        execution_projections=projections, closed_out_op_ids=closed_out_op_ids,
        pinned_batch_ids=pinned_batch_ids,
        hold_window=hold_window(hold_spec, start=start, snapshot=base_config)[0] if held is None else None,
    )
    execution_guard = execution_guards(
        facts, operations, batches, execution_projections, prev_version,
        active_official_op_ids=active_official, start=start, evaluated_at=evaluated_at,
        include_outside_occupancies=include_outside_occupancies,
        retained_seeds=retained.seed_results, piece_scope=piece_scope,
    )
    completed = execution_guard.execution_completed_op_ids
    continuations = execution_guard.execution_continuation_op_ids
    paused = execution_guard.execution_paused_op_ids
    execution_protected = set(completed) | set(continuations) | closed_out_op_ids
    execution_seeds = execution_guard.execution_seed_results
    ext_groups = execution_groups(facts, operations)
    actual_group_intervals = merged_actual_group_intervals(ext_groups, execution_seeds)
    cycles = (
        {
            row["op_id"]: row["external_execution_cycle"]
            for row in preflight_rows
            if "external_execution_cycle" in row and row["op_id"] not in execution_protected
        }
        if preflight_rows is not None
        else external_execution_cycles(ext_groups, actual_group_intervals, execution_protected)
    )
    guarded_ids = set(completed) | set(continuations) | set(cycles)
    protected_ids = guarded_ids | closed_out_op_ids
    dispositions, mutable, releases, execution_releases = _resolve_dispositions(
        facts,
        settings,
        selection,
        batches,
        operations,
        projections,
        execution_protected,
        protected_ids,
        cycles,
        continuation_ids=continuations,
        paused_ids=paused,
        execution_facts=execution_guard.execution_facts,
        closed_out_op_ids=closed_out_op_ids,
        allow_all_seeded=allow_all_seeded,
        preflight_rows=preflight_rows,
        admitted_dispositions=admitted_dispositions,
        readiness_end_for=readiness_end_for,
    )
    algo_ops = _algorithm_scope(
        facts, batches, operations, mutable, guarded_ids, releases, execution_releases
    )
    has_piece_algo_ops = piece_scope is not None and any(op.piece_id is not None for op in algo_ops)
    seeds = prepare_seed_preparation(
        facts=facts, operations=operations, algo_ops=algo_ops,
        completed_ids=completed, continuation_ids=continuations,
        execution_seeds=execution_seeds, execution_facts=execution_guard.execution_facts,
        execution_resource_segments=execution_guard.execution_resource_segments,
        actual_group_intervals=actual_group_intervals,
        historical_occupancies=execution_guard.historical_occupancies,
        allow_all_seeded=allow_all_seeded, piece_scope=piece_scope, retained=retained,
    )
    return execution_guard, cycles, ext_groups, dispositions, mutable, guarded_ids, algo_ops, has_piece_algo_ops, seeds


def _resolve_dispositions(
    facts: PreflightFacts,
    settings: Mapping[str, Any],
    selection: SelectedScope,
    batches: Mapping[str, Batch],
    operations: List[BatchOperation],
    projections: Mapping[str, ExecutionProjection],
    execution_protected: AbstractSet[int],
    protected_ids: Set[int],
    cycles: Mapping[int, Dict[str, Any]],
    *,
    continuation_ids: AbstractSet[int],
    paused_ids: AbstractSet[int],
    execution_facts: Mapping[int, Any],
    closed_out_op_ids: AbstractSet[int],
    allow_all_seeded: bool,
    preflight_rows: Optional[Sequence[Mapping[str, Any]]],
    admitted_dispositions: Any,
    readiness_end_for: Optional[Callable[[str], str]],
):
    if admitted_dispositions is not _CLASSIFY_CURRENT:
        return admitted_classification(operations, admitted_dispositions, protected_ids)
    if preflight_rows is not None:
        return preflight_classification(
            operations,
            projections,
            execution_protected,
            preflight_rows,
            external_cycles=cycles,
            continuation_ids=continuation_ids,
            paused_ids=paused_ids,
            execution_facts=execution_facts,
            closed_out_op_ids=closed_out_op_ids,
            allow_all_seeded=allow_all_seeded,
        )
    return classify_rows(
        facts,
        settings,
        selection,
        batches,
        operations,
        projections,
        execution_protected,
        external_cycles=cycles,
        continuation_ids=continuation_ids,
        paused_ids=paused_ids,
        execution_facts=execution_facts,
        closed_out_op_ids=closed_out_op_ids,
        allow_all_seeded=allow_all_seeded,
        readiness_end_for=readiness_end_for,
    )


def _algorithm_scope(
    facts, batches, operations, mutable, guarded_ids, releases, execution_releases
):
    guarded = [op for op in operations if op.id in guarded_ids]
    external_contexts = verified_external_contexts(facts.checks(), batches, mutable + guarded)
    algo_ops = build_algo_operations(mutable + guarded, external_contexts=external_contexts)
    for op in algo_ops:
        if op.id not in guarded_ids:
            # Release days are canonical ISO dates (stage_availability.arrival_day); parse them once here.
            release = releases[op.id]
            op.material_ready_date = None if release is None else datetime.fromisoformat(release)
            exec_release = execution_releases[op.id]
            op.execution_release_at = None if exec_release is None else datetime.fromisoformat(exec_release)
    return algo_ops


def _basis_kinds(operations, completed, cycles) -> Dict[int, str]:
    return {
        op.id: (
            ScheduleBasisKind.EXECUTION_SEED.value if op.id in completed
            else ScheduleBasisKind.GROUP_ACTUAL_DERIVED.value if op.id in cycles
            else ScheduleBasisKind.PLANNED.value
        )
        for op in operations
    }


def _missing_internal_resources(operations):
    return {op.id for op in operations if op.source == "internal" and (op.machine_id is None or op.operator_id is None)}


__all__ = [
    "PreparedBusinessInput",
    "SelectedScope",
    "prepare_business_input",
    "prepare_solver_input",
    "select_scope",
    "selected_rows",
]
