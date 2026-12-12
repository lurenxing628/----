"""Shared source predecessor graph and unarranged started successor topology for trial drafts."""

from __future__ import annotations

from datetime import datetime
from itertools import chain
from typing import (
    AbstractSet,
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from core.services.workbench.facts.trial_source_candidate import CandidateTrialSource
from core.services.workbench.run.schedule_row_constraints import merged_external_group_key

from .occupancy import ReportedExecution
from .piece_scope import predecessor_refs, split_batch_work

GroupKey = Tuple[Any, Any, Any]


class UnarrangedStartedNode(NamedTuple):
    """One participating unarranged source operation that has already started in live production."""

    operation_ref: str
    op_id: int
    batch_id: str
    piece_id: Optional[str]
    seq: int
    op_type_name: str
    predecessor_operation_refs: Tuple[str, ...]
    first_actual_start: datetime


class AncestorBound(NamedTuple):
    """Latest known predecessor completion lower bound carried through the source graph."""

    finish: datetime
    task_ref: Optional[str]


class DraftPredecessorTopology(NamedTuple):
    """Outside completions, full-graph merged external group keys, active task refs, inactive predecessors, and
    resolved predecessor lower bounds keyed by ``(pred_ref, target_group)`` for one draft precedence evaluation."""

    outside_completed_ends: Mapping[str, datetime]
    bounds: Mapping[Tuple[str, Optional[GroupKey]], AncestorBound]
    group_keys: Mapping[str, Optional[GroupKey]]
    task_refs: Mapping[str, str]
    inactive_predecessors: Mapping[str, Optional[str]]


def source_group_keys(
    origin,
    all_rows: Sequence[Mapping[str, Any]],
) -> Dict[str, Optional[GroupKey]]:
    """Merged external group key ``(batch_id, group_ref, piece_id)`` (or None) for every draft row (active or
    inactive background) and every unarranged source member whose existing ``origin`` external contexts prove a
    merged group."""
    keys: Dict[str, Optional[GroupKey]] = {
        row["operation_ref"]: merged_external_group_key(row["original"]) for row in all_rows
    }
    unarranged_external: List[Tuple[str, Mapping[str, Any]]] = []
    for op_ref, member in origin.unarranged.items():
        op = member["operation"]
        if op["source"] == "external":
            unarranged_external.append((op_ref, op))
        else:
            keys[op_ref] = None
    if not unarranged_external:
        return keys
    if isinstance(origin.source, CandidateTrialSource):
        contexts: Mapping[int, Mapping[str, Any]] = origin.source.facts.external_contexts
    else:
        contexts = {row["operation_id"]: row for row in origin.tables["BatchExternalContexts"]}
    for op_ref, op in unarranged_external:
        ctx = contexts.get(op["id"])
        if ctx is not None and ctx["merge_mode"] == "merged" and ctx["group_ref"] is not None:
            keys[op_ref] = (op["batch_id"], ctx["group_ref"], op["piece_id"])
        else:
            keys[op_ref] = None
    return keys


def source_predecessors(origin) -> Tuple[Dict[int, List[str]], List[Dict[str, Any]]]:
    """Derive original predecessor operation refs for every source batch member (``origin.batches`` + ``origin.operations``).

    A split batch (one with any piece operation) derives its split/merge stages via ``piece_scope.split_batch_work``
    (a broken batch is reported once and its operations keep no predecessor edges); a plain batch chains its members in
    ``seq`` order. Only split-batch problems belonging to participating batches enter ``problems``.
    """
    members = {
        batch["batch_id"]: (origin.operations[batch["batch_id"]], batch["quantity"])
        for batch in origin.batches.values()
    }
    split = {
        batch_id: item
        for batch_id, item in members.items()
        if any(op["piece_id"] is not None for op in item[0])
    }
    works, problems = split_batch_work(split)
    problems = [item for item in problems if item["batch_id"] in origin.participating_batch_ids]
    previous = predecessor_refs(chain.from_iterable(works.values()), origin.refs_by_op_id)
    for batch_id, (operations, _quantity) in members.items():
        if batch_id not in split:
            ordered = sorted(operations, key=lambda op: op["seq"])
            for left, right in zip(ordered, ordered[1:]):
                previous[right["id"]] = [origin.refs_by_op_id[left["id"]]]
    return previous, problems


def source_predecessors_by_ref(
    origin,
    predecessors_by_op_id: Mapping[int, Sequence[str]],
    *,
    batch_id: Optional[str] = None,
) -> Dict[str, Tuple[str, ...]]:
    """Map source operation refs to their direct predecessor operation refs (whole origin or one batch)."""
    refs_by_op_id = origin.refs_by_op_id
    if batch_id is None:
        return {refs_by_op_id[op_id]: tuple(preds) for op_id, preds in predecessors_by_op_id.items()}
    return {
        refs_by_op_id[op["id"]]: tuple(predecessors_by_op_id.get(op["id"], ()))
        for op in origin.operations[batch_id]
    }


def outside_completed_ends_for(
    op_refs: Iterable[str],
    reported: Mapping[str, ReportedExecution],
    *,
    in_draft: AbstractSet[str],
) -> Dict[str, datetime]:
    """The confirmed finishes (``ReportedExecution.confirmed_finish``) of the distinct ``op_refs`` outside ``in_draft``
    already complete in ``reported``."""
    ends: Dict[str, datetime] = {}
    for op_ref in op_refs:
        if op_ref not in in_draft:
            finish = reported[op_ref].confirmed_finish
            if finish is not None:
                ends[op_ref] = finish
    return ends


def _better_bound(left: Optional[AncestorBound], right: Optional[AncestorBound]) -> Optional[AncestorBound]:
    if right is None:
        return left
    if left is None or right.finish > left.finish:
        return right
    if right.finish == left.finish and left.task_ref is None and right.task_ref is not None:
        return right
    return left


def draft_predecessor_topology(
    origin,
    rows: Sequence[Mapping[str, Any]],
    trial_rows: Mapping[str, Any],
    reported: Mapping[str, ReportedExecution],
    *,
    unarranged_started: Sequence[UnarrangedStartedNode],
    inactive_rows: Sequence[Mapping[str, Any]],
    inactive_unarranged: Iterable[str],
    get_predecessors: Callable[[], Mapping[int, Sequence[str]]],
    group_keys: Mapping[str, Optional[GroupKey]],
) -> DraftPredecessorTopology:
    """Resolve outside completions, merged external group keys, active task refs, inactive predecessors, and unified
    predecessor lower bounds for every direct edge ``(pred_ref, target_group)`` of ``rows`` and ``unarranged_started``.

    Same-group edges pass through to external ancestors entering ``target_group``; cross-group edges whose
    predecessor belongs to a merged external group ``G`` take the latest bound over every reachable evidenced member
    of ``G`` (scheduled row or outside confirmed completion) and ancestors entering ``G`` (preferring a non-None
    ``task_ref``, and keeping the direct predecessor's ``task_ref`` on ties); non-grouped arranged rows and outside
    completions yield their own finish, while unarranged unfinished gaps pass through to upstream ancestors.
    """
    finishes = {row["operation_ref"]: trial_rows[row["operation_ref"]].finish for row in rows}
    task_refs = {row["operation_ref"]: row["task_ref"] for row in rows}
    inactive_predecessors: Dict[str, Optional[str]] = {ref: None for ref in origin.exited_refs}
    for ref in inactive_unarranged:
        inactive_predecessors[ref] = None
    for row in inactive_rows:
        inactive_predecessors[row["operation_ref"]] = row["task_ref"]
    # 草稿外工序的已确认完工各读一次（``ReportedExecution.confirmed_finish``），读到的有无都记下：分件共享的前序
    # 和穿透到的祖先不再重读同一份执行投影。
    outside_ends: Dict[str, datetime] = {}
    probed: Set[str] = set()

    def _outside_finish(op_ref: str) -> Optional[datetime]:
        if op_ref not in probed:
            probed.add(op_ref)
            finish = reported[op_ref].confirmed_finish
            if finish is not None:
                outside_ends[op_ref] = finish
        return outside_ends.get(op_ref)

    bounds: Dict[Tuple[str, Optional[GroupKey]], AncestorBound] = {}
    queries: Set[Tuple[str, Optional[GroupKey]]] = set()

    def _collect_edge(pred_ref: str, target_group: Optional[GroupKey]) -> None:
        """Classify one direct edge ``(pred_ref, target_group)`` once: a non-grouped predecessor arranged in the draft
        or completed outside it bounds the edge directly; every other one is resolved over the source graph."""
        key = (pred_ref, target_group)
        if key in bounds or key in queries:
            return
        outside_end = None if pred_ref in finishes else _outside_finish(pred_ref)
        if group_keys[pred_ref] is not None:
            queries.add(key)
        elif pred_ref in finishes:
            bounds[key] = AncestorBound(finishes[pred_ref], task_refs[pred_ref])
        elif outside_end is not None:
            bounds[key] = AncestorBound(outside_end, None)
        else:
            queries.add(key)

    for row in rows:
        target_group = group_keys[row["operation_ref"]]
        for pred_ref in row["original"]["predecessor_operation_refs"]:
            _collect_edge(pred_ref, target_group)
    for node in unarranged_started:
        target_group = group_keys[node.operation_ref]
        for pred_ref in node.predecessor_operation_refs:
            _collect_edge(pred_ref, target_group)

    if not queries:
        return DraftPredecessorTopology(outside_ends, bounds, group_keys, task_refs, inactive_predecessors)

    row_preds: Dict[str, Sequence[str]] = {
        row["operation_ref"]: row["original"]["predecessor_operation_refs"] for row in chain(rows, inactive_rows)
    }
    source_preds: Optional[Dict[str, Tuple[str, ...]]] = None
    memo: Dict[Tuple[str, Optional[GroupKey]], Optional[AncestorBound]] = {}

    def _preds_of(op_ref: str) -> Sequence[str]:
        nonlocal source_preds
        if op_ref in row_preds:
            return row_preds[op_ref]
        if source_preds is None:
            source_preds = source_predecessors_by_ref(origin, get_predecessors())
        return source_preds.get(op_ref, ())

    def _direct_evidence(op_ref: str) -> Optional[AncestorBound]:
        if op_ref in finishes:
            return AncestorBound(finishes[op_ref], task_refs[op_ref])
        outside_end = _outside_finish(op_ref)
        return None if outside_end is None else AncestorBound(outside_end, None)

    def _node_bound(op_ref: str, target_group: Optional[GroupKey]) -> Optional[AncestorBound]:
        op_group = group_keys[op_ref]
        effective_target = target_group if target_group is not None and op_group == target_group else None
        key = (op_ref, effective_target)
        if key in memo:
            return memo[key]
        if effective_target is not None:
            best: Optional[AncestorBound] = None
            for pred_ref in _preds_of(op_ref):
                best = _better_bound(best, _node_bound(pred_ref, effective_target))
        elif op_group is not None:
            best = _direct_evidence(op_ref)
            for pred_ref in _preds_of(op_ref):
                best = _better_bound(best, _node_bound(pred_ref, None))
        else:
            best = _direct_evidence(op_ref)
            if best is None:
                for pred_ref in _preds_of(op_ref):
                    best = _better_bound(best, _node_bound(pred_ref, None))
        memo[key] = best
        return best

    for query in queries:
        bound = _node_bound(*query)
        if bound is not None:
            bounds[query] = bound
    return DraftPredecessorTopology(outside_ends, bounds, group_keys, task_refs, inactive_predecessors)


def unarranged_started_successors(
    origin,
    reported: Mapping[str, Any],
    live_work,
    *,
    get_predecessors: Callable[[], Mapping[int, Sequence[str]]],
) -> Tuple[UnarrangedStartedNode, ...]:
    """Participating unarranged members still under their live identity that have already started in ``reported``."""
    candidates: List[Tuple[str, Mapping[str, Any], datetime]] = []
    for op_ref, member in origin.unarranged.items():
        if op_ref not in origin.participating_refs:
            continue
        op = member["operation"]
        if not live_work.live_identity(op["id"], op_ref):
            continue
        first_actual_start = reported[op_ref].first_actual_start
        if first_actual_start is None:
            continue
        candidates.append((op_ref, op, first_actual_start))
    if not candidates:
        return ()
    preds = get_predecessors()
    nodes = [
        UnarrangedStartedNode(
            operation_ref=op_ref,
            op_id=op["id"],
            batch_id=op["batch_id"],
            piece_id=op["piece_id"],
            seq=op["seq"],
            op_type_name=op["op_type_name"],
            predecessor_operation_refs=tuple(preds.get(op["id"], ())),
            first_actual_start=started_at,
        )
        for op_ref, op, started_at in candidates
    ]
    nodes.sort(key=lambda item: (item.batch_id, item.seq, item.op_id))
    return tuple(nodes)
