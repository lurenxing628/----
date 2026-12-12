from __future__ import annotations

import math
import sys
from datetime import datetime
from itertools import chain
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Tuple, cast

from core.algorithm_contracts.date_parsers import due_exclusive
from core.algorithm_contracts.material_release import released_start
from core.algorithm_contracts.priority_constants import PRIORITY_WEIGHT
from core.algorithm_contracts.types import OpForScheduleAlgo
from core.algorithm_contracts.value_domains import EXTERNAL, INTERNAL, MERGED
from core.services.scheduler.run.optimizer.graph_ready_feature_basis import (
    BATCH_WORKLOAD_BASIS,
    SUCCESSOR_WORKLOAD_BASIS,
    GraphReadyFeatureViews,
)

from .v2_capacity import (
    FixedResourceBlockingFacts,
    bottleneck_on,
    residual_capacity_for_operation,
    residual_capacity_window_end,
)
from .workload import batch_ordering_workload_signals, build_work_buckets, operation_workload_signals

if TYPE_CHECKING:
    from core.algorithms.greedy.schedule_preparation import NativeSchedulePreparation
    from core.services.scheduler.run.optimizer.shared_budget import SharedSearchBudget

_NO_DUE_DEADLINE_HOURS = 1_000_000_000.0
_NO_DUE_CRITICAL_RATIO = math.inf
_NO_DUE_SACRIFICE_PENALTY = 2.0


def enrich_graph_ready_v2_metrics(
    metrics_by_op_id: Dict[int, Dict[str, Any]],
    *,
    operations_by_id: Dict[int, OpForScheduleAlgo],
    batches: Dict[str, Any],
    start_dt: datetime,
    calendar_service: Any,
    downtime_map: Dict[str, List[Tuple[datetime, datetime]]],
    seed_results: List[Any],
    graph_ready_context: Dict[str, Any],
    readiness_gate_enabled: bool,
    budget: SharedSearchBudget,
    native_preparation: NativeSchedulePreparation,
) -> Optional[GraphReadyFeatureViews]:
    """Both feature views from one shared preparation, or None once the budget runs out."""
    if budget.clock() >= budget.deadline:
        return None
    inputs = dict(batches=batches, start_dt=start_dt, calendar_service=calendar_service,
                  seed_results=seed_results, graph_ready_context=graph_ready_context)
    inputs["prepared"] = _prepare_common_features(
        metrics_by_op_id, op_by_id=operations_by_id, batches=batches, start_dt=start_dt,
        downtime_map=downtime_map, readiness_gate_enabled=readiness_gate_enabled,
        native_preparation=native_preparation)
    successor = _enrich_feature_basis(
        feature_basis=SUCCESSOR_WORKLOAD_BASIS, budget=budget, **inputs
    )
    if successor is None:
        return None
    baseline = _enrich_feature_basis(
        feature_basis=BATCH_WORKLOAD_BASIS, budget=budget, **inputs
    )
    if baseline is None:
        return None
    return GraphReadyFeatureViews(successor=successor, baseline=baseline)


