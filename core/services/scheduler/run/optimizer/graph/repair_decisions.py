from __future__ import annotations

import heapq
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable, Dict, FrozenSet, Iterator, List, Mapping, Optional, Tuple

from core.algorithm_contracts.changeover_events import type_transition
from core.algorithm_contracts.resource_occupancy import ResourceOccupancy
from core.algorithm_contracts.types import OpForScheduleAlgo, ScheduleResult
from core.algorithm_contracts.value_domains import INTERNAL
from core.algorithms.greedy.dispatch.sgs_graph import graph_priority_key_map
from core.services.scheduler.run.optimizer.neighborhood_move_support import resource_occupancy_rows

if TYPE_CHECKING:
    from core.algorithms.greedy.dispatch.sgs_priority_keys import ValidatedGraphPriorityKeys
    from core.algorithms.greedy.schedule_preparation import NativeSchedulePreparation


@dataclass(frozen=True)
class RepairDecision:
    """One explicit priority decision, always generated from a prepared decoded parent.

    Batch moves, operation moves and resource moves all derive from the parent's own
    decoded facts and qualified pairs, so a decision carries no separate admission.
    """

    batch_order: Tuple[str, ...]
    operation_order: Tuple[int, ...]
    resource_overrides: Tuple[Tuple[int, str, str], ...]


@dataclass(frozen=True)
class PreparedRepairScope:
    operations_by_id: Dict[int, Any]
    mutable_operation_ids: FrozenSet[int]
    mutable_batch_ids: FrozenSet[str]
    predecessors: Dict[int, set]
    successors: Dict[int, set]
    changeable_op_ids: FrozenSet[int]
    changeable_operations: Tuple[Any, ...]
    sorted_resource_pairs_for: Callable[[Any], Tuple[Tuple[str, str], ...]]
    # The run's seed occupancies and outside occupancies: a decoded parent's resource timelines hold them.
    seed_occupancies_by_op_id: Mapping[int, Tuple[ResourceOccupancy, ...]]
    historical_occupancies: Tuple[ResourceOccupancy, ...]


@dataclass(frozen=True)
class RepairParentPreparation:
    operations_by_id: Dict[int, Any]
    mutable_batch_ids: FrozenSet[str]
    decoded_rows: Dict[int, Any]
    current_resources: Dict[int, Tuple[Optional[str], Optional[str]]]
    predecessors: Dict[int, set]
    successors: Dict[int, set]
    operation_order: Tuple[int, ...]
    operation_ranks: Dict[int, int]
    resource_timeline_groups: Dict[Tuple[str, str], List[ScheduleResult]]
    batch_end_times: Dict[str, datetime]
    changeovers_by_batch: Dict[str, float]
    latest_end_time: Optional[datetime]
    inherited_resources: Tuple[Tuple[int, str, str], ...]
    decoded_batch_order: Tuple[str, ...]
    scope: PreparedRepairScope


def prepare_repair_scope(
    operations_by_id: Dict[int, Any], preparation: NativeSchedulePreparation,
) -> PreparedRepairScope:
    """``operations_by_id`` indexes exactly the preparation topology's schedulable operations (the decode
    session's ``operations_by_id``); the index and the topology's id set are shared, not rebuilt. Qualified
    pairs, seed occupancies and outside occupancies are the preparation's."""
    operations = operations_by_id.values()
    topology = preparation.graph_topology()
    mutable = topology.schedulable_ids
    mutable_batches = frozenset(op.batch_id for op in operations)
    predecessors = {op_id: set(topology.predecessors[op_id]) & mutable for op_id in mutable}
    successors = {op_id: set(topology.successors[op_id]) & mutable for op_id in mutable}
    changeable_operations = tuple(op for op in operations if _can_change_resources(op))
    changeable_op_ids = frozenset(op.id for op in changeable_operations)
    return PreparedRepairScope(
        operations_by_id=operations_by_id,
        mutable_operation_ids=mutable,
        mutable_batch_ids=mutable_batches,
        predecessors=predecessors,
        successors=successors,
        changeable_op_ids=changeable_op_ids,
        changeable_operations=changeable_operations,
        sorted_resource_pairs_for=preparation.sorted_qualified_resource_pairs,
        seed_occupancies_by_op_id=preparation.seed_occupancies_by_op_id,
        historical_occupancies=preparation.historical_occupancies,
    )


def prepare_repair_parent(
    candidate: Dict[str, Any],
    *,
    scope: PreparedRepairScope,
) -> RepairParentPreparation:
    """Prepare the decoded parent's static facts once from the shared repair scope; basis-specific signals remain separate."""
    by_id = scope.operations_by_id
    mutable = scope.mutable_operation_ids
    mutable_batches = scope.mutable_batch_ids
    rows = _decoded_rows(candidate, by_id)
    current = {op_id: (row.machine_id, row.operator_id) for op_id, row in rows.items()}
    inherited = _inherited_resource_rows(current, changeable_op_ids=scope.changeable_op_ids)
    timelines_by_resource = resource_timeline_groups(
        candidate["results"], seed_occupancies_by_op_id=scope.seed_occupancies_by_op_id,
        historical_occupancies=scope.historical_occupancies,
    )
    batch_ends = {}
    for row in candidate["results"]:
        batch_ends[row.batch_id] = max(batch_ends.get(row.batch_id, row.end_time), row.end_time)
    changeovers = _batch_changeovers(timelines_by_resource, mutable_batches)
    predecessors: Dict[int, set] = {}
    successors: Dict[int, set] = scope.successors
    order: Tuple[int, ...] = ()
    if mutable and set(rows) == mutable:
        predecessors = scope.predecessors
        order = decoded_topological_order(rows, predecessors, successors)
    return RepairParentPreparation(
        operations_by_id=by_id, mutable_batch_ids=mutable_batches,
        decoded_rows=rows, current_resources=current, predecessors=predecessors,
        successors=successors, operation_order=order,
        operation_ranks={op_id: index for index, op_id in enumerate(order)},
        resource_timeline_groups=timelines_by_resource,
        batch_end_times=batch_ends, changeovers_by_batch=changeovers,
        latest_end_time=max((row.end_time for row in rows.values()), default=None),
        inherited_resources=inherited, decoded_batch_order=candidate["decoded_batch_order"],
        scope=scope,
    )


