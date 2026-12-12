from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Tuple

from core.algorithm_contracts.material_release import (
    FIXED_SUCCESSOR_DEADLINE_EXCEEDED,
    SCHEDULE_WINDOW_EXCEEDED,
)
from core.algorithm_contracts.resource_pool import ResourcePool
from core.algorithm_contracts.types import OpForScheduleAlgo
from core.algorithm_runtime.algo_stats import increment_counter
from core.algorithm_runtime.auto_assign_contract import (
    AUTO_ASSIGN_REASON_FIXED_SUCCESSOR_BLOCKED,
    AUTO_ASSIGN_REASON_MISSING_MACHINE_POOL,
    AUTO_ASSIGN_REASON_NO_MACHINE_CANDIDATE,
    AUTO_ASSIGN_REASON_NO_OPERATOR_CANDIDATE,
    AUTO_ASSIGN_REASON_SUCCESS,
    AUTO_ASSIGN_REASON_WINDOW_BLOCKED,
    AutoAssignAttempt,
)
from core.algorithm_runtime.calendar_timing_memo import TimingCalendar
from core.algorithm_runtime.internal_slot import InternalSlotEstimate, estimate_internal_slot
from core.algorithm_runtime.resource_quality import MachineTypeState, prefer_resource_pair
from core.algorithm_runtime.slot_overlap_reuse import SlotOverlapReuse
from core.models.batch import Batch
from core.models.scheduler_public_errors import CALENDAR_NO_WORKING_TIME

if TYPE_CHECKING:
    from .dispatch.sgs_score_cache import SgsScoreCache
    from .schedule_preparation import NativeSchedulePreparation


@dataclass(frozen=True)
class ResourceCandidates:
    """One fixed-resource combination's static candidates in the run's pool: its machines in pool order, the
    diagnosis when there is none (``reason`` and the counters an attempt adds), and per-machine operators."""

    machines: Tuple[str, ...]
    fixed_operator: Optional[str]
    op_type_id: str
    pool: ResourcePool
    reason: str
    counters: Tuple[str, ...]
    op_id: Optional[int] = None
    _operators_by_machine: Dict[str, Tuple[str, ...]] = field(default_factory=dict, init=False)
    _pairs: Optional[Tuple[Tuple[str, str], ...]] = field(default=None, init=False)
    _sorted_pairs: Optional[Tuple[Tuple[str, str], ...]] = field(default=None, init=False)
    _eligible_resources: Optional[Tuple[Tuple[str, ...], Tuple[str, ...]]] = field(default=None, init=False)

    def operators_for_machine(self, machine_id: str) -> Tuple[str, ...]:
        if machine_id not in self._operators_by_machine:
            qualified = self.pool.qualified_operators_for_machine(machine_id, self.op_type_id, op_id=self.op_id)
            fixed_operator = self.fixed_operator
            if fixed_operator:
                qualified = (fixed_operator,) if fixed_operator in qualified else ()
            self._operators_by_machine[machine_id] = qualified
        return self._operators_by_machine[machine_id]

    @property
    def pairs(self) -> Tuple[Tuple[str, str], ...]:
        pairs = self._pairs
        if pairs is None:
            pairs = tuple((machine_id, operator_id) for machine_id in self.machines
                          for operator_id in self.operators_for_machine(machine_id))
            object.__setattr__(self, "_pairs", pairs)
        return pairs

    @property
    def sorted_pairs(self) -> Tuple[Tuple[str, str], ...]:
        pairs = self._sorted_pairs
        if pairs is None:
            pairs = tuple(sorted(self.pairs))
            object.__setattr__(self, "_sorted_pairs", pairs)
        return pairs

    @property
    def eligible_resources(self) -> Optional[Tuple[Tuple[str, ...], Tuple[str, ...]]]:
        if not self.machines:
            return None
        if self._eligible_resources is None:
            operators = tuple(dict.fromkeys(operator_id for _machine_id, operator_id in self.pairs))
            object.__setattr__(self, "_eligible_resources", (self.machines, operators))
        return self._eligible_resources


