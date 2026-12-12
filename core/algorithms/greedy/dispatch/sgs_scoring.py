from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, List, NamedTuple, Optional, Tuple

from core.algorithm_contracts.dispatch_rules import (
    DispatchInputs,
    DispatchRuleSpec,
    build_dispatch_key,
)
from core.algorithm_contracts.material_release import end_exceeds_bounds
from core.algorithm_contracts.resource_pool import ResourcePool
from core.algorithm_runtime.auto_assign_contract import (
    AUTO_ASSIGN_REASON_FIXED_SUCCESSOR_BLOCKED,
    AUTO_ASSIGN_REASON_WINDOW_BLOCKED,
)
from core.algorithm_runtime.internal_slot import InternalSlotEstimate, estimate_internal_slot
from core.algorithm_runtime.run_state import ScheduleRunState
from core.errors import ValidationError
from core.models.scheduler_public_errors import CALENDAR_NO_WORKING_TIME

from .resource_validation import (
    RESOURCE_REASON_AUTO_ASSIGN_UNAVAILABLE,
    RESOURCE_REASON_FIXED,
    RESOURCE_REASON_MANUAL_MISSING,
    internal_resource_validation_message,
)
from .sgs_due_span import due_span_inputs, external_candidate_window

if TYPE_CHECKING:
    from core.algorithm_contracts.types import OpForScheduleAlgo
    from core.models.batch import Batch


@dataclass(frozen=True)
class SgsCandidateScore:
    key: Tuple[float, ...]
    resources: Optional[Tuple[str, str]] = None
    estimate: Optional[InternalSlotEstimate] = None
    pair_tie_occurred: bool = False
    auto_assign_reason: Optional[str] = None


class _ScoringResources(NamedTuple):
    machine_id: str
    operator_id: str
    reason: str
    auto_assign_reason: str
    estimate: Optional[InternalSlotEstimate] = None
    pair_tie_occurred: bool = False


def _dispatch_key(
    *,
    dispatch_rule: DispatchRuleSpec,
    priority: str,
    proc_hours: float,
    avg_proc_hours: float,
    changeover_penalty: int,
    batch_order: Dict[str, int],
    batch_id: str,
    seq: int,
    op_id: int,
    score_penalty: float,
    slack_hours: float,
    time_left_hours: float,
) -> Tuple[float, ...]:
    base_key = build_dispatch_key(
        DispatchInputs(
            rule=dispatch_rule.rule,
            priority=priority,
            proc_hours=proc_hours,
            avg_proc_hours=avg_proc_hours,
            changeover_penalty=changeover_penalty,
            batch_order=batch_order[batch_id],
            seq=seq,
            op_id=op_id,
            atc_k=dispatch_rule.atc_k,
            slack_hours=slack_hours,
            time_left_hours=time_left_hours,
        )
    )
    return (score_penalty,) + base_key


def with_graph_priority_key(base_key: Tuple[float, ...], graph_key: Tuple[float, ...]) -> Tuple[float, ...]:
    return base_key[:1] + graph_key + base_key[1:]


def collect_batch_head_candidates(
    *,
    batch_ids_in_order: List[str],
    ops_by_batch: Dict[str, List[OpForScheduleAlgo]],
    next_idx: Dict[str, int],
    blocked_batches: set,
) -> List[Tuple[str, OpForScheduleAlgo]]:
    candidates: List[Tuple[str, OpForScheduleAlgo]] = []
    for batch_id in batch_ids_in_order:
        idx = next_idx[batch_id]
        operations = ops_by_batch[batch_id]
        if batch_id not in blocked_batches and idx < len(operations):
            candidates.append((batch_id, operations[idx]))
    return candidates


def score_external_candidate(
    *,
    ctx: Any,
    state: ScheduleRunState,
    op: OpForScheduleAlgo,
    batch: Batch,
    batch_id: str,
    batch_order: Dict[str, int],
    dispatch_rule: DispatchRuleSpec,
    end_dt_exclusive: Optional[datetime],
    avg_proc_hours: float,
) -> SgsCandidateScore:
    meta = _candidate_meta(op=op, batch=batch, batch_id=batch_id, state=state, ctx=ctx)
    window = external_candidate_window(ctx.calendar, state.external_group_cache, op=op, prev_end=meta["prev_end"])
    est_start, est_end = window
    proc_hours = max((est_end - est_start).total_seconds() / 3600.0, 0.0)
    slack_hours, time_left_hours = due_span_inputs(
        ctx.timing_calendar, due_date=meta["due_date"], est_start=est_start, est_end=est_end,
        priority=meta["priority"], operator_id="", horizon=end_dt_exclusive,
    )
    return SgsCandidateScore(
        key=_dispatch_key(
            dispatch_rule=dispatch_rule,
            priority=meta["priority"],
            proc_hours=proc_hours,
            avg_proc_hours=avg_proc_hours,
            changeover_penalty=0,
            batch_order=batch_order,
            batch_id=batch_id,
            seq=meta["seq"],
            op_id=meta["op_id"],
            score_penalty=(
                1.0
                if end_exceeds_bounds(est_start, est_end, end_dt_exclusive=end_dt_exclusive, finish_by=op.fixed_finish_by)
                else 0.0
            ),
            slack_hours=slack_hours,
            time_left_hours=time_left_hours,
        )
    )


