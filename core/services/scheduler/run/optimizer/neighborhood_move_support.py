from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Tuple

from core.algorithm_contracts.changeover_events import type_transition
from core.algorithm_contracts.resource_occupancy import ResourceOccupancy
from core.algorithm_contracts.resource_pool import ResourcePool
from core.algorithm_contracts.types import ScheduleResult
from core.algorithms.evaluation_completion import PreparedBatchDue

_UNSET = object()


def resource_occupancy_rows(
    results: Iterable[ScheduleResult],
    *,
    seed_occupancies_by_op_id: Mapping[int, Tuple[ResourceOccupancy, ...]],
    historical_occupancies: Tuple[ResourceOccupancy, ...],
) -> Iterator[ScheduleResult]:
    """The resource time of a decoded result list as rows, as every decode holds it (``prepare_run_state``).

    A seed holds exactly its prepared occupancies: one row per actual positive segment, on that segment's own
    machine and operator, and none for a point or external seed. Every other row holds itself while it lasts: a
    zero-length (point) row holds no resource time, as ``occupy_resource`` never enters it into a decode timeline,
    so it yields no row here and neither separates nor switches its timed neighbours. The run's outside
    occupancies follow as read-only rows outside every batch (``batch_id`` ""): they load their machine and
    operator and set the machine's current type, but name no batch to move. Every yielded row lasts a positive time.
    """
    for row in results:
        occupancies = seed_occupancies_by_op_id.get(row.op_id)
        if occupancies is not None:
            for occ in occupancies:
                # An occupancy names an absent resource "" (clean_resource_id); a result row names it None.
                yield replace(row, start_time=occ.start_time, end_time=occ.end_time,
                              machine_id=occ.machine_id or None, operator_id=occ.operator_id or None)
        elif row.end_time > row.start_time:
            yield row
    for occ in historical_occupancies:
        # An outside occupancy always names both its resources (scan_outside_execution).
        yield ScheduleResult(op_id=occ.op_id, op_code="", batch_id="", seq=0, machine_id=occ.machine_id,
                             operator_id=occ.operator_id, start_time=occ.start_time, end_time=occ.end_time,
                             op_type_name=occ.op_type_name, op_type_id=occ.op_type_id)


def _latest_result(results: List[Any]) -> Optional[Any]:
    # Decoded rows carry their batch id, sequence and end time (ScheduleResult, schedule_seed_contracts).
    return max(results, key=lambda row: (row.end_time, row.batch_id, row.seq), default=None)


def _most_tardy_batch(
    *,
    finish_by_batch_rows: Mapping[str, datetime],
    due_batches: Tuple[PreparedBatchDue, ...],
) -> Optional[str]:
    best: Optional[Tuple[str, float]] = None
    for batch_due in due_batches:
        bid, due_end = batch_due.batch_id, batch_due.due_exclusive
        finish_time = finish_by_batch_rows.get(bid)
        if due_end is None or finish_time is None:
            continue
        if finish_time < due_end:
            continue
        tardiness = max((finish_time - due_end).total_seconds() / 3600.0, 0.0)
        if best is None or (tardiness, bid) > (best[1], best[0]):
            best = (bid, float(tardiness))
    return best[0] if best is not None else None


def _earliest_due_pressure_batch(
    *,
    finish_by_batch_rows: Mapping[str, datetime],
    due_batches: Tuple[PreparedBatchDue, ...],
) -> str:
    best: Optional[Tuple[datetime, str]] = None
    for batch_due in due_batches:
        bid, due_end = batch_due.batch_id, batch_due.due_exclusive
        if due_end is None:
            continue
        finish_time = finish_by_batch_rows.get(bid)
        if finish_time is not None and finish_time < due_end:
            continue
        # due_exclusive strictly preserves date order, so this picks the same batch as (due_date, bid).
        key = (due_end, bid)
        if best is None or key < best:
            best = key
    return best[1] if best is not None else ""


def _group_by_machine(rows: Iterable[ScheduleResult]) -> Dict[str, List[ScheduleResult]]:
    """Machine timelines in the order their machines first appear; each keeps its rows' order."""
    grouped: Dict[str, List[ScheduleResult]] = {}
    for row in rows:
        if row.machine_id is not None:
            grouped.setdefault(row.machine_id, []).append(row)
    return grouped


def _bottleneck_from_groups(grouped: Dict[str, List[Any]]) -> List[Any]:
    """The batch rows of the busiest machine that has any: outside occupancies load a machine, never name a batch."""
    batch_rows = {mid: [row for row in rows if row.batch_id] for mid, rows in grouped.items()}
    movable = [mid for mid, rows in batch_rows.items() if rows]
    if not movable:
        return []
    machine_id = max(movable, key=lambda mid: (_busy_hours(grouped[mid]), len(grouped[mid]), mid))
    return batch_rows[machine_id]


