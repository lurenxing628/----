"""GraphReady v2 priority keys: rank-normalized feature tuples per candidate formula."""
from __future__ import annotations

from typing import Any, Dict, Tuple

_FORMULA_FIELDS = {
    "edd": ("due_deadline", "sacrifice_penalty", "processing_hours", "jitter"),
    "spt": ("processing_hours", "due_budget", "due_deadline", "sacrifice_penalty", "jitter"),
    "min_slack": ("slack_hours", "sacrifice_penalty", "processing_hours", "jitter"),
    "critical_ratio": ("critical_ratio", "sacrifice_penalty", "processing_hours", "jitter"),
    "atc_like": ("-due_pressure", "sacrifice_penalty", "-saveability", "processing_hours", "jitter"),
    "saveability": ("-saveability", "sacrifice_penalty", "-due_pressure", "remaining", "processing_hours", "jitter"),
    "sacrifice_long": ("sacrifice_penalty", "remaining", "-saveability", "due_budget", "processing_hours", "jitter"),
    "graph_due_hybrid": ("-graph_bonus", "-due_pressure", "sacrifice_penalty", "processing_hours", "jitter"),
    "bottleneck_due_gated": ("-bottleneck_due_gate", "sacrifice_penalty", "-due_pressure", "processing_hours", "jitter"),
    "micro_perturbation": ("sacrifice_penalty", "-due_pressure", "jitter", "processing_hours"),
    "weighted_spt": ("weighted_processing_hours_rank01", "due_deadline", "slack_hours", "jitter"),
    "weighted_atc": ("-weighted_due_pressure_rank01", "weighted_processing_hours_rank01", "slack_hours", "jitter"),
    "type_group": ("changeover_family_rank_rank01", "due_deadline", "processing_hours", "jitter"),
    "type_group_reverse": ("-changeover_family_rank_rank01", "due_deadline", "processing_hours", "jitter"),
}

_FIELD_TO_METRIC_KEY = {
    "due_deadline": "due_deadline_hours_rank01",
    "due_budget": "due_budget_hours_rank01",
    "due_pressure": "due_pressure_rank01",
    "slack_hours": "slack_hours_rank01",
    "remaining": "remaining_due_burden_hours_rank01",
    "saveability": "saveability_rank01",
    "processing_hours": "processing_hours_rank01",
    "sacrifice_penalty": "sacrifice_penalty_rank01",
    "critical_ratio": "critical_ratio_rank01",
    "bottleneck_due_gate": "bottleneck_due_gate_rank01",
    "graph_bonus": "graph_bonus_rank01",
    "jitter": "graph_ready_v2_jitter",
}
# Each candidate formula's key spec: (negated, metric key) per position. Formula slugs come only from the
# profile tables in graph_ready_profiles, each named here.
V2_FORMULA_SPECS: Dict[str, Tuple[Tuple[bool, str], ...]] = {
    formula: tuple(
        (field.startswith("-"), _FIELD_TO_METRIC_KEY[name] if name in _FIELD_TO_METRIC_KEY else name)
        for field in fields
        for name in (field.lstrip("-"),)
    )
    for formula, fields in _FORMULA_FIELDS.items()
}


def v2_priority_key_for_metric(metric: Dict[str, Any], *, specs: Tuple[Tuple[bool, str], ...]) -> Tuple[float, ...]:
    """Every spec key names a rank-normalized float or the jitter float, so the key reads them as they are."""
    return tuple(-metric[key] if neg else metric[key] for neg, key in specs)


__all__ = [
    "V2_FORMULA_SPECS",
    "v2_priority_key_for_metric",
]
