"""Coupled resource windows propose order decisions, never resource or time results.

OR-Tools scheduling LNS unions windows on different resources. Here a bounded
connected window follows the observed machine/operator queues and DAG edges.
Moving its operations as one block can cross a barrier that single insertions
cannot improve. SGS must still validate every proposed complete order.
"""
from __future__ import annotations

from collections import defaultdict

from core.algorithm_contracts.changeover_events import type_transition

from .repair_decisions import resource_timeline_groups

_MAX_JOINT_SIZE = 3
_INDEX_KEY = "joint_window_index"


class _WindowIndex:
    """Resource adjacency and machine switch pressure of one decoded reference, built once, O(n log n).

    The queues are the reference's real machine and operator timelines (``resource_timeline_groups``) under the
    run's seed and outside occupancies (its native preparation's): fixed work holds its resources too, and a point
    event holds none, though it keeps its row and DAG edges. Two mutable operations are resource neighbours only when
    they are adjacent on a real queue. A type switch between adjacent machine rows counts for each mutable side, so
    fixed work of another type between two mutable operations separates them and charges each with one switch.
    """

    def __init__(self, search, reference):
        self.positions = {op_id: rank for rank, op_id in enumerate(reference.order)}
        self.resources = {op_id: set() for op_id in self.positions}
        self.adjacent, self.switches = defaultdict(set), defaultdict(int)
        known = search.pool.prepared_parent_or_none(reference.candidate)
        if known is not None:
            timelines = known.resource_timeline_groups
        else:
            preparation = search.decode_session.native_preparation
            timelines = resource_timeline_groups(
                reference.candidate["results"],
                seed_occupancies_by_op_id=preparation.seed_occupancies_by_op_id,
                historical_occupancies=preparation.historical_occupancies,
            )
        for resource, queue in timelines.items():
            search._require_budget()
            self._link_queue(resource, queue)

    def _link_queue(self, resource, queue):
        """A switch needs two known type identities (``type_transition``)."""
        positions = self.positions
        for row in queue:
            if row.op_id in positions:
                self.resources[row.op_id].add(resource)
        machine = resource[0] == "machine_id"
        for left, right in zip(queue, queue[1:]):
            left_id, right_id = left.op_id, right.op_id
            if left_id in positions and right_id in positions:
                self.adjacent[left_id].add(right_id)
                self.adjacent[right_id].add(left_id)
            if machine and type_transition(left.op_type_id, right.op_type_id, left_id, right_id) == 1:
                for op_id in (left_id, right_id):
                    if op_id in positions:
                        self.switches[op_id] += 1


def _index_for(search, reference, features):
    index = features.get(_INDEX_KEY)
    if index is None:
        index = _WindowIndex(search, reference)
        features[_INDEX_KEY] = index
    return index


def _pressure(search, index, features, op_id):
    metric = search.metrics[op_id]
    signal = features["signals"][op_id]
    due_pressure = metric["due_pressure"]
    objective = search.report["objective_name"]
    if objective == "min_weighted_tardiness":
        weighted = metric["weighted_due_pressure"]
        factor = float(metric["priority_weight"])
        return -signal * factor, -weighted, -signal, -index.positions[op_id]
    if objective == "min_changeover":
        return -index.switches[op_id], -signal, -due_pressure, -index.positions[op_id]
    return -signal, -due_pressure, -metric["is_on_critical_path"], -index.positions[op_id]


def _related(search, index, op_id):
    positions = index.positions
    related = set(index.adjacent[op_id])
    related.update(other for other in search.parent.predecessors[op_id] if other in positions)
    related.update(other for other in search.parent.successors[op_id] if other in positions)
    return related


def _next_member(search, index, features, frontier, selected, related_by_op):
    resources = set().union(*(index.resources[op_id] for op_id in selected))

    def rank(op_id):
        novelty = len(index.resources[op_id] - resources)
        coupling = sum(op_id in neighbours for neighbours in related_by_op.values())
        return (-novelty, -coupling, _pressure(search, index, features, op_id))

    return min(frontier, key=rank)


def joint_removed(search, reference, removed, size, *, features):
    """Return at most ``size`` (and three) mutable, related operation ids.

    Call only for the large-instance resource-window generator with its bounded
    destruction size. A one-operation neighbourhood stays a one-operation window.
    """
    count = min(size, _MAX_JOINT_SIZE, len(reference.order) - 1)
    if count <= 0 or not removed:
        return ()
    index = _index_for(search, reference, features)
    seed = min(removed, key=lambda op_id: _pressure(search, index, features, op_id))
    selected, frontier = [seed], set()
    related_by_op = {}
    while len(selected) < count:
        search._require_budget()
        neighbours = _related(search, index, selected[-1])
        related_by_op[selected[-1]] = neighbours
        frontier.update(neighbours)
        frontier.difference_update(selected)
        if not frontier:
            break
        selected.append(_next_member(search, index, features, frontier, selected, related_by_op))
    return tuple(sorted(selected, key=index.positions.__getitem__))


def _selected_order(search, index, features, selected):
    """Topologically sort only the tiny relaxed set, pressure first."""
    pending, result = set(selected), []
    while pending:
        ready = [op_id for op_id in pending if not pending.intersection(search.parent.predecessors[op_id])]
        picked = min(ready, key=lambda op_id: _pressure(search, index, features, op_id))
        result.append(picked)
        pending.remove(picked)
    return tuple(result)


def _block_bounds(parent, selected, kept):
    positions = {op_id: rank for rank, op_id in enumerate(kept)}
    low, high = 0, len(kept)
    for op_id in selected:
        low = max(low, max((positions[previous] + 1 for previous in parent.predecessors[op_id]
                            if previous in positions), default=0))
        high = min(high, min((positions[following] for following in parent.successors[op_id]
                              if following in positions), default=len(kept)))
    return low, high


def joint_orders(search, reference, removed, *, features):
    """Propose up to two joint block moves; the kept order is never rearranged.

    The common insertion interval enforces every external DAG edge, while the
    small block's topological sort enforces its internal edges. If an untouched
    operation must stay between two selected operations there is no legal block;
    emit nothing and let ordinary insertions search that window instead.
    """
    if len(removed) < 2:
        return ()
    index = _index_for(search, reference, features)
    selected = set(removed)
    kept = tuple(op_id for op_id in reference.order if op_id not in selected)
    low, high = _block_bounds(search.parent, selected, kept)
    if low > high:
        return ()
    block = _selected_order(search, index, features, selected)
    first, last = min(index.positions[op_id] for op_id in selected), max(index.positions[op_id] for op_id in selected)
    window = search.limits.insertion_window
    targets = (max(low, min(first - window, high)), min(high, max(last - len(selected) + 1 + window, low)))
    result, seen = [], {reference.order}
    for target in targets:
        search._require_budget()
        order = kept[:target] + block + kept[target:]
        if order not in seen and _jointly_moved(order, selected, index.positions):
            result.append(order)
            seen.add(order)
    return tuple(result)


def _jointly_moved(order, selected, before):
    return sum(op_id in selected and before[op_id] != rank for rank, op_id in enumerate(order)) >= 2


__all__ = ["joint_orders", "joint_removed"]