def _prepare_common_features(metrics, *, op_by_id, batches, start_dt, downtime_map,
                             readiness_gate_enabled: bool, native_preparation: NativeSchedulePreparation):
    batch_by_op_id = {op_id: batches[op_by_id[op_id].batch_id] for op_id in metrics}
    durations = {
        op_id: _operation_hours(op_by_id[op_id], total_hours_by_op_id=native_preparation.total_hours_by_op_id)
        for op_id in metrics
    }
    due_dates = native_preparation.parsed_due_dates()
    due_exclusive_by_batch: Dict[str, Optional[datetime]] = {}
    due_hours_by_batch: Dict[str, float] = {}
    priority_weight_by_batch: Dict[str, float] = {}
    for op_id, batch in batch_by_op_id.items():
        batch_id = op_by_id[op_id].batch_id
        if batch_id not in due_exclusive_by_batch:
            deadline = due_exclusive(due_dates[batch_id])
            # due_exclusive gives both spellings of "no due date" (none, and the 9999-12-31 sentinel) the last
            # moment; such a batch takes the no-due budget, not a deadline window.
            due = None if deadline == datetime.max else deadline
            due_exclusive_by_batch[batch_id] = due
            due_hours_by_batch[batch_id] = (
                _NO_DUE_DEADLINE_HOURS if due is None else _deadline_hours(start_dt=start_dt, due_exclusive=due)
            )
            priority_weight_by_batch[batch_id] = PRIORITY_WEIGHT[batch.priority]
    family_ids = sorted({op_by_id[op_id].op_type_id for op_id in metrics})
    family_ranks = {type_id: index for index, type_id in enumerate(family_ids)}
    base_row_by_op_id: Dict[int, Dict[str, Any]] = {}
    for op_id, metric in metrics.items():
        op = op_by_id[op_id]
        batch_id = op.batch_id
        priority_weight = priority_weight_by_batch[batch_id]
        base_row = dict(metric)
        base_row.update(
            {
                "priority_weight": priority_weight,
                "due_deadline_hours": due_hours_by_batch[batch_id],
                "weighted_processing_hours": durations[op_id] / priority_weight,
                "changeover_family_rank": family_ranks[op.op_type_id],
                "processing_hours": durations[op_id],
            }
        )
        base_row_by_op_id[op_id] = base_row
    return {
        "operations": op_by_id,
        "metrics": metrics,
        "durations": durations,
        "batch_by_op_id": batch_by_op_id,
        "due_exclusive_by_op_id": {
            op_id: due_exclusive_by_batch[op_by_id[op_id].batch_id]
            for op_id in batch_by_op_id
        },
        "base_row_by_op_id": base_row_by_op_id,
        # The decode's fixed occupancies (prepare_run_state): outside actual production and the seed applications.
        "resource_blocking": FixedResourceBlockingFacts(
            downtime_map=downtime_map,
            occupancies=chain(native_preparation.historical_occupancies,
                              *(app.occupancies for app in native_preparation.seed_applications)),
            resource_candidates_for=native_preparation.resource_candidates_for),
        "capacity_by_window": {},
        "work_buckets": build_work_buckets(op_by_id, durations),
        "release_by_op_id": _operation_releases(
            op_by_id, metrics, start_dt=start_dt, readiness_gate_enabled=readiness_gate_enabled,
            native_preparation=native_preparation),
    }


def _operation_releases(op_by_id: Dict[int, OpForScheduleAlgo], op_ids: Iterable[int], *, start_dt: datetime,
                        readiness_gate_enabled: bool,
                        native_preparation: NativeSchedulePreparation) -> Dict[int, datetime]:
    """Each operation's own earliest start under the decode's release rules (run_state_setup.prepare_run_state,
    material_release.released_start): a batch ready start holds its batch back only under the readiness gate,
    an operation's material release always holds the operation back."""
    if not readiness_gate_enabled:
        return {op_id: released_start(op_by_id[op_id], start_dt) for op_id in op_ids}
    ready_starts = native_preparation.parsed_ready_starts()
    releases: Dict[int, datetime] = {}
    for op_id in op_ids:
        op = op_by_id[op_id]
        ready_start = ready_starts[op.batch_id]
        releases[op_id] = released_start(op, start_dt if ready_start is None else max(start_dt, ready_start))
    return releases


