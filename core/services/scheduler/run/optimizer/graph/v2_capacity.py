from __future__ import annotations

import math
from datetime import datetime, timedelta
from fractions import Fraction
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, List, Optional, Tuple

from core.algorithm_contracts.resource_occupancy import ResourceOccupancy
from core.algorithm_contracts.value_domains import INTERNAL

if TYPE_CHECKING:
    from core.algorithms.greedy.auto_assign import ResourceCandidates

_RESIDUAL_CAPACITY_MAX_WINDOW = timedelta(days=30)
_ResourceKey = Tuple[Optional[str], Optional[str], str, Optional[int]]
# A machine/operator pair's exact (window, residual) capacity hours, ``0 <= residual <= window``.
_Capacity = Tuple[Fraction, Fraction]


class FixedResourceBlockingFacts:
    """Fixed blocking spans and resource candidates owned by one captured feature input, across its windows.

    ``occupancies`` are the resource occupancies every decode holds before its first operation: the run's seed
    applications and its completed actual production outside the run, the spans ``prepare_run_state`` occupies on
    the decode timelines. They are indexed by resource once here.
    """

    def __init__(
        self,
        *,
        downtime_map: Dict[str, List[Tuple[datetime, datetime]]],
        occupancies: Iterable[ResourceOccupancy],
        resource_candidates_for: Callable[[Any], ResourceCandidates],
    ) -> None:
        self._downtime_map = downtime_map
        self._occupancies = _occupancies_by_resource_id(occupancies)
        self.resource_candidates_for = resource_candidates_for
        self._pairs: Dict[Tuple[str, str], List[Tuple[datetime, datetime]]] = {}
        self._window_capacities: Dict[Tuple[str, str, Any, datetime, datetime], _Capacity] = {}
        self._calendar_windows: Dict[Tuple[str, Any, datetime, datetime], Fraction] = {}
        self._machine_operators: Dict[_ResourceKey, Tuple[Tuple[str, Tuple[str, ...]], ...]] = {}

    def machine_operators(self, op: Any, *, candidates: ResourceCandidates) -> Tuple[Tuple[str, Tuple[str, ...]], ...]:
        """Each candidate machine with the non-empty operators that could staff ``op`` on it; a machine with no
        qualified operator drops out. A fixed operator keeps its own calendar even when the automatic pool is empty."""
        key = (op.machine_id, op.operator_id, op.op_type_id, candidates.op_id)
        if key not in self._machine_operators:
            fixed_operator = candidates.fixed_operator
            if fixed_operator:
                self._machine_operators[key] = tuple(
                    (machine_id, (fixed_operator,)) for machine_id in candidates.machines
                )
            else:
                pairs: List[Tuple[str, Tuple[str, ...]]] = []
                for machine_id in candidates.machines:
                    operator_ids = candidates.operators_for_machine(machine_id)
                    if not operator_ids:
                        continue
                    pairs.append((machine_id, operator_ids))
                self._machine_operators[key] = tuple(pairs)
        return self._machine_operators[key]

    def _resource_occupancies(self, kind: str, resource_id: str) -> List[Tuple[datetime, datetime]]:
        # _occupancies_by_resource_id always holds both kinds, keyed only by non-empty ids.
        return self._occupancies[kind].get(resource_id, [])

    def segments_for(self, machine_id: str, operator_id: str) -> List[Tuple[datetime, datetime]]:
        key = machine_id, operator_id
        if key not in self._pairs:
            self._pairs[key] = _merge_segments(
                self._downtime_map.get(machine_id, [])
                + self._resource_occupancies("machine", machine_id)
                + self._resource_occupancies("operator", operator_id)
            )
        return self._pairs[key]

    def window_capacity(self, key: Tuple[str, str, Any, datetime, datetime]) -> Optional[_Capacity]:
        return self._window_capacities.get(key)

    def remember_window_capacity(
        self, key: Tuple[str, str, Any, datetime, datetime], value: _Capacity
    ) -> _Capacity:
        self._window_capacities[key] = value
        return value

    def calendar_window_fraction(
        self,
        calendar_service: Any,
        start_dt: datetime,
        due_exclusive: datetime,
        *,
        priority: Any,
        operator_id: str,
    ) -> Fraction:
        key = (operator_id, priority, start_dt, due_exclusive)
        cached = self._calendar_windows.get(key)
        if cached is not None:
            return cached
        value = calendar_service.capacity_fraction_between(
            start_dt,
            due_exclusive,
            priority=priority,
            operator_id=operator_id,
        )
        self._calendar_windows[key] = value
        return value