def prepare_resource_candidates(
    fixed_inputs: Tuple[Optional[str], Optional[str], str],
    resource_pool: ResourcePool,
    *,
    op_id: Optional[int] = None,
) -> ResourceCandidates:
    fixed_machine, fixed_operator, op_type_id = fixed_inputs
    machines = resource_pool.static_machine_candidates(fixed_machine, fixed_operator, op_type_id, op_id=op_id)
    if machines:
        reason, counters = AUTO_ASSIGN_REASON_SUCCESS, ()
    elif resource_pool.machines_by_op_type.get(op_type_id):
        # The pool lists this work type's machines, but none suits the fixed machine or operator.
        reason, counters = AUTO_ASSIGN_REASON_NO_MACHINE_CANDIDATE, ("auto_assign_no_machine_candidate_count",)
    else:
        reason, counters = AUTO_ASSIGN_REASON_MISSING_MACHINE_POOL, ("auto_assign_missing_machine_pool_count",)
    return ResourceCandidates(machines, fixed_operator, op_type_id, resource_pool, reason, counters, op_id=op_id)


def auto_assign_internal_resources_attempt(
    *,
    calendar: TimingCalendar,
    fallback_counts: Dict[str, int],
    op: OpForScheduleAlgo,
    batch: Batch,
    batch_progress: Dict[str, datetime],
    machine_timeline: Dict[str, List[Tuple[datetime, datetime]]],
    operator_timeline: Dict[str, List[Tuple[datetime, datetime]]],
    base_time: datetime,
    end_dt_exclusive: Optional[datetime],
    machine_downtimes: Optional[Dict[str, List[Tuple[datetime, datetime]]]],
    resource_pool: ResourcePool,
    last_op_type_by_machine: MachineTypeState,
    machine_busy_hours: Dict[str, float],
    operator_busy_hours: Dict[str, float],
    probe_only: bool = False,
    resource_preparation: NativeSchedulePreparation,
    overlap_reuse: Optional[SlotOverlapReuse],
    score_cache: Optional[SgsScoreCache],
) -> AutoAssignAttempt:
    count = (lambda key: None) if probe_only else (lambda key: increment_counter(fallback_counts, key))
    candidates = resource_preparation.resource_candidates_for(op)
    for counter in candidates.counters:
        count(counter)
    if not candidates.machines:
        return AutoAssignAttempt(reason=candidates.reason)
    total_hours_base = resource_preparation.total_hours_by_op_id[op.id]

    machine_candidates = _sort_machine_candidates(
        candidates.machines,
        current_type=op.op_type_id,
        last_op_type_by_machine=last_op_type_by_machine,
        machine_busy_hours=machine_busy_hours,
    )
    return _choose_best_pair(
        calendar=calendar,
        op=op,
        batch=batch,
        batch_progress=batch_progress,
        machine_timeline=machine_timeline,
        operator_timeline=operator_timeline,
        base_time=base_time,
        end_dt_exclusive=end_dt_exclusive,
        machine_downtimes=machine_downtimes,
        pool=resource_pool,
        machine_candidates=machine_candidates,
        total_hours_base=total_hours_base,
        last_op_type_by_machine=last_op_type_by_machine,
        machine_busy_hours=machine_busy_hours,
        operator_busy_hours=operator_busy_hours,
        count=count,
        static_candidates=candidates,
        overlap_reuse=overlap_reuse,
        score_cache=score_cache,
    )


def fixed_resource_inputs(op: OpForScheduleAlgo) -> Tuple[Optional[str], Optional[str], str]:
    # 未指定的设备或人员只拼作 None。
    return op.machine_id, op.operator_id, op.op_type_id


def _sort_machine_candidates(
    candidates: Iterable[str],
    *,
    current_type: str,
    last_op_type_by_machine: MachineTypeState,
    machine_busy_hours: Dict[str, float],
) -> List[str]:
    return sorted(
        candidates,
        key=lambda mid: (
            # Machine types record only non-empty op_type_id identities (runtime_state.update_machine_last_state).
            0 if last_op_type_by_machine.get(mid) == current_type else 1,
            machine_busy_hours.get(mid, 0.0),
            mid,
        ),
    )