def decoded_topological_order(
    rows: Dict[int, Any], predecessors: Dict[int, set], successors: Dict[int, set],
) -> Tuple[int, ...]:
    pending = {op_id: len(parents) for op_id, parents in predecessors.items()}
    ready = [(rows[op_id].start_time, rows[op_id].end_time, op_id) for op_id, count in pending.items() if not count]
    heapq.heapify(ready)
    order = []
    while ready:
        _, _, op_id = heapq.heappop(ready)
        order.append(op_id)
        for child in successors[op_id]:
            pending[child] -= 1
            if not pending[child]:
                heapq.heappush(ready, (rows[child].start_time, rows[child].end_time, child))
    return tuple(order)


def resource_timeline_groups(
    results: List[ScheduleResult], *, seed_occupancies_by_op_id: Mapping[int, Tuple[ResourceOccupancy, ...]],
    historical_occupancies: Tuple[ResourceOccupancy, ...],
) -> Dict[Tuple[str, str], List[ScheduleResult]]:
    """Each machine's and operator's timeline of the results' resource time (``resource_occupancy_rows``): rows
    that each last a positive time, so a point event is on no timeline and adjacent rows are real neighbours."""
    timelines: Dict[Tuple[str, str], List[ScheduleResult]] = defaultdict(list)
    for row in resource_occupancy_rows(
            results, seed_occupancies_by_op_id=seed_occupancies_by_op_id, historical_occupancies=historical_occupancies):
        for field, resource in (("machine_id", row.machine_id), ("operator_id", row.operator_id)):
            if resource is not None:
                timelines[(field, resource)].append(row)
    return {key: sorted(rows, key=lambda row: (row.start_time, row.end_time, row.op_id))
            for key, rows in sorted(timelines.items())}


def _batch_changeovers(timelines: Dict[Tuple[str, str], List[Any]], batches: FrozenSet[str]) -> Dict[str, float]:
    counts: Dict[str, float] = {}
    for (kind, _resource), rows in timelines.items():
        if kind != "machine_id":
            continue
        for previous, row in zip(rows, rows[1:]):
            if type_transition(previous.op_type_id, row.op_type_id, previous.op_id, row.op_id) == 1:
                for changed in (previous, row):
                    if changed.batch_id in batches:
                        counts[changed.batch_id] = counts.get(changed.batch_id, 0.0) + 1.0
    return counts


def repair_decision_inputs(
    decision: RepairDecision, prepared_parent: RepairParentPreparation,
) -> Tuple[ValidatedGraphPriorityKeys, Dict[int, Tuple[str, str]]]:
    """The decision's admitted priority keys and resource overrides, read from its prepared parent's facts."""
    overrides = {op_id: (machine, operator) for op_id, machine, operator in decision.resource_overrides}
    ranks = {batch: float(index) for index, batch in enumerate(decision.batch_order)}
    by_id = prepared_parent.operations_by_id
    if decision.operation_order:
        keys = {op_id: (float(rank), ranks[by_id[op_id].batch_id]) for rank, op_id in enumerate(decision.operation_order)}
    else:
        keys = {op_id: (ranks[op.batch_id],) for op_id, op in by_id.items()}
    return graph_priority_key_map(keys), overrides


# Resource moves offered per decoded parent.
_MAX_RESOURCE_DECISIONS = 8


def iter_resource_decisions(
    *, batch_order: Tuple[str, ...], operation_order: Tuple[int, ...],
    prepared_parent: RepairParentPreparation,
) -> Iterator[RepairDecision]:
    """Yield bounded one-operation moves from a prepared decoded parent, preserving its accepted overrides."""
    current = prepared_parent.current_resources
    inherited = {op_id: (machine, operator) for op_id, machine, operator in prepared_parent.inherited_resources}
    scope = prepared_parent.scope
    generated = 0
    for op in scope.changeable_operations:
        if not all(current[op.id]):
            continue  # A point event without a selected pair does not introduce resources.
        for pair in scope.sorted_resource_pairs_for(op):
            if pair == current[op.id]:
                continue
            overrides = dict(inherited)
            overrides[op.id] = pair
            rows = tuple((op_id, values[0], values[1]) for op_id, values in sorted(overrides.items()))
            yield RepairDecision(batch_order, operation_order, rows)
            generated += 1
            if generated >= _MAX_RESOURCE_DECISIONS:
                return


def _inherited_resource_rows(current, *, changeable_op_ids: FrozenSet[int]):
    return tuple(
        (op_id, machine, operator)
        for op_id, (machine, operator) in sorted(current.items())
        if op_id in changeable_op_ids and machine and operator
    )


def _can_change_resources(op: OpForScheduleAlgo) -> bool:
    return op.source == INTERNAL and not (op.machine_id and op.operator_id)


def _decoded_rows(candidate: Dict[str, Any], by_id: Dict[int, OpForScheduleAlgo]) -> Dict[int, Any]:
    return {
        result.op_id: result
        for result in candidate["results"]
        if result.op_id in by_id
    }
