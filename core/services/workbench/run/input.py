"""Prepare strictly scoped business input and the hard-floor facts its solve request encodes."""

from __future__ import annotations

from dataclasses import dataclass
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

from core.models.batch import Batch
from core.models.batch_operation import BatchOperation
from core.models.enums import ScheduleBasisKind
from core.models.schedule_config_runtime_snapshot import ScheduleConfigSnapshot
from core.models.workbench_execution import ExecutionProjection
from core.models.workbench_piece_adoption import PieceAdoptionBlocked
from core.models.workbench_preflight import AdmittedRunInput, HoldWindowSpec, hold_window
from core.models.workbench_run_compute import CandidateRunInputError, fail
from core.services.execution.ledger_reader import AdmittedExecutionProjections
from core.services.workbench.facts.piece_scope import build_piece_adoption_scope
from core.services.workbench.facts.plan_closeout import (
    MERGED_CYCLE_SPLIT_CODE,
    OfficialScopeResult,
    closeout_scope,
    format_split_merged_cycle_message,
    official_scope,
)
from core.services.workbench.facts.run_input_rows import (
    SchedulingPreset,
    admitted_classification,
    batch_model,
    batch_ready_date,
    classify_rows,
    operation_model,
    preflight_classification,
)

from .fixed_topology import (
    RetentionFixedBounds,
    RetentionTopology,
    build_retention_fixed_bounds,
    build_retention_topology,
)
from .input_config import candidate_config
from .input_execution import ExecutionGuardState, execution_guards
from .input_external import (
    execution_groups,
    external_execution_cycles,
    merged_actual_group_intervals,
    verified_external_contexts,
)
from .input_runtime import RetainedArrangements, resolve_retained_arrangements
from .seed_preparation import SeedPreparation, prepare_seed_preparation

if TYPE_CHECKING:
    from core.models.workbench_piece_adoption import PieceAdoptionScope

    from .preflight import PreparedPreflight
    from .preflight_facts import PreflightFactsView

_CLASSIFY_CURRENT = object()


@dataclass(frozen=True)
class SelectedScope:
    """这次排产所选的范围，在一份事实快照里筛一次。

    ``raw_batches`` 是 ``PreflightFactsView.selected`` 按所选编号返回的 Batches 行（带永久编号 ``ref``），``operations``
    是这些批次的全部 BatchOperations 行（按表内顺序），``piece_scope`` 是整份范围的分件前后关系，所选工序都没有
    分件号时为 None。排产检查交出它（``PreparedPreflight.selection``），不经排产检查的入口用 ``select_scope`` 筛出
    同一份；业务准备（``prepare_business_input``）只读它，不再筛。
    """

    raw_batches: List[Dict[str, Any]]
    operations: List[Mapping[str, Any]]
    piece_scope: Optional[PieceAdoptionScope]


def selected_rows(facts: PreflightFactsView, batch_refs) -> Tuple[List[Dict[str, Any]], List[Mapping[str, Any]]]:
    """所选批次的 Batches 行与它们的全部 BatchOperations 行：排产检查与 ``select_scope`` 共用这一条筛法。"""
    raw_batches = facts.selected(batch_refs)
    batch_ids = {row["batch_id"] for row in raw_batches}
    return raw_batches, [row for row in facts.capture.table("BatchOperations") if row["batch_id"] in batch_ids]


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


def select_scope(facts: PreflightFactsView, batch_refs) -> SelectedScope:
    """不经排产检查的入口（后台计算、候选与试调采用核对）筛出这次排产的范围。"""
    raw_batches, operations = selected_rows(facts, batch_refs)
    return SelectedScope(raw_batches, operations, _selection_piece_scope(raw_batches, operations))


