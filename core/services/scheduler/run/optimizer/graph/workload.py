"""Operation-local workload and precedence release estimates for graph features."""
from __future__ import annotations

import heapq
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Callable, Dict, List, NoReturn, Optional, Set, Tuple

from core.algorithm_contracts.value_domains import EXTERNAL, MERGED
from core.algorithm_runtime.piece_input import external_group_key
from core.errors import BusinessError, ErrorCode, ValidationError

if TYPE_CHECKING:
    from core.services.scheduler.run.optimizer.shared_budget import SharedSearchBudget


def operation_workload_signals(
    operations: Dict[int, Any], *, batches: Dict[str, Any],
    start_dt: datetime, graph_ready_context: Any,
    seed_results: List[Any], calendar_service: Any, work_buckets: Any,
    release_by_op_id: Dict[int, datetime],
    resource_candidates_for: Callable[[Any], Any],
    budget: SharedSearchBudget,
) -> Optional[Tuple[Dict[int, float], Dict[int, datetime]]]:
    """Count each reachable work bucket once; release follows longest predecessor path.

    These are gross precedence estimates, not a resource-feasible schedule. Fixed
    predecessors with seed evidence use their completion; other fixed work is
    already completed under the graph dispatch contract. ``release_by_op_id`` is each
    operation's own earliest start; the second result is each operation's estimated release.
    """
    if budget.clock() >= budget.deadline:
        return None
    buckets, members, work = work_buckets
    links, release = _bucket_releases(
        buckets, graph_ready_context["predecessor_op_ids_by_op_id"],
        start_dt, seed_results, release_by_op_id,
    )
    if budget.clock() >= budget.deadline:
        return None
    ordered = _topological_order(links)
    if not _advance_releases(
        operations, batches, members, work, links, release, ordered, calendar_service,
        resource_candidates_for=resource_candidates_for,
        budget=budget,
    ):
        return None
    burden = _remaining_burdens(work, links, ordered)
    return ({op_id: burden[bucket] for op_id, bucket in buckets.items()},
            {op_id: release[bucket] for op_id, bucket in buckets.items()})


def batch_ordering_workload_signals(operations, durations, *, start_dt: datetime, work_buckets):
    """Retain the established whole-batch ordering heuristic, using real work units.

    This is a candidate ordering signal, not a precedence release estimate. Piece
    quantities and external-group identities retain the current input contract. The
    second result places each operation after the batch work ordered before it.
    """
    buckets, _members, work = work_buckets
    by_batch: Dict[str, List[int]] = {}
    for op_id in durations:
        by_batch.setdefault(str(operations[op_id].batch_id), []).append(op_id)
    remaining, window_starts = {}, {}
    for ids in by_batch.values():
        ordered_buckets = dict.fromkeys(buckets[op_id] for op_id in sorted(ids))
        total = sum(work[bucket] for bucket in ordered_buckets)
        elapsed = 0.0
        starts = {}
        for op_id in sorted(ids, key=lambda key: (operations[key].seq, key)):
            bucket = buckets[op_id]
            if bucket not in starts:
                starts[bucket] = start_dt + timedelta(hours=elapsed)
                elapsed += work[bucket]
            window_starts[op_id] = starts[bucket]
        for op_id in ids:
            remaining[op_id] = total
    return remaining, window_starts


def build_work_buckets(operations, durations):
    buckets = {op_id: _work_bucket(operations[op_id], op_id) for op_id in durations}
    members: Dict[Tuple[str, ...], List[int]] = {}
    for op_id, bucket in buckets.items():
        members.setdefault(bucket, []).append(op_id)
    work = {}
    for bucket, ids in members.items():
        values = {durations[op_id] for op_id in ids}
        if len(values) != 1:
            _invalid("同一合并外协组的总工时不一致。")
        work[bucket] = values.pop()
    return buckets, members, work