def residual_capacity_for_operation(
    op: Any,
    *,
    batch: Any,
    start_dt: datetime,
    window_end: datetime,
    calendar_service: Any,
    prepared: FixedResourceBlockingFacts,
    resource_candidates: Optional[ResourceCandidates],
    machine_operators: Optional[Tuple[Tuple[str, Tuple[str, ...]], ...]],
) -> Dict[str, float]:
    if op.source != INTERNAL:
        return _capacity_payload(
            Fraction(0),
            Fraction(0),
            candidate_machine_count=0,
            resource_candidate_machine_count=0,
            bottleneck_machine_count=0,
        )
    assert resource_candidates is not None and machine_operators is not None
    machine_ids = resource_candidates.machines
    if not machine_ids or window_end <= start_dt:
        return _capacity_payload(
            Fraction(0),
            Fraction(0),
            candidate_machine_count=0,
            resource_candidate_machine_count=len(machine_ids),
            bottleneck_machine_count=1 if machine_ids else 0,
        )

    priority = batch.priority
    effective_candidate_machine_count = len(machine_operators)
    candidates = [
        _machine_residual_capacity(
            machine_id=machine_id,
            operator_ids=operator_ids,
            start_dt=start_dt,
            due_exclusive=window_end,
            priority=priority,
            calendar_service=calendar_service,
            prepared=prepared,
        )
        for machine_id, operator_ids in machine_operators
    ]
    if not candidates:
        # Every candidate machine needs an automatically chosen operator and has none qualified.
        return _capacity_payload(
            Fraction(0),
            Fraction(0),
            candidate_machine_count=0,
            resource_candidate_machine_count=len(machine_ids),
            bottleneck_machine_count=1,
        )
    window, residual = max(candidates, key=_capacity_rank)
    return _capacity_payload(
        window,
        residual,
        candidate_machine_count=effective_candidate_machine_count,
        resource_candidate_machine_count=len(machine_ids),
        bottleneck_machine_count=effective_candidate_machine_count,
    )


def residual_capacity_window_end(*, start_dt: datetime, due_exclusive: datetime) -> datetime:
    """The due end, cut at the residual-capacity horizon after ``start_dt``."""
    return min(due_exclusive, start_dt + _RESIDUAL_CAPACITY_MAX_WINDOW)


def bottleneck_on(*, bottleneck_score: float, residual_capacity_pressure: float, machine_count: int) -> float:
    if machine_count <= 0:
        return bottleneck_score
    return bottleneck_score + residual_capacity_pressure / math.sqrt(machine_count)


def _machine_residual_capacity(
    *,
    machine_id: str,
    operator_ids: Tuple[str, ...],
    start_dt: datetime,
    due_exclusive: datetime,
    priority: Any,
    calendar_service: Any,
    prepared: FixedResourceBlockingFacts,
) -> _Capacity:
    operator_payloads = [
        _machine_operator_residual_capacity(
            machine_id=machine_id,
            operator_id=operator_id,
            start_dt=start_dt,
            due_exclusive=due_exclusive,
            priority=priority,
            calendar_service=calendar_service,
            prepared=prepared,
        )
        for operator_id in operator_ids
    ]
    return max(operator_payloads, key=_capacity_rank)