def score_internal_candidate(
    *,
    ctx: Any,
    state: ScheduleRunState,
    op: OpForScheduleAlgo,
    batch: Batch,
    batch_id: str,
    batch_order: Dict[str, int],
    dispatch_rule: DispatchRuleSpec,
    end_dt_exclusive: Optional[datetime],
    machine_downtimes: Optional[Dict[str, List[Tuple[datetime, datetime]]]],
    resource_pool: ResourcePool,
    avg_proc_hours: float,
    total_hours_by_op_id: Dict[int, float],
) -> SgsCandidateScore:
    meta = _candidate_meta(op=op, batch=batch, batch_id=batch_id, state=state, ctx=ctx)
    total_hours = total_hours_by_op_id[meta["op_id"]]
    resources = _scoring_resources(
        ctx,
        state=state,
        op=op,
        batch=batch,
        end_dt_exclusive=end_dt_exclusive,
        machine_downtimes=machine_downtimes,
        resource_pool=resource_pool,
    )
    if not resources.machine_id or not resources.operator_id:
        if resources.auto_assign_reason in (
            AUTO_ASSIGN_REASON_WINDOW_BLOCKED,
            AUTO_ASSIGN_REASON_FIXED_SUCCESSOR_BLOCKED,
            CALENDAR_NO_WORKING_TIME,
        ):
            # 窗口截止或固定后道截止导致的自动派工不可放置：与固定资源 blocked_by_window 走同一条降级路径。
            # 不抛 ValidationError（否则评分阶段中止整个排产 run），改为返回 score_penalty=1.0
            # 的垫底排序 key——可行候选（penalty=0）永远优先；该候选真被选中时会在放置层
            # （internal_operation._resolve_internal_resources）按对应原因记单批失败，其余批次继续。
            slack_hours, time_left_hours = due_span_inputs(
                ctx.timing_calendar, due_date=meta["due_date"], est_start=meta["prev_end"], est_end=meta["prev_end"],
                priority=meta["priority"], operator_id="", horizon=end_dt_exclusive,
            )
            return SgsCandidateScore(
                key=_dispatch_key(
                    dispatch_rule=dispatch_rule,
                    priority=meta["priority"],
                    proc_hours=total_hours,
                    avg_proc_hours=avg_proc_hours,
                    changeover_penalty=0,
                    batch_order=batch_order,
                    batch_id=batch_id,
                    seq=meta["seq"],
                    op_id=meta["op_id"],
                    score_penalty=1.0,
                    slack_hours=slack_hours,
                    time_left_hours=time_left_hours,
                ),
                estimate=resources.estimate,
                pair_tie_occurred=resources.pair_tie_occurred,
                auto_assign_reason=resources.auto_assign_reason,
            )
        message, details = internal_resource_validation_message(
            batch=batch,
            op=op,
            meta=meta,
            reason=resources.reason,
            auto_assign_reason=resources.auto_assign_reason,
        )
        raise ValidationError(message, field="resource", details=details)
    estimate = (
        resources.estimate
        if resources.estimate is not None
        else _estimate_scoring_slot(
            ctx,
            state,
            op,
            batch,
            meta,
            resources.machine_id,
            resources.operator_id,
            end_dt_exclusive,
            machine_downtimes,
            total_hours,
        )
    )
    slack_hours, time_left_hours = due_span_inputs(
        ctx.timing_calendar, due_date=meta["due_date"], est_start=estimate.start_time, est_end=estimate.end_time,
        priority=meta["priority"], operator_id=resources.operator_id, horizon=end_dt_exclusive,
    )
    return SgsCandidateScore(
        key=_dispatch_key(
            dispatch_rule=dispatch_rule,
            priority=meta["priority"],
            proc_hours=estimate.total_hours,
            avg_proc_hours=avg_proc_hours,
            changeover_penalty=estimate.changeover_penalty,
            batch_order=batch_order,
            batch_id=batch_id,
            seq=meta["seq"],
            op_id=meta["op_id"],
            score_penalty=(1.0 if estimate.blocked_by_window else 0.0),
            slack_hours=slack_hours,
            time_left_hours=time_left_hours,
        ),
        resources=(resources.machine_id, resources.operator_id),
        estimate=estimate,
        pair_tie_occurred=resources.pair_tie_occurred,
    )