def _choose_best_pair(
    *,
    calendar: TimingCalendar,
    op: OpForScheduleAlgo,
    batch: Batch,
    batch_progress: Dict[str, datetime],
    machine_timeline: Dict[str, List[Tuple[datetime, datetime]]],
    operator_timeline: Dict[str, List[Tuple[datetime, datetime]]],
    base_time: datetime,
    end_dt_exclusive: Optional[datetime],
    machine_downtimes: Optional[Dict[str, List[Tuple[datetime, datetime]]]],
    pool: ResourcePool,
    machine_candidates: List[str],
    total_hours_base: float,
    last_op_type_by_machine: MachineTypeState,
    machine_busy_hours: Dict[str, float],
    operator_busy_hours: Dict[str, float],
    count: Any,
    static_candidates: ResourceCandidates,
    overlap_reuse: Optional[SlotOverlapReuse],
    score_cache: Optional[SgsScoreCache],
) -> AutoAssignAttempt:
    best: Optional[Tuple[Any, ...]] = None
    best_pair: Optional[Tuple[str, str]] = None
    best_estimate: Optional[InternalSlotEstimate] = None
    seen_operator = False
    tie_seen = False
    block_estimate: Optional[InternalSlotEstimate] = None
    prev_end = batch_progress.get(op.batch_id, base_time)
    for machine_id in machine_candidates:
        operator_candidates = static_candidates.operators_for_machine(machine_id)
        if not operator_candidates:
            continue
        seen_operator = True
        m_timeline = machine_timeline.get(machine_id, [])
        m_downtimes = (machine_downtimes.get(machine_id) or []) if machine_downtimes and machine_id else []
        m_busy = machine_busy_hours.get(machine_id, 0.0)
        for operator_id in _sort_operator_candidates(operator_candidates, machine_id=machine_id, pool=pool, operator_busy_hours=operator_busy_hours):
            pair_result, blocked_estimate = _pair_score(
                calendar=calendar,
                op=op,
                batch=batch,
                machine_id=machine_id,
                operator_id=operator_id,
                base_time=base_time,
                prev_end=prev_end,
                machine_timeline=machine_timeline,
                operator_timeline=operator_timeline,
                end_dt_exclusive=end_dt_exclusive,
                last_op_type_by_machine=last_op_type_by_machine,
                operator_busy_hours=operator_busy_hours,
                total_hours_base=total_hours_base,
                pool=pool,
                abort_after=best[0] if best is not None else None,
                score_cache=score_cache,
                m_timeline=m_timeline,
                m_downtimes=m_downtimes,
                m_busy=m_busy,
                overlap_reuse=overlap_reuse,
            )
            if pair_result is not None:
                score, estimate = pair_result
                if best is not None and score[:2] == best[:2]:
                    tie_seen = True
                if best is None or prefer_resource_pair(last_op_type_by_machine, op, score, best):
                    best = score
                    best_pair = (machine_id, operator_id)
                    best_estimate = estimate
            elif blocked_estimate is not None and (
                block_estimate is None or block_estimate.window_block_code != SCHEDULE_WINDOW_EXCEEDED
            ):
                if blocked_estimate.window_block_code == SCHEDULE_WINDOW_EXCEEDED:
                    block_estimate = blocked_estimate
                elif blocked_estimate.window_block_code == FIXED_SUCCESSOR_DEADLINE_EXCEEDED and _prefer_fixed_successor_block(
                    blocked_estimate, block_estimate
                ):
                    block_estimate = blocked_estimate
                elif blocked_estimate.window_block_code == CALENDAR_NO_WORKING_TIME and block_estimate is None:
                    block_estimate = blocked_estimate
    if best_pair is None:
        return _pair_failure_attempt(
            seen_operator=seen_operator,
            block_estimate=block_estimate,
            count=count,
        )
    return AutoAssignAttempt(
        machine_id=best_pair[0],
        operator_id=best_pair[1],
        pair_tie_occurred=tie_seen,
        estimate=best_estimate,
    )


def _prefer_fixed_successor_block(
    candidate: InternalSlotEstimate, current: Optional[InternalSlotEstimate]
) -> bool:
    if current is None or current.window_block_code == CALENDAR_NO_WORKING_TIME:
        return True
    if candidate.end_time_proven != current.end_time_proven:
        return candidate.end_time_proven
    return candidate.end_time_proven and candidate.end_time < current.end_time


