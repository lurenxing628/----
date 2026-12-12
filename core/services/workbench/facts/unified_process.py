"""Pure views of one saved shared-optimization process and its actual origins."""

from core.models.objective import OBJECTIVE_SPECS, best_score_schema_for_spec, metric_unit_for
from core.services.scheduler.run.optimizer.shared_process import UNIFIED_PROCESS_VERSION

from .candidate_artifact import scoring_scope_record
from .candidate_values import corrupt
from .decision_selection_explanation import objective_winner_reason_text

PROCESS_CANDIDATE_FIELDS = ("candidate_ref", "label", "strategy_role", "status", "representative_objectives", "origin",
                     "first_found_elapsed_ms", "search_evidence_ref")
_ACTION_COUNTERS = ("evaluation_count", "verified_evaluation_count", "new_decisions", "reused_decisions")


def _objective(name):
    """A target direction's business label and its scoring fields; unknown directions are corrupt."""
    spec = OBJECTIVE_SPECS.get(name)
    if spec is None:
        corrupt()
    primary = spec.metric_keys[0]
    fields = [{**row, "unit": metric_unit_for(row["key"]), "direction": "lower"} for row in best_score_schema_for_spec(spec)]
    field = next(row for row in fields if row["key"] == primary)
    return {"name": name, "label": spec.process_label,
            "primary_metric_key": primary, "primary_metric_label": field["label"], "unit": field["unit"], "score_fields": fields}


def _stages(actions, phase_seconds):
    grouped = {phase: [] for phase in phase_seconds}
    for action in actions:
        grouped.setdefault(action["phase"], []).append(action)
    return [{"phase": phase,
             "start_elapsed_ms": min(action["started_elapsed_ms"] for action in rows) if rows else None,
             "end_elapsed_ms": max(action["finished_elapsed_ms"] for action in rows) if rows else None,
             "elapsed_ms": phase_seconds[phase] * 1000 if phase in phase_seconds else None,
             "action_count": len(rows),
             **{key: sum(action[key] for action in rows) for key in _ACTION_COUNTERS}}
            for phase, rows in grouped.items()]


def prepare_unified_process(process, *, strategy_winner_reasons=None):
    """Build shared objective descriptors, scope records, event index, winner reasons and per-objective actions once."""
    objectives = [_objective(name) for name in process["target_objectives"]]
    scopes = {scope_ref: scoring_scope_record(scope, scheduled=scope["scheduled_operation_refs"],
                                              complete=scope["complete_batch_refs"])
              for scope_ref, scope in process["scopes"].items()}
    events = {event["event_id"]: event for event in process["events"]}
    first_complete = [event["elapsed_ms"] for event in events.values()
                      if event["event_type"] == "archive_observation" and event["verified"] is True
                      and event.get("scope_ref") is not None and scopes[event["scope_ref"]]["is_complete"] is True]
    actions_by_objective = {name: [] for name in process["target_objectives"]}
    for action in process["actions"]:
        actions_by_objective.setdefault(action["search_objective"], []).append(action)
    winner_reasons = {
        name: (code, objective_winner_reason_text(code))
        for name in process["target_objectives"]
        for code in (None if strategy_winner_reasons is None else strategy_winner_reasons[name],)
    }
    return {
        "objectives": objectives,
        "by_objective": {row["name"]: row for row in objectives},
        "scopes": scopes,
        "events": events,
        "actions_by_objective": actions_by_objective,
        "first_complete_elapsed_ms": min(first_complete) if first_complete else None,
        "winner_reasons": winner_reasons,
    }


def project_objective_process(process, *, objective, shared):
    """Project one target direction's summary, progress, actions and stages from a prepared process."""
    events = shared["events"]
    descriptor = shared["by_objective"][objective]
    target = process["targets"][objective]
    points = []
    key = descriptor["primary_metric_key"]
    for point in target["points"]:
        source = events.get(point["source_event_id"])
        if source is None:
            corrupt()
        field_order = point["field_order"]
        if key not in field_order or len(field_order) != len(point["score"]):
            corrupt()
        points.append({**point, "phase": source["phase"], "verified": source["verified"],
                       "primary_value": point["score"][field_order.index(key)]})
    actions = shared["actions_by_objective"].get(objective, [])
    winner_reason_code, winner_reason_text = shared["winner_reasons"][objective]
    return {
        "summary": {
            "elapsed_ms": process["elapsed_ms"],
            "first_complete_elapsed_ms": shared["first_complete_elapsed_ms"],
            "first_improvement_elapsed_ms": target["first_improvement_elapsed_ms"],
            "last_improvement_elapsed_ms": target["last_improvement_elapsed_ms"],
        },
        "budget": process["budget"],
        "selected_objective": descriptor,
        "progress": {
            "points": points,
            "sampling": target["sampling"],
            "winner_reason_code": winner_reason_code,
            "winner_reason_text": winner_reason_text,
        },
        "actions": actions,
        "stages": _stages(actions, process["budget"]["objectives"][objective]["phase_elapsed_seconds"]),
    }


def project_unified_process(process, *, objective, candidate, candidates, shared=None):
    """Project one resolved target direction of parsed saved facts with scalar scope counts; perform no reads."""
    base = prepare_unified_process(process) if shared is None else shared
    objective_view = project_objective_process(process, objective=objective, shared=base)
    # The saved evidence names a source event only when the search recorded one for this entry; a named event
    # missing from the saved process is corrupt, as for the progress points above.
    event_id = candidate["search_evidence_ref"]["source_event_id"]
    events = base["events"]
    if event_id is not None and event_id not in events:
        corrupt()
    source_event = None if event_id is None else events[event_id]
    return {
        "process_version": UNIFIED_PROCESS_VERSION,
        "counts": process["counts"],
        "stop_reason": process["stop_reason"],
        "bridges": process["bridges"],
        "objectives": base["objectives"],
        "scopes": base["scopes"],
        "candidate": candidate,
        "candidates": candidates,
        "source_event": source_event,
        **objective_view,
    }


__all__ = [
    "PROCESS_CANDIDATE_FIELDS",
    "prepare_unified_process",
    "project_objective_process",
    "project_unified_process",
]