def _bucket_releases(
    buckets: Dict[int, Tuple[str, ...]],
    predecessors: Dict[int, Set[int]], start_dt: datetime, seed_results: List[Any],
    release_by_op_id: Dict[int, datetime],
) -> Tuple[Dict[Tuple[str, ...], Set[Tuple[str, ...]]], Dict[Tuple[str, ...], datetime]]:
    links: Dict[Tuple[str, ...], Set[Tuple[str, ...]]] = {bucket: set() for bucket in buckets.values()}
    release = {bucket: start_dt for bucket in links}
    seed_ends = {item.op_id: item.end_time for item in seed_results}
    for op_id, bucket in buckets.items():
        release[bucket] = max(release[bucket], release_by_op_id[op_id])
        for parent in predecessors[op_id]:
            if parent in buckets and buckets[parent] != bucket:
                links[buckets[parent]].add(bucket)
            elif parent not in buckets:
                release[bucket] = max(release[bucket], seed_ends.get(parent, start_dt))
    return links, release


def _advance_releases(
    operations, batches, members, work, links, release, ordered, calendar_service,
    *, resource_candidates_for: Callable[[Any], Any], budget: SharedSearchBudget,
) -> bool:
    for bucket in ordered:
        if not links[bucket]:
            continue
        if budget.clock() >= budget.deadline:
            return False
        op = operations[members[bucket][0]]
        finish = _gross_finish(
            op, batches[str(op.batch_id)], release[bucket], work[bucket], calendar_service,
            resource_candidates_for=resource_candidates_for,
        )
        for child in links[bucket]:
            release[child] = max(release[child], finish)
    return True


def _remaining_burdens(work, links, ordered):
    # Python integer bitsets avoid copying a descendant set per operation.
    indexes = {bucket: index for index, bucket in enumerate(ordered)}
    reachable = {}
    burden = {}
    for bucket in reversed(ordered):
        bits = 1 << indexes[bucket]
        for child in links[bucket]:
            bits |= reachable[child]
        reachable[bucket] = bits
        if len(links[bucket]) == 1:
            total = work[bucket] + burden[next(iter(links[bucket]))]
        else:
            total = 0.0
            while bits:
                low = bits & -bits
                total += work[ordered[low.bit_length() - 1]]
                bits ^= low
        burden[bucket] = total
    return burden


def _work_bucket(op: Any, op_id: int) -> Tuple[str, ...]:
    # 排产输入构建保证合并外协组必带组身份。
    if op.source == EXTERNAL and op.ext_merge_mode == MERGED:
        return ("external",) + external_group_key(op)
    return ("operation", str(op_id))


def _topological_order(links):
    counts = {key: 0 for key in links}
    for children in links.values():
        for child in children:
            counts[child] += 1
    ready = [key for key, count in counts.items() if count == 0]
    heapq.heapify(ready)
    ordered = []
    while ready:
        key = heapq.heappop(ready)
        ordered.append(key)
        for child in links[key]:
            counts[child] -= 1
            if counts[child] == 0:
                heapq.heappush(ready, child)
    if len(ordered) != len(links):
        _invalid("工序特征前置关系包含环。")
    return ordered


def _gross_finish(
    op: Any,
    batch: Any,
    start: datetime,
    hours: float,
    calendar: Any,
    *,
    resource_candidates_for: Callable[[Any], Any],
) -> datetime:
    if op.source == EXTERNAL:
        return start + timedelta(hours=hours)
    operator_candidates: Tuple[Optional[str], ...]
    if op.operator_id is not None:
        operator_candidates = (op.operator_id,)
    else:
        eligible = resource_candidates_for(op).eligible_resources
        operator_candidates = eligible[1] if eligible is not None and eligible[1] else (None,)
    for operator_id in operator_candidates:
        try:
            return calendar.add_effective_hours(start, hours, priority=batch.priority, operator_id=operator_id)
        except BusinessError as exc:
            if exc.code != ErrorCode.CALENDAR_ERROR:
                raise
    return start


def _invalid(message: str) -> NoReturn:
    raise ValidationError(message, field="graph_ready_v2_features",
                          details={"reason": "graph_ready_bad_v2_workload"})
