"""Prepare strictly scoped business input; solver resources are prepared separately."""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from datetime import date, datetime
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
    cast,
)

from core.algorithm_contracts.operation_effort import OperationEffort
from core.algorithm_contracts.types import OpForScheduleAlgo
from core.models.batch import Batch
from core.models.batch_operation import BatchOperation
from core.models.enums import OperationRequirementRole, ScheduleBasisKind, SourceType
from core.models.schedule_config_runtime_snapshot import ScheduleConfigSnapshot
from core.models.workbench_execution import ExecutionProjection
from core.models.workbench_piece_adoption import PieceAdoptionBlocked
from core.models.workbench_preflight import AdmittedRunInput, HoldWindowSpec, hold_window
from core.models.workbench_run_compute import CandidateRunInputError
from core.services.execution.ledger_reader import AdmittedExecutionProjections
from core.services.scheduler.execution.execution_ledger_adapter import operation_ledger_revision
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
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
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
from .input_execution import execution_guards
from .input_external import execution_groups, external_execution_cycles, verified_external_contexts
from .input_runtime import prepare_seed_preparation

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


def selection_piece_scope(raw_batches, operations) -> Optional[PieceAdoptionScope]:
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
    return SelectedScope(raw_batches, operations, selection_piece_scope(raw_batches, operations))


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
    predecessors: Mapping[int, Sequence[int]]
    dispositions: List[Dict[str, Any]]
    baseline_version: int
    #: 所选与上一版正式计划所涉批次中，在结案判定起点（候选是这次排产起日 00:00，试调采用是来源排产的起日 00:00）
    #: 已整批结案或已退出当前正式计划的批次；采用时退出新正式计划。
    closed_out_batch_ids: FrozenSet[str]
    #: ``operations`` 中属于 ``closed_out_batch_ids`` 的工序编号集合，供准入读模型与分件采用复核直接消费。
    closed_out_op_ids: FrozenSet[int]
    #: 上一版正式计划自身工序剔除已结案批次后的活跃正式范围；采用必须覆盖它。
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


def _stamped_solver_seeds(business: PreparedBusinessInput) -> SeedPreparation:
    """只为最终进入求解的实绩种子按需生成一次稳定修订指纹，不在预检/试调/未入选工序上提前哈希。"""
    raw_seeds = business.seeds.seed_results
    if not any(seed["seed_source"] == "execution_fact" for seed in raw_seeds):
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
        if seed["seed_source"] == "execution_fact"
        else seed
        for seed in raw_seeds
    ]
    return replace(business.seeds, seed_results=stamped)


def prepare_solver_input(business: PreparedBusinessInput) -> SolverInput:
    solver_op_ids = {op.id for op in business.algo_ops}
    active_predecessors = (
        {
            op_id: tuple(pred for pred in preds if pred in solver_op_ids)
            for op_id, preds in business.predecessors.items()
            if op_id in solver_op_ids
        }
        if business.has_piece_algo_ops
        else {}
    )
    seeds = _stamped_solver_seeds(business)
    return SolverInput(
        batches={
            batch_id: batch
            for batch_id, batch in business.batches.items()
            if batch_id not in business.closed_out_batch_ids
        },
        algo_ops=business.algo_ops,
        to_schedule=seeds.to_schedule,
        config=business.config,
        start=business.start,
        end_date=business.end_date,
        readiness_gate_enabled=business.readiness_gate_enabled,
        seeds=seeds,
        # A new-schedule internal requirement is internal_operation_effort's, so its hours are always set.
        required_hours_by_op_id={
            effort.op_id: cast(float, effort.required_standard_hours)
            for effort in business.operation_efforts
            if effort.requirement_role == OperationRequirementRole.NEW_SCHEDULE.value
            and effort.source == SourceType.INTERNAL.value
        },
        predecessors=active_predecessors,
    )