def _candidate_meta(
    *, op: OpForScheduleAlgo, batch: Batch, batch_id: str, state: ScheduleRunState, ctx: Any,
) -> Dict[str, Any]:
    due_date = ctx.native_preparation.due_date_for_batch(batch_id)
    return {
        "priority": batch.priority,
        "due_date": due_date,
        "seq": op.seq,
        "op_id": op.id,
        "batch_id": batch_id,
        "prev_end": state.prev_end(batch_id),
    }


def _scoring_resources(
    ctx: Any,
    *,
    state: ScheduleRunState,
    op: OpForScheduleAlgo,
    batch: Batch,
    end_dt_exclusive: Optional[datetime],
    machine_downtimes: Optional[Dict[str, List[Tuple[datetime, datetime]]]],
    resource_pool: ResourcePool,
) -> _ScoringResources:
    machine_id, operator_id = op.machine_id, op.operator_id
    if machine_id and operator_id:
        return _ScoringResources(machine_id, operator_id, RESOURCE_REASON_FIXED, "")
    if not resource_pool.enabled:
        return _ScoringResources("", "", RESOURCE_REASON_MANUAL_MISSING, "")
    attempt = _auto_assign_attempt_for_scoring(
        ctx,
        state=state,
        op=op,
        batch=batch,
        end_dt_exclusive=end_dt_exclusive,
        machine_downtimes=machine_downtimes,
        resource_pool=resource_pool,
    )
    if not attempt.machine_id or not attempt.operator_id:
        return _ScoringResources(
            "", "", RESOURCE_REASON_AUTO_ASSIGN_UNAVAILABLE, attempt.reason, attempt.estimate, attempt.pair_tie_occurred,
        )
    return _ScoringResources(
        attempt.machine_id, attempt.operator_id, RESOURCE_REASON_FIXED, "", attempt.estimate, attempt.pair_tie_occurred,
    )


def _auto_assign_attempt_for_scoring(
    ctx: Any,
    *,
    state: ScheduleRunState,
    op: OpForScheduleAlgo,
    batch: Batch,
    end_dt_exclusive: Optional[datetime],
    machine_downtimes: Optional[Dict[str, List[Tuple[datetime, datetime]]]],
    resource_pool: ResourcePool,
):
    return ctx.auto_assign_internal_resources_attempt(
        op=op,
        batch=batch,
        batch_progress=state.batch_progress,
        machine_timeline=state.machine_timeline,
        operator_timeline=state.operator_timeline,
        base_time=state.base_time,
        end_dt_exclusive=end_dt_exclusive,
        machine_downtimes=machine_downtimes,
        resource_pool=resource_pool,
        last_op_type_by_machine=state.last_op_type_by_machine,
        machine_busy_hours=state.machine_busy_hours,
        operator_busy_hours=state.operator_busy_hours,
        probe_only=True,
    )


def _estimate_scoring_slot(
    ctx: Any,
    state: ScheduleRunState,
    op: OpForScheduleAlgo,
    batch: Batch,
    meta: Dict[str, Any],
    machine_id: str,
    operator_id: str,
    end_dt_exclusive: Optional[datetime],
    machine_downtimes: Optional[Dict[str, List[Tuple[datetime, datetime]]]],
    total_hours: float,
) -> InternalSlotEstimate:
    timing_calendar = ctx.timing_calendar

    def estimate_selected() -> InternalSlotEstimate:
        return estimate_internal_slot(
            calendar=timing_calendar,
            op=op,
            batch=batch,
            machine_id=machine_id,
            operator_id=operator_id,
            base_time=state.base_time,
            prev_end=meta["prev_end"],
            machine_timeline=state.machine_timeline.get(machine_id) or [],
            operator_timeline=state.operator_timeline.get(operator_id) or [],
            end_dt_exclusive=end_dt_exclusive,
            machine_downtimes=(machine_downtimes.get(machine_id) or []) if machine_downtimes and machine_id else [],
            last_op_type_by_machine=state.last_op_type_by_machine,
            abort_after=None,
            total_hours_base=total_hours,
            overlap_reuse=ctx.overlap_reuse,
        )

    return ctx.sgs_score_cache.scoring_slot_estimate(
        op=op,
        batch=batch,
        machine_id=machine_id,
        operator_id=operator_id,
        prev_end=meta["prev_end"],
        total_hours=total_hours,
        end_dt_exclusive=end_dt_exclusive,
        machine_timeline=state.machine_timeline,
        operator_timeline=state.operator_timeline,
        compute=estimate_selected,
    )