@dataclass(frozen=True)
class PreparedBusinessInput:
    settings: Mapping[str, Any]
    facts: PreflightFactsView
    batches: Dict[str, Batch]
    operations: List[BatchOperation]
    #: 参排与执行保护工序这次保留的预设设备/人员（自动分配按资源缺口清掉的一侧为 None），按工序编号。
    presets: Mapping[int, SchedulingPreset]
    #: 参排与执行保护的外协工序已核对的冻结周期记录（``verified_external_contexts``），按工序编号。
    external_contexts: Mapping[int, Mapping[str, Any]]
    config: ScheduleConfigSnapshot
    start: datetime
    end_date: date
    readiness_gate_enabled: bool
    execution_guard: ExecutionGuardState
    execution_projections: Mapping[str, ExecutionProjection]
    seeds: SeedPreparation
    piece_scope: Optional[PieceAdoptionScope]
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
    #: 自制参排工序按保留预设缺的资源名（``设备`` / ``人员``），只记有缺的，按工序编号。
    missing_internal_resources: Mapping[int, Tuple[str, ...]]
    operation_sources: Dict[int, str]
    #: 每道所选工序采用后写入 ``Schedule.basis_kind`` 的基准类别：已完工沿用实际的是执行种子，
    #: 外协合并组按实际周期推出的未完工成员是组实际推导，其余（新排或按原计划保留）是计划行。
    basis_kind_by_op_id: Mapping[int, str]

    @cached_property
    def fixed_bounds(self) -> RetentionFixedBounds:
        """当前种子集合一次求出的固定边界（最晚前道完工 + 最早异组固定后道身份），供复核、求解与诊断复用。"""
        return build_retention_fixed_bounds(
            self.topology,
            operations=self.operations,
            seed_results=self.seeds.seed_results,
            execution_facts=self.execution_guard.execution_facts,
        )