def _busy_hours(rows: List[ScheduleResult]) -> float:
    # Every resource row lasts a positive time (resource_occupancy_rows).
    total = 0.0
    for row in rows:
        total += (row.end_time - row.start_time).total_seconds() / 3600.0
    return total


def _changeover_from_groups(grouped: Dict[str, List[Any]]) -> Optional[Tuple[Any, Any]]:
    for rows in grouped.values():
        previous = None
        previous_type = ""
        for row in sorted(rows, key=result_time_key):
            # A point event is no resource row (resource_occupancy_rows); an unknown type separates its neighbours.
            current_type = op_type(row)
            # An outside occupancy sets the machine's type but is no batch the move could reorder.
            if (previous is not None and previous.batch_id and row.batch_id
                    and type_transition(previous_type, current_type, previous.op_id, row.op_id) == 1):
                return previous, row
            previous, previous_type = row, current_type
    return None


class LocalSearchResultFacts:
    """Lazy facts of one decoded result list for ordinary local-search neighbourhood moves.

    ``due_batches`` are the run's prepared evaluation due facts (every batch; ``due_exclusive`` is ``None``
    for no or an invalid due date), and ``finish_by_batch`` comes from the candidate's evaluation metrics.
    Machine facts read the results' resource time (``resource_occupancy_rows``) under the run's seed occupancies
    and outside occupancies (its native preparation's).
    """

    def __init__(
        self,
        results: List[Any],
        *,
        due_batches: Tuple[PreparedBatchDue, ...],
        finish_by_batch: Mapping[str, datetime],
        seed_occupancies_by_op_id: Mapping[int, Tuple[ResourceOccupancy, ...]],
        historical_occupancies: Tuple[ResourceOccupancy, ...],
    ) -> None:
        self.results = results
        self.due_batches = due_batches
        self.finish_by_batch = finish_by_batch
        self.seed_occupancies_by_op_id = seed_occupancies_by_op_id
        self.historical_occupancies = historical_occupancies
        self._latest_row: Any = _UNSET
        self._most_tardy_batch_id: Any = _UNSET
        self._earliest_due_pressure_batch_id: Any = _UNSET
        self._machine_groups: Any = _UNSET
        self._bottleneck_latest_row: Any = _UNSET
        self._changeover_pair: Any = _UNSET

    def latest_row(self) -> Optional[Any]:
        if self._latest_row is _UNSET:
            self._latest_row = _latest_result(self.results)
        return self._latest_row

    def most_tardy_batch_id(self) -> Optional[str]:
        if self._most_tardy_batch_id is _UNSET:
            self._most_tardy_batch_id = _most_tardy_batch(
                finish_by_batch_rows=self.finish_by_batch, due_batches=self.due_batches,
            )
        return self._most_tardy_batch_id

    def earliest_due_pressure_batch_id(self) -> str:
        if self._earliest_due_pressure_batch_id is _UNSET:
            self._earliest_due_pressure_batch_id = _earliest_due_pressure_batch(
                finish_by_batch_rows=self.finish_by_batch, due_batches=self.due_batches,
            )
        return self._earliest_due_pressure_batch_id

    def _grouped_by_machine(self) -> Dict[str, List[Any]]:
        if self._machine_groups is _UNSET:
            self._machine_groups = _group_by_machine(resource_occupancy_rows(
                self.results, seed_occupancies_by_op_id=self.seed_occupancies_by_op_id,
                historical_occupancies=self.historical_occupancies,
            ))
        return self._machine_groups

    def bottleneck_latest_row(self) -> Optional[Any]:
        if self._bottleneck_latest_row is _UNSET:
            self._bottleneck_latest_row = _latest_result(_bottleneck_from_groups(self._grouped_by_machine()))
        return self._bottleneck_latest_row

    def changeover_pair(self) -> Optional[Tuple[Any, Any]]:
        if self._changeover_pair is _UNSET:
            self._changeover_pair = _changeover_from_groups(self._grouped_by_machine())
        return self._changeover_pair


def result_time_key(row: Any) -> Tuple[datetime, datetime, int]:
    return (
        row.start_time,
        row.end_time,
        row.op_id,
    )


def op_type(result: Any) -> str:
    return result.op_type_id or ""


def pick_resource_pair(pool: ResourcePool) -> Optional[Tuple[str, str, int]]:
    operators_by_machine = pool.operators_by_machine
    for machine_id in sorted(operators_by_machine, key=str):
        operators = operators_by_machine[machine_id]
        if len(operators) < 2:
            continue
        for operator_id in reversed(operators):
            # 排名都是 build_resource_pool 算出的整数，邻域降级覆盖为 -1；没有排名的人机对与自动派工同口径（ResourcePool.rank）。
            rank = pool.rank(operator_id, machine_id)
            if rank > -1:
                return operator_id, machine_id, rank
    return None


__all__ = [
    "LocalSearchResultFacts",
    "pick_resource_pair",
    "resource_occupancy_rows",
]
