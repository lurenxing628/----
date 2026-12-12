"""One factual process record for a shared optimizer run."""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .process_evidence import sample_elapsed_points

UNIFIED_PROCESS_VERSION = "unified-optimization-process-v1"


def score_scope_payload(scope: Any) -> Dict[str, Any]:
    return {
        "scheduled_operation_ids": sorted(scope.scheduled_operation_ids),
        "complete_batch_ids": sorted(scope.complete_batch_ids),
        "objective_scope": scope.objective_scope,
        "components_known": scope.components_known,
        "is_complete": scope.is_complete,
    }


def numeric_score(score: Sequence[float], *, components_known: bool) -> List[Optional[float]]:
    if components_known:
        return list(score)
    return [score[0], *([None] * (len(score) - 1))]


def _resolve_observation_event(
    raw_events_by_id: Mapping[int, Dict[str, Any]], event_id: int
) -> Dict[str, Any]:
    row = raw_events_by_id[event_id]
    while row["event_type"] == "local_reuse":
        row = raw_events_by_id[row["source_event_ref"]]
    return row


def _point_from_event(
    row: Dict[str, Any],
    *,
    objective: str,
    elapsed_ms: int,
    scope_ref: str,
    segment: int,
    flags: List[str],
) -> Dict[str, Any]:
    scope = row["score_scope"]
    evaluation = row["evaluations"][objective]
    return {
        "elapsed_ms": elapsed_ms,
        "entry_id": row["entry_id"],
        "source_event_id": row["event_id"],
        "search_objective": row["search_objective"],
        "origin": row["origin"],
        "score": numeric_score(evaluation["score"], components_known=scope.components_known),
        "field_order": list(evaluation["field_order"]),
        "scope_ref": scope_ref,
        "segment": segment,
        "flags": flags,
    }


def build_shared_process(
    ledger: Any,
    *,
    runtime_ms: int,
    stop_reason: str,
    decode_stats: Dict[str, Any],
    budget_stats: Dict[str, Any],
    winner_event_ids: Mapping[str, Optional[int]],
) -> Dict[str, Any]:
    """Build target curves and final points directly from one run-wide ``SharedProcessLedger``."""
    scopes: Dict[str, Dict[str, Any]] = {}
    scope_refs: Dict[Any, str] = {}

    def scope_reference(scope: Any) -> str:
        if scope not in scope_refs:
            scope_ref = str(len(scopes) + 1)
            scope_refs[scope] = scope_ref
            scopes[scope_ref] = score_scope_payload(scope)
        return scope_refs[scope]

    # Actual event order establishes the first occurrence of each scope; the other fields are
    # referenced as they are, without materializing full scope members for every event. The
    # record is built once after the search stops and nothing mutates the ledger afterwards.
    events = []
    raw_events_by_id: Dict[int, Dict[str, Any]] = {}
    verified_observations: List[Dict[str, Any]] = []
    for row in ledger.events:
        raw_events_by_id[row["event_id"]] = row
        event = {key: value for key, value in row.items() if key not in ("score_scope", "evaluations")}
        if "score_scope" in row:
            scope = row["score_scope"]
            event["scope_ref"] = scope_reference(scope)
            event["evaluations"] = {
                objective: {
                    **evaluation,
                    "field_order": list(evaluation["field_order"]),
                    "score": numeric_score(evaluation["score"], components_known=scope.components_known),
                }
                for objective, evaluation in row["evaluations"].items()
            }
            if row["event_type"] == "archive_observation" and row["verified"] is True:
                verified_observations.append(row)
        events.append(event)

    targets = {}
    improvement_counts = ledger.improvement_counts
    for objective in ledger.target_objectives:
        points: List[Dict[str, Any]] = []
        previous_scope, segment = None, 0
        first_known, first_complete = False, False
        best_complete: Optional[Tuple[Tuple[float, ...], Dict[str, Any]]] = None
        best_partial: Dict[Any, Tuple[Optional[Tuple[float, ...]], Dict[str, Any]]] = {}
        incumbent_row: Optional[Dict[str, Any]] = None
        for row in verified_observations:
            scope = row["score_scope"]
            raw_score = tuple(row["evaluations"][objective]["score"])
            if scope.is_complete:
                if scope.components_known and (best_complete is None or raw_score < best_complete[0]):
                    best_complete = (raw_score, row)
            else:
                gkey = scope.group_key
                if gkey not in best_partial:
                    best_partial[gkey] = (raw_score if scope.components_known else None, row)
                elif scope.components_known:
                    prev_score, _ = best_partial[gkey]
                    if prev_score is None or raw_score < prev_score:
                        best_partial[gkey] = (raw_score, row)
            if best_complete is not None:
                selected_row = best_complete[1]
            elif best_partial:
                best_gkey = min(best_partial, key=lambda key: (-len(key[0]), -len(key[1])))
                selected_row = best_partial[best_gkey][1]
            else:
                continue
            if incumbent_row is not None and selected_row["event_id"] == incumbent_row["event_id"]:
                continue
            incumbent_row = selected_row
            selected_scope = selected_row["score_scope"]
            if previous_scope is not None and selected_scope != previous_scope:
                segment += 1
            previous_scope = selected_scope
            flags: List[str] = []
            if selected_scope.components_known and not first_known:
                flags.append("first_valid")
                first_known = True
            if selected_scope.is_complete and not first_complete:
                flags.append("first_expected_complete")
                first_complete = True
            improvement_key = (
                "improved_objectives" if selected_scope.is_complete else "partial_group_improved_objectives"
            )
            if objective in selected_row.get(improvement_key, ()):
                flags.append("strict_improvement")
            points.append(
                _point_from_event(
                    selected_row,
                    objective=objective,
                    elapsed_ms=selected_row["elapsed_ms"],
                    scope_ref=scope_reference(selected_scope),
                    segment=segment,
                    flags=flags,
                )
            )
        improvements = [point["elapsed_ms"] for point in points if "strict_improvement" in point["flags"]]
        winner_id = winner_event_ids[objective]
        final_row = _resolve_observation_event(raw_events_by_id, winner_id) if winner_id is not None else None
        best_entry_id = final_row["entry_id"] if final_row is not None else None
        if final_row is not None:
            final_scope = final_row["score_scope"]
            if previous_scope is not None and final_scope != previous_scope:
                segment += 1
            points.append(
                _point_from_event(
                    final_row,
                    objective=objective,
                    elapsed_ms=runtime_ms,
                    scope_ref=scope_reference(final_scope),
                    segment=segment,
                    flags=["final"],
                )
            )
        sampled, sampling = sample_elapsed_points(points, elapsed_ms=runtime_ms)
        targets[objective] = {
            **budget_stats["objectives"][objective],
            "archive_improvement_count": improvement_counts[objective],
            "first_improvement_elapsed_ms": improvements[0] if improvements else None,
            "last_improvement_elapsed_ms": improvements[-1] if improvements else None,
            "best_entry_id": best_entry_id,
            "points": sampled,
            "sampling": sampling,
        }
    return {
        "version": UNIFIED_PROCESS_VERSION,
        "clock": "shared_monotonic",
        "elapsed_ms": runtime_ms,
        "stop_reason": stop_reason,
        "primary_objective": ledger.primary_objective,
        "target_objectives": list(ledger.target_objectives),
        "counts": dict(decode_stats),
        "budget": budget_stats,
        "events": events,
        "actions": ledger.actions,
        "bridges": ledger.bridges,
        "targets": targets,
        "scopes": scopes,
    }


__all__ = ["UNIFIED_PROCESS_VERSION", "build_shared_process", "score_scope_payload"]