def prepare_business_input(
    run_input: AdmittedRunInput,
    execution_projections: AdmittedExecutionProjections,
    *,
    facts: PreflightFactsView,
    selection: SelectedScope,
    evaluated_at: datetime,
    baseline_version: Optional[int],
    config_snapshot: Optional[ScheduleConfigSnapshot] = None,
    held: Optional[RetainedArrangements] = None,
    preflight: Optional[PreparedPreflight] = None,
    admitted_dispositions: Any = _CLASSIFY_CURRENT,
    include_outside_occupancies: bool = True,
    admitted_official_scope: Optional[OfficialScopeResult] = None,
    ready_date_invalid_by_batch: Optional[Mapping[str, bool]] = None,
    readiness_end_for: Optional[Callable[[str], str]] = None,
) -> PreparedBusinessInput:
    """Read-only business preparation. Caller supplies selected + last-official execution scope.

    ``run_input`` is admitted by its caller, through the submit side (``admit_preflight_input``), the stored side
    (``check_stored_input``) or a trial adoption's own construction (``trial.materials.adoption_input``); its dates
    and hold window are read from it, never parsed again. ``selection`` is its selected batches, their operations and
    piece scope in ``facts``' snapshot: the same request's preflight hands over its own (``PreparedPreflight.selection``),
    other callers take ``select_scope``. ``preflight`` is the same request's preflight for ``run_input`` (run
    admission): its task rows and batch ready-date verdicts are reused, with its official scope.
    ``admitted_official_scope`` is the official scope its caller already judged for this input (candidate adoption on
    the execution projections its freshness proof admitted, trial adoption at its source run's start); without either,
    closeout is judged here at this input's own start date.
    ``baseline_version`` is the newest official version its caller already read (the preflight's point query, an
    adoption's live official plan, a computing run's archive: ``official_version``), None when none was adopted.
    ``ready_date_invalid_by_batch`` lets a caller that already judged its batches' ready dates (trial adoption) reuse
    that verdict, by batch id, without parsing them again.
    ``readiness_end_for`` is a trial adoption's day each operation's readiness is judged by, by operation ref
    (``trial.materials.trial_readiness_end``); a run without it classifies by its own settings.
    ``include_outside_occupancies`` skips loading historical occupancies (outside actuals, paused history segments and
    unproven resources) when trial adoption already validated occupancies through ``TrialValidator.evaluate``.
    """
    settings, dates = run_input.settings, run_input.dates
    if preflight is None:
        preflight_rows, ready_date_invalid = None, ready_date_invalid_by_batch
    else:
        preflight_rows, ready_date_invalid = preflight.evaluation_rows, preflight.ready_date_invalid_by_batch
    batches, operations, base_config, cfg = _prepare_scope_and_config(
        facts, settings, selection, config_snapshot, ready_date_invalid_by_batch=ready_date_invalid
    )
    prev_version = baseline_version or 0
    projections = execution_projections.by_ref
    chassis = facts.active_chassis_scope(prev_version)
    if admitted_official_scope is not None:
        scope = admitted_official_scope
    elif preflight is not None:
        scope = preflight.official_scope
    else:
        scope = official_scope(
            facts.tables["BatchOperations"],
            facts.operation_refs,
            chassis,
            projections,
            dates.start,
            context_verdicts=facts.context_verdicts,
            batches_by_id=facts.capture.index("Batches", "batch_id"),
            closeout_by_batch=closeout_scope(facts.tables["BatchOperations"], batches, chassis.batch_ids),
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
    pinned_batch_ids = (
        frozenset(batch_id for batch_id, batch in batches.items() if batch.pinned and batch_id in chassis.batch_ids)
        if held is None
        else frozenset()
    )
    allow_all_seeded = bool(chassis.batch_ids) and readiness_end_for is None
    guard, cycles, ext_groups, dispositions, scope, guarded_ids, external_contexts, seeds = (
        _prepare_execution_and_seeds(
            facts=facts,
            settings=settings,
            hold_spec=run_input.hold_spec,
            selection=selection,
            batches=batches,
            operations=operations,
            execution_projections=execution_projections,
            prev_version=prev_version,
            active_official=active_official,
            closed_out_op_ids=closed_out_op_ids,
            pinned_batch_ids=pinned_batch_ids,
            allow_all_seeded=allow_all_seeded,
            start=dates.start,
            evaluated_at=evaluated_at,
            include_outside_occupancies=include_outside_occupancies,
            base_config=base_config,
            held=held,
            preflight_rows=preflight_rows,
            admitted_dispositions=admitted_dispositions,
            readiness_end_for=readiness_end_for,
        )
    )
    mutable, presets, missing_internal_resources = scope
    return PreparedBusinessInput(
        settings=settings,
        facts=facts,
        batches=batches,
        operations=operations,
        presets=presets,
        external_contexts=external_contexts,
        config=cfg,
        start=dates.start,
        end_date=dates.end_date,
        readiness_gate_enabled=settings["ready_check"],
        execution_guard=guard,
        execution_projections=projections,
        seeds=seeds,
        piece_scope=selection.piece_scope,
        dispositions=dispositions,
        topology=build_retention_topology(dispositions, groups=ext_groups),
        baseline_version=prev_version,
        closed_out_batch_ids=closed_out,
        closed_out_op_ids=closed_out_op_ids,
        active_official_op_ids=active_official,
        allowed_op_ids={op.id for op in mutable} | guarded_ids,
        missing_internal_resources=missing_internal_resources,
        operation_sources={op.id: op.source for op in operations},
        basis_kind_by_op_id=_basis_kinds(operations, guard.execution_completed_op_ids, cycles),
    )


def _prepare_scope_and_config(
    facts: PreflightFactsView,
    settings: Mapping[str, Any],
    selection: SelectedScope,
    config_snapshot: Optional[ScheduleConfigSnapshot],
    *,
    ready_date_invalid_by_batch: Optional[Mapping[str, bool]],
):
    batches = {
        row["batch_id"]: batch_model(
            row,
            ready_date_invalid=(
                batch_ready_date(row)[1]
                if ready_date_invalid_by_batch is None
                else ready_date_invalid_by_batch[row["batch_id"]]
            ),
        )
        for row in selection.raw_batches
    }
    operations = [operation_model(row) for row in selection.operations]
    base_config = facts.configuration() if config_snapshot is None else config_snapshot
    cfg = candidate_config(settings, snapshot=base_config)
    return batches, operations, base_config, cfg


def _prepare_execution_and_seeds(
    *,
    facts: PreflightFactsView,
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
    ExecutionGuardState,
    Mapping[int, Dict[str, Any]],
    Mapping[int, Any],
    List[Dict[str, Any]],
    Tuple[List[BatchOperation], Dict[int, SchedulingPreset], Dict[int, Tuple[str, ...]]],
    Set[int],
    Mapping[int, Mapping[str, Any]],
    SeedPreparation,
]:
    piece_scope = selection.piece_scope
    projections = execution_projections.by_ref
    retained = resolve_retained_arrangements(
        held,
        facts=facts,
        prev_version=prev_version,
        start_dt=start,
        operations=operations,
        execution_projections=projections,
        closed_out_op_ids=closed_out_op_ids,
        pinned_batch_ids=pinned_batch_ids,
        hold_window=hold_window(hold_spec, start=start, snapshot=base_config)[0] if held is None else None,
    )
    ext_groups = execution_groups(facts, operations)
    execution_guard = execution_guards(
        facts,
        operations,
        batches,
        execution_projections,
        prev_version,
        active_official_op_ids=active_official,
        merged_external_op_ids=ext_groups.keys(),
        start=start,
        evaluated_at=evaluated_at,
        include_outside_occupancies=include_outside_occupancies,
        retained_seeds=retained.seed_results,
        piece_scope=piece_scope,
    )
    completed = execution_guard.execution_completed_op_ids
    continuations = execution_guard.execution_continuation_op_ids
    paused = execution_guard.execution_paused_op_ids
    execution_protected = set(completed) | set(continuations) | closed_out_op_ids
    execution_seeds = execution_guard.execution_seed_results
    actual_group_intervals = merged_actual_group_intervals(ext_groups, execution_seeds)
    cycles = (
        {row["op_id"]: row["external_execution_cycle"] for row in preflight_rows if "external_execution_cycle" in row}
        if preflight_rows is not None
        else external_execution_cycles(ext_groups, actual_group_intervals, execution_protected)
    )
    guarded_ids = set(completed) | set(continuations) | set(cycles)
    protected_ids = guarded_ids | closed_out_op_ids
    dispositions, scope = _resolve_dispositions(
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
    mutable, presets, _missing = scope
    guarded = [op for op in operations if op.id in guarded_ids]
    for op in guarded:
        presets[op.id] = SchedulingPreset(op.machine_id, op.operator_id)
    reschedulable = mutable + guarded
    external_contexts = verified_external_contexts(facts.checks(), batches, reschedulable)
    seeds = prepare_seed_preparation(
        operations=operations,
        reschedulable_ops=reschedulable,
        groups=ext_groups,
        completed_ids=completed,
        continuation_ids=continuations,
        execution_seeds=execution_seeds,
        execution_facts=execution_guard.execution_facts,
        actual_group_intervals=actual_group_intervals,
        piece_scope=piece_scope,
        retained=retained,
    )
    return execution_guard, cycles, ext_groups, dispositions, scope, guarded_ids, external_contexts, seeds


def _resolve_dispositions(
    facts: PreflightFactsView,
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


def _basis_kinds(operations, completed, cycles) -> Dict[int, str]:
    return {
        op.id: (
            ScheduleBasisKind.EXECUTION_SEED.value
            if op.id in completed
            else ScheduleBasisKind.GROUP_ACTUAL_DERIVED.value
            if op.id in cycles
            else ScheduleBasisKind.PLANNED.value
        )
        for op in operations
    }


__all__ = [
    "PreparedBusinessInput",
    "SelectedScope",
    "prepare_business_input",
    "select_scope",
    "selected_rows",
]