def _enrich_feature_basis(*, batches, start_dt, calendar_service,
                          seed_results,
                          graph_ready_context, feature_basis, prepared,
                          budget: SharedSearchBudget):
    if budget.clock() >= budget.deadline:
        return None
    op_by_id, metrics_by_op_id, duration_by_op_id = prepared["operations"], prepared["metrics"], prepared["durations"]
    out: Dict[int, Dict[str, Any]] = {}
    resource_blocking = prepared["resource_blocking"]
    signals = _workload_signals(
        feature_basis, op_by_id, duration_by_op_id, batches=batches, start_dt=start_dt,
        graph_ready_context=graph_ready_context, seed_results=seed_results, calendar_service=calendar_service,
        work_buckets=prepared["work_buckets"], release_by_op_id=prepared["release_by_op_id"],
        resource_candidates_for=resource_blocking.resource_candidates_for,
        budget=budget)
    if signals is None:
        return None
    remaining_by_op_id, window_start_by_op_id = signals
    base_row_by_op_id = prepared["base_row_by_op_id"]
    capacity_by_window = prepared["capacity_by_window"]
    for op_id in metrics_by_op_id:
        if budget.clock() >= budget.deadline:
            return None
        base_row = base_row_by_op_id[op_id]
        remaining_hours = remaining_by_op_id[op_id]
        parsed_due_exclusive = prepared["due_exclusive_by_op_id"][op_id]
        if parsed_due_exclusive is None:
            due_budget_hours = _NO_DUE_DEADLINE_HOURS
            slack_hours = _NO_DUE_DEADLINE_HOURS - remaining_hours
            due_pressure = 0.0
            saveability = 0.0
            sacrifice_penalty = _NO_DUE_SACRIFICE_PENALTY
            critical_ratio = _NO_DUE_CRITICAL_RATIO
            bottleneck_due_gate = 0.0
        else:
            op = op_by_id[op_id]
            batch = prepared["batch_by_op_id"][op_id]
            capacity_start_dt = window_start_by_op_id[op_id]
            window_end = residual_capacity_window_end(
                start_dt=capacity_start_dt,
                due_exclusive=parsed_due_exclusive,
            )
            if op.source != INTERNAL:
                resource_candidates = None
                machine_operators = None
                window_key: Tuple[Any, ...] = (op.source,)
            else:
                resource_candidates = resource_blocking.resource_candidates_for(op)
                machine_operators = resource_blocking.machine_operators(op, candidates=resource_candidates)
                window_key = (
                    bool(resource_candidates.machines),
                    machine_operators,
                    batch.priority,
                    capacity_start_dt,
                    window_end,
                )
            if window_key not in capacity_by_window:
                capacity_by_window[window_key] = residual_capacity_for_operation(
                    op,
                    batch=batch,
                    start_dt=capacity_start_dt,
                    window_end=window_end,
                    calendar_service=calendar_service,
                    prepared=resource_blocking,
                    resource_candidates=resource_candidates,
                    machine_operators=machine_operators,
                )
            capacity = capacity_by_window[window_key]
            # A baseline row orders by its batch's deadline from the run start, already on the base row.
            due_wall_hours = (
                base_row["due_deadline_hours"] if feature_basis == BATCH_WORKLOAD_BASIS
                else _deadline_hours(start_dt=capacity_start_dt, due_exclusive=parsed_due_exclusive)
            )
            due_budget_hours = _deadline_budget_hours(op, due_wall_hours=due_wall_hours, capacity=capacity)
            slack_hours = due_budget_hours - remaining_hours
            due_pressure = _due_pressure(due_hours=due_budget_hours, remaining_hours=remaining_hours)
            saveability = _saveability(due_hours=due_budget_hours, remaining_hours=remaining_hours)
            sacrifice_penalty = _sacrifice_penalty(
                due_hours=due_budget_hours,
                remaining_hours=remaining_hours,
                saveability=saveability,
            )
            critical_ratio = _critical_ratio(due_hours=due_budget_hours, remaining_hours=remaining_hours)
            bottleneck_score_with_capacity = bottleneck_on(
                bottleneck_score=base_row["bottleneck_machine_score"],
                residual_capacity_pressure=capacity["residual_capacity_pressure"],
                machine_count=capacity["bottleneck_machine_count"],
            )
            bottleneck_due_gate = bottleneck_score_with_capacity * due_pressure * saveability
        row = dict(base_row)
        row.update(
            {
                "due_budget_hours": due_budget_hours,
                "due_pressure": due_pressure,
                "slack_hours": slack_hours,
                "remaining_due_burden_hours": remaining_hours,
                "weighted_due_pressure": due_pressure * base_row["priority_weight"],
                "saveability": saveability,
                "sacrifice_penalty": sacrifice_penalty,
                "critical_ratio": critical_ratio,
                "bottleneck_due_gate": bottleneck_due_gate,
            }
        )
        out[op_id] = row
    return out