def _machine_operator_residual_capacity(
    *,
    machine_id: str,
    operator_id: str,
    start_dt: datetime,
    due_exclusive: datetime,
    priority: Any,
    calendar_service: Any,
    prepared: FixedResourceBlockingFacts,
) -> _Capacity:
    cache_key = (machine_id, operator_id, priority, start_dt, due_exclusive)
    cached = prepared.window_capacity(cache_key)
    if cached is not None:
        return cached
    window = prepared.calendar_window_fraction(
        calendar_service,
        start_dt,
        due_exclusive,
        priority=priority,
        operator_id=operator_id,
    )
    blocked = _blocked_capacity_fraction(
        calendar_service,
        start_dt,
        due_exclusive,
        prepared.segments_for(machine_id, operator_id),
        priority=priority,
        operator_id=operator_id,
        prepared=prepared,
    )
    return prepared.remember_window_capacity(cache_key, (window, window - blocked))


def _capacity_payload(
    window: Fraction,
    residual: Fraction,
    *,
    candidate_machine_count: int,
    resource_candidate_machine_count: int,
    bottleneck_machine_count: int,
) -> Dict[str, float]:
    """The exact capacity hours (``0 <= residual <= window``) leave this payload as floats: the pressure is the
    window share the fixed blocking takes; without window capacity it is full exactly when a machine is a candidate."""
    if window > 0:
        pressure = float(1 - residual / window)
    else:
        pressure = 1.0 if resource_candidate_machine_count > 0 else 0.0
    return {
        "residual_capacity_window_hours": float(window),
        "residual_capacity_pressure": pressure,
        "candidate_machine_count": candidate_machine_count,
        "bottleneck_machine_count": bottleneck_machine_count,
    }


def _capacity_rank(item: _Capacity) -> Tuple[Fraction, Fraction, Fraction]:
    window, residual = item
    ratio = residual / window if window > 0 else Fraction(0)
    return (ratio, residual, window)


def _occupancies_by_resource_id(
    occupancies: Iterable[ResourceOccupancy],
) -> Dict[str, Dict[str, List[Tuple[datetime, datetime]]]]:
    # A seed occupancy may leave its machine or operator empty; an outside occupancy always names both.
    out: Dict[str, Dict[str, List[Tuple[datetime, datetime]]]] = {"machine": {}, "operator": {}}
    for occ in occupancies:
        span = (occ.start_time, occ.end_time)
        if occ.machine_id:
            out["machine"].setdefault(occ.machine_id, []).append(span)
        if occ.operator_id:
            out["operator"].setdefault(occ.operator_id, []).append(span)
    return out


def _merge_segments(segments: Iterable[Tuple[datetime, datetime]]) -> List[Tuple[datetime, datetime]]:
    """Merge already valid positive spans from the fixed blocking preparation."""
    normalized = sorted(segments, key=lambda item: item[0])
    merged: List[Tuple[datetime, datetime]] = []
    for start, end in normalized:
        if not merged or start > merged[-1][1]:
            merged.append((start, end))
            continue
        prev_start, prev_end = merged[-1]
        if end > prev_end:
            merged[-1] = (prev_start, end)
    return merged


def _blocked_capacity_fraction(
    calendar_service: Any,
    start_dt: datetime,
    end_dt: datetime,
    segments: Iterable[Tuple[datetime, datetime]],
    *,
    priority: Any,
    operator_id: str,
    prepared: FixedResourceBlockingFacts,
) -> Fraction:
    total = Fraction(0)
    for block_start, block_end in segments:
        if block_start >= end_dt:
            break
        overlap_start = max(start_dt, block_start)
        overlap_end = min(end_dt, block_end)
        if overlap_end <= overlap_start:
            continue
        total += prepared.calendar_window_fraction(
            calendar_service,
            overlap_start,
            overlap_end,
            priority=priority,
            operator_id=operator_id,
        )
    return total


__all__ = [
    "FixedResourceBlockingFacts",
    "residual_capacity_window_end",
    "bottleneck_on",
    "residual_capacity_for_operation",
]
