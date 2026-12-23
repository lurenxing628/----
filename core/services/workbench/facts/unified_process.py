"""Pure views of one saved shared-optimization process (``unified-optimization-process-v2``) and its candidates.

Every milestone of the saved process is a decode sequence number ``seq``; the run's total elapsed milliseconds are its
only time observation. Each target direction records its own score field order, stages, retained progress points and
the reason its winner is unavailable."""

from core.models.objective import OBJECTIVE_SPECS, best_score_schema_for_spec, metric_unit_for

from .candidate_artifact import scoring_scope_record
from .candidate_values import corrupt
from .decision_selection_explanation import objective_winner_reason_text

PROCESS_CANDIDATE_FIELDS = (
    "candidate_ref",
    "label",
    "strategy_role",
    "status",
    "representative_objectives",
    "origin",
    "first_found_seq",
)


def _objective(name):
    """A target direction's business label and its scoring fields; unknown directions are corrupt."""
    spec = OBJECTIVE_SPECS.get(name)
    if spec is None:
        corrupt()
    primary = spec.metric_keys[0]
    fields = [
        {**row, "unit": metric_unit_for(row["key"]), "direction": "lower"} for row in best_score_schema_for_spec(spec)
    ]
    field = next(row for row in fields if row["key"] == primary)
    return {
        "name": name,
        "label": spec.process_label,
        "primary_metric_key": primary,
        "primary_metric_label": field["label"],
        "unit": field["unit"],
        "score_fields": fields,
    }


def prepare_unified_process(process):
    """Build the target directions' descriptors, the scope records and the run budget once for every direction."""
    objectives = [_objective(name) for name in process["target_objectives"]]
    scopes = {
        scope_ref: scoring_scope_record(
            scope, scheduled=scope["scheduled_operation_refs"], complete=scope["complete_batch_refs"]
        )
        for scope_ref, scope in process["scopes"].items()
    }
    budget = {
        "search_depth_tier": process["search_depth_tier"],
        "budget_decodes": process["budget_decodes"],
        "consumed_decodes": process["consumed_decodes"],
        "reused_decodes": process["reused_decodes"],
        "objectives": {
            name: {
                key: process["targets"][name][key]
                for key in ("objective_status", "allotted_decodes", "consumed_decodes")
            }
            for name in process["target_objectives"]
        },
    }
    return {
        "objectives": objectives,
        "by_objective": {row["name"]: row for row in objectives},
        "scopes": scopes,
        "budget": budget,
    }


def project_objective_process(process, *, objective, shared):
    """Project one target direction's summary, stages and progress from a prepared process.

    A point's score follows the direction's saved field order, which is its scoring fields' order; a point whose scope
    does not know the score components saves only the unscheduled-operation count, so its primary value is unknown."""
    descriptor = shared["by_objective"][objective]
    target = process["targets"][objective]
    primary = target["field_order"].index(descriptor["primary_metric_key"])
    scopes = shared["scopes"]
    points = [
        {**point, "primary_value": point["score"][primary] if scopes[point["scope_ref"]]["components_known"] else None}
        for point in target["points"]
    ]
    winner_reason_code = target["winner_reason_code"]
    return {
        "summary": {
            "elapsed_ms": process["elapsed_ms"],
            "first_complete_seq": process["first_complete_seq"],
            "first_improvement_seq": target["first_improvement_seq"],
            "last_improvement_seq": target["last_improvement_seq"],
        },
        "budget": shared["budget"],
        "selected_objective": descriptor,
        "stages": target["stages"],
        "progress": {
            "points": points,
            "event_total_count": target["event_total_count"],
            "winner_reason_code": winner_reason_code,
            "winner_reason_text": objective_winner_reason_text(winner_reason_code),
        },
    }


def project_unified_process(process, *, objective, candidate, candidates, shared):
    """Project one resolved target direction of parsed saved facts with scalar scope counts; perform no reads."""
    return {
        "process_version": process["version"],
        "stop_reason": process["stop_reason"],
        "objectives": shared["objectives"],
        "scopes": shared["scopes"],
        "candidate": candidate,
        "candidates": candidates,
        **project_objective_process(process, objective=objective, shared=shared),
    }


__all__ = [
    "PROCESS_CANDIDATE_FIELDS",
    "prepare_unified_process",
    "project_objective_process",
    "project_unified_process",
]