def _workload_signals(
    basis, operations, durations, *, start_dt, work_buckets, budget: SharedSearchBudget, **kwargs,
):
    """Each operation's remaining burden and capacity-window start under ``basis``: enrich_graph_ready_v2_metrics
    prepares exactly the successor and the batch workload bases."""
    if budget.clock() >= budget.deadline:
        return None
    if basis == BATCH_WORKLOAD_BASIS:
        return batch_ordering_workload_signals(operations, durations, start_dt=start_dt, work_buckets=work_buckets)
    return operation_workload_signals(
        operations, start_dt=start_dt, work_buckets=work_buckets, budget=budget, **kwargs
    )


def _operation_hours(op: OpForScheduleAlgo, *, total_hours_by_op_id: Dict[int, float]) -> float:
    if op.source == EXTERNAL:
        return _external_operation_hours(op)
    # 单一真相源：自制工序总工时是本次排产输入的标准工时（SolverInput.required_hours_by_op_id，
    # 由唯一工时公式在输入准备时算好，分件工序按件数量），原生准备按未落位工序原样收下；总工时 0 合法。
    return total_hours_by_op_id[op.id]


def _external_operation_hours(op: OpForScheduleAlgo) -> float:
    # 排产输入构建已保证外协周期为正有限数，合并外协组必带组身份。
    if op.ext_merge_mode == MERGED:
        return cast(float, op.ext_group_total_days) * 24.0
    return cast(float, op.ext_days) * 24.0


def _deadline_hours(*, start_dt: datetime, due_exclusive: datetime) -> float:
    return (due_exclusive - start_dt).total_seconds() / 3600.0


def _deadline_budget_hours(
    op: Any,
    *,
    due_wall_hours: float,
    capacity: Dict[str, Any],
) -> float:
    if due_wall_hours <= 0.0 or op.source == EXTERNAL:
        return due_wall_hours
    # The production calendar is always present (scheduler.calendar), so a candidate machine decides the budget.
    if capacity["candidate_machine_count"] > 0:
        return capacity["residual_capacity_window_hours"]
    return due_wall_hours


def _due_pressure(*, due_hours: float, remaining_hours: float) -> float:
    # due_hours<=0 表示已过交期:按逾期小时折算成天(/24.0)给递增压力,封顶 +10.0,避免极端逾期吞没其它特征。
    if due_hours <= 0.0:
        return 1.0 + min(abs(due_hours) / 24.0, 10.0)
    return max(0.0, min(1.0, remaining_hours / due_hours))


def _saveability(*, due_hours: float, remaining_hours: float) -> float:
    if due_hours <= 0.0:
        return 0.0
    if remaining_hours <= 0.0:
        return 1.0
    return min(1.0, due_hours / remaining_hours)


def _critical_ratio(*, due_hours: float, remaining_hours: float) -> float:
    if remaining_hours <= 0.0:
        if due_hours < 0.0:
            return -math.inf
        if due_hours == 0.0:
            return 0.0
        return sys.float_info.max
    return due_hours / remaining_hours


def _sacrifice_penalty(*, due_hours: float, remaining_hours: float, saveability: float) -> float:
    if due_hours <= 0.0:
        return 1.0
    # 长尾启发阈值:剩余工时达交期窗口 70% 以上视为难救长尾,叠加一档牺牲惩罚;0.70 为经验值,可随基准调参。
    long_tail_penalty = 1.0 if remaining_hours >= due_hours * 0.70 else 0.0
    return long_tail_penalty + max(0.0, 1.0 - saveability)


__all__ = ["enrich_graph_ready_v2_metrics"]