def prepare_business_input(
    conn,
    run_input: AdmittedRunInput,
    execution_projections: AdmittedExecutionProjections,
    *,
    facts: PreflightFacts,
    selection: SelectedScope,
    config_snapshot: Optional[ScheduleConfigSnapshot] = None,
    baseline: Optional[Mapping[str, Any]] = None,
    held: Any = None,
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
    validated occupancies through ``TrialValidator.evaluate_saved``.
    """
    settings, dates = run_input.settings, run_input.dates
    if preflight is None:
        preflight_rows, resolved_ready_dates = None, ready_dates
    else:
        preflight_rows, resolved_ready_dates = preflight.evaluation_rows, preflight.ready_dates_by_batch
    with candidate_read_snapshot(conn):
        batches, operations, predecessors, base_config, cfg, prev_version = (
            _prepare_scope_and_config(
                facts, settings, selection, config_snapshot, baseline, ready_dates=resolved_ready_dates
            )
        )
        projections = execution_projections.by_ref
        if admitted_official_scope is not None:
            scope = admitted_official_scope
        elif preflight is not None:
            scope = preflight.official_scope
        else:
            plan_rows = facts.latest_plan_rows(prev_version)
            resolved_closeout = (
                closeout_by_batch
                if closeout_by_batch is not None
                else closeout_scope(facts.tables["BatchOperations"], batches, plan_rows)
            )
            scope = official_scope(
                facts.tables["BatchOperations"],
                facts.operation_refs,
                plan_rows,
                projections,
                dates.start,
                prev_version=prev_version,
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
        guard, cycles, dispositions, mutable, guarded_ids, algo_ops, has_piece_algo_ops, seeds = (
            _prepare_execution_and_seeds(
                facts=facts, settings=settings, hold_spec=run_input.hold_spec, selection=selection, batches=batches,
                operations=operations, execution_projections=execution_projections, prev_version=prev_version,
                active_official=active_official, closed_out_op_ids=closed_out_op_ids, start=dates.start,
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
            has_piece_algo_ops=has_piece_algo_ops, predecessors=predecessors,
            dispositions=dispositions, baseline_version=prev_version,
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
    piece_scope = selection.piece_scope
    batches = {
        row["batch_id"]: batch_model(
            row,
            parsed_ready_date=batch_ready_date(row) if ready_dates is None else ready_dates[row["batch_id"]],
        )
        for row in selection.raw_batches
    }
    operations = [operation_model(row) for row in selection.operations]
    predecessors = (
        {work.op_id: tuple(work.predecessor_op_ids) for work in piece_scope.operations}
        if piece_scope is not None
        else {}
    )
    base_config = facts.configuration() if config_snapshot is None else config_snapshot
    cfg = candidate_config(settings, snapshot=base_config)
    prev_version = (
        max((row["version"] for row in facts.capture.table("ScheduleHistory")), default=0)
        if baseline is None
        else baseline["version"] or 0
    )
    return batches, operations, predecessors, base_config, cfg, prev_version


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
    start: datetime,
    include_outside_occupancies: bool,
    base_config: Optional[ScheduleConfigSnapshot],
    held: Any,
    preflight_rows: Optional[Sequence[Mapping[str, Any]]],
    admitted_dispositions: Any,
    readiness_end_for: Optional[Callable[[str], str]],
) -> Tuple[
    ExecutionGuardState, Mapping[int, Dict[str, Any]], List[Dict[str, Any]], List[BatchOperation], Set[int],
    List[OpForScheduleAlgo], bool, SeedPreparation,
]:
    piece_scope = selection.piece_scope
    projections = execution_projections.by_ref
    execution_guard = execution_guards(
        facts, operations, batches, execution_projections, prev_version,
        active_official_op_ids=active_official, start=start,
        include_outside_occupancies=include_outside_occupancies, piece_scope=piece_scope,
    )
    completed = execution_guard.execution_completed_op_ids
    completed_protected = set(completed) | closed_out_op_ids
    execution_seeds = execution_guard.execution_seed_results
    ext_groups = execution_groups(facts, batches, operations)
    actual_group_intervals = merged_actual_group_intervals(ext_groups, execution_seeds)
    cycles = (
        {
            row["op_id"]: row["external_execution_cycle"]
            for row in preflight_rows
            if "external_execution_cycle" in row and row["op_id"] not in completed_protected
        }
        if preflight_rows is not None
        else external_execution_cycles(ext_groups, actual_group_intervals, completed_protected)
    )
    guarded_ids = set(completed) | set(cycles)
    protected_ids = guarded_ids | closed_out_op_ids
    dispositions, mutable, releases = _resolve_dispositions(
        facts,
        settings,
        selection,
        batches,
        operations,
        projections,
        completed_protected,
        protected_ids,
        cycles,
        preflight_rows=preflight_rows,
        admitted_dispositions=admitted_dispositions,
        readiness_end_for=readiness_end_for,
    )
    algo_ops, runtime_mutable = _algorithm_scope(
        facts, batches, operations, mutable, guarded_ids, cycles, releases
    )
    has_piece_algo_ops = piece_scope is not None and any(op.piece_id is not None for op in algo_ops)
    seeds = prepare_seed_preparation(
        facts=facts,
        prev_version=prev_version,
        start_dt=start,
        operations=operations,
        mutable=runtime_mutable,
        algo_ops=algo_ops,
        completed_ids=completed,
        execution_seeds=execution_seeds,
        execution_resource_segments=execution_guard.execution_resource_segments,
        actual_group_intervals=actual_group_intervals,
        outside_occupancies=execution_guard.outside_occupancies,
        hold_window=hold_window(hold_spec, start=start, snapshot=base_config)[0] if held is None else None,
        piece_scope=piece_scope,
        held=held,
    )
    return execution_guard, cycles, dispositions, mutable, guarded_ids, algo_ops, has_piece_algo_ops, seeds


def _resolve_dispositions(
    facts: PreflightFacts,
    settings: Mapping[str, Any],
    selection: SelectedScope,
    batches: Mapping[str, Batch],
    operations: List[BatchOperation],
    projections: Mapping[str, ExecutionProjection],
    completed_protected: AbstractSet[int],
    protected_ids: Set[int],
    cycles: Mapping[int, Dict[str, Any]],
    *,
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
            completed_protected,
            preflight_rows,
            external_cycles=cycles,
        )
    return classify_rows(
        facts,
        settings,
        selection,
        batches,
        operations,
        projections,
        completed_protected,
        external_cycles=cycles,
        readiness_end_for=readiness_end_for,
    )


def _algorithm_scope(facts, batches, operations, mutable, guarded_ids, cycles, releases):
    guarded = [op for op in operations if op.id in guarded_ids]
    external_contexts = verified_external_contexts(facts.checks(), batches, mutable + guarded)
    algo_ops = build_algo_operations(mutable + guarded, external_contexts=external_contexts)
    for op in algo_ops:
        if op.id not in guarded_ids:
            # Release days are canonical ISO dates (stage_availability.arrival_day); parse them once here.
            release = releases[op.id]
            op.material_ready_date = None if release is None else datetime.fromisoformat(release)
    # Derived peers are fixed for calculation, but must still take part in the
    # original lock/freeze lookup so their inherited locks cannot be overwritten.
    runtime_mutable = mutable + [op for op in guarded if op.id in cycles]
    return algo_ops, runtime_mutable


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
    "selection_piece_scope",
]