def _pair_failure_attempt(
    *,
    seen_operator: bool,
    block_estimate: Optional[InternalSlotEstimate],
    count: Any,
) -> AutoAssignAttempt:
    if not seen_operator:
        count("auto_assign_no_operator_candidate_count")
        return AutoAssignAttempt(reason=AUTO_ASSIGN_REASON_NO_OPERATOR_CANDIDATE)
    if block_estimate is not None and block_estimate.window_block_code == FIXED_SUCCESSOR_DEADLINE_EXCEEDED:
        return AutoAssignAttempt(
            reason=AUTO_ASSIGN_REASON_FIXED_SUCCESSOR_BLOCKED,
            estimate=block_estimate,
        )
    if block_estimate is not None and block_estimate.window_block_code == CALENDAR_NO_WORKING_TIME:
        return AutoAssignAttempt(
            reason=CALENDAR_NO_WORKING_TIME,
            estimate=block_estimate,
        )
    count("auto_assign_window_blocked_count")
    return AutoAssignAttempt(reason=AUTO_ASSIGN_REASON_WINDOW_BLOCKED)


def _sort_operator_candidates(
    candidates: Iterable[str],
    *,
    machine_id: str,
    pool: ResourcePool,
    operator_busy_hours: Dict[str, float],
) -> List[str]:
    return sorted(candidates, key=lambda oid: (pool.rank(oid, machine_id), operator_busy_hours.get(oid, 0.0), oid))


def _pair_score(
    *,
    calendar: TimingCalendar,
    op: OpForScheduleAlgo,
    batch: Batch,
    machine_id: str,
    operator_id: str,
    base_time: datetime,
    prev_end: datetime,
    machine_timeline: Dict[str, List[Tuple[datetime, datetime]]],
    operator_timeline: Dict[str, List[Tuple[datetime, datetime]]],
    end_dt_exclusive: Optional[datetime],
    last_op_type_by_machine: MachineTypeState,
    operator_busy_hours: Dict[str, float],
    total_hours_base: float,
    pool: ResourcePool,
    abort_after: Optional[datetime],
    score_cache: Optional[SgsScoreCache],
    m_timeline: List[Tuple[datetime, datetime]],
    m_downtimes: List[Tuple[datetime, datetime]],
    m_busy: float,
    overlap_reuse: Optional[SlotOverlapReuse],
) -> Tuple[Optional[Tuple[Tuple[Any, ...], InternalSlotEstimate]], Optional[InternalSlotEstimate]]:
    def estimate_pair(abort_at: Optional[datetime]) -> InternalSlotEstimate:
        return estimate_internal_slot(
            calendar=calendar,
            op=op,
            batch=batch,
            machine_id=machine_id,
            operator_id=operator_id,
            base_time=base_time,
            prev_end=prev_end,
            machine_timeline=m_timeline,
            operator_timeline=operator_timeline.get(operator_id, []),
            end_dt_exclusive=end_dt_exclusive,
            machine_downtimes=m_downtimes,
            last_op_type_by_machine=last_op_type_by_machine,
            abort_after=abort_at,
            total_hours_base=total_hours_base,
            overlap_reuse=overlap_reuse,
        )

    estimate: Optional[InternalSlotEstimate] = None
    if score_cache is not None:
        # The SGS witness cache keeps abort-free estimates per pair. An abort-free estimate starting after
        # abort_after is exactly the pair the native early stop would have pruned: the start only grows
        # across avoidance hops, so the native probe aborts iff its final start exceeds abort_after.
        estimate = score_cache.pair_estimate(
            op=op, machine_id=machine_id, operator_id=operator_id, prev_end=prev_end,
            machine_timeline=machine_timeline, operator_timeline=operator_timeline, compute=lambda: estimate_pair(None),
        )
    if estimate is None:
        estimate = estimate_pair(abort_after)
    if estimate.abort_after_hit or (abort_after is not None and estimate.start_time > abort_after):
        return None, None
    if estimate.blocked_by_window:
        return None, estimate
    load_penalty = m_busy + operator_busy_hours.get(operator_id, 0.0)
    score = (estimate.end_time, estimate.changeover_penalty, load_penalty, pool.rank(operator_id, machine_id), machine_id, operator_id)
    return (score, estimate), None
