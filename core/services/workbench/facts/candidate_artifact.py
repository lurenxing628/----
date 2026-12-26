"""The stored candidate artifact's one key table: written, compared at adoption and admitted on read.

``run/solve_candidates`` builds every artifact from these tables, adoption compares the validated
operations through ``validated_payload_record`` and ``CandidateStore`` admits each stored artifact once with
``admit_artifact`` (D3-5): its exact nested key sets and the values its readers use, so readers index the
keys below directly and use those values as they are. Metrics keep their raw values; the rounded public
projection is not stored. The business fields are ``core/models/workbench_run_artifact``'s ``BUSINESS_FIELDS``.
"""

from typing import AbstractSet, Any, Dict, Sized

from core.models.enums import OBJECTIVE_SCOPE_VALUES
from core.models.objective import OBJECTIVE_SPECS
from core.models.schedule_config_runtime_snapshot import get_field_spec
from core.models.workbench_run_artifact import BUSINESS_FIELDS, ORIGIN_FIELDS
from core.shared.strict_parse import is_exact_positive_int, is_stored_number

from .candidate_values import corrupt

# The plan's settings: its title, the parameters it decoded with, the run's algorithm mode, primary objective and search
# depth tier, and the dispatch mode it decoded with.
PLAN_FIELDS = ("label", "used_params", "algo_mode", "objective_name", "search_depth_tier", "dispatch_mode")
# Top level: the plan settings above, its business fields, then ``sort_strategy`` (the strategy the plan decoded with, as
# its choice value), the run's target directions and the plan's decode outcome.
ARTIFACT_FIELDS = (
    PLAN_FIELDS
    + BUSINESS_FIELDS
    + ("sort_strategy", "target_objectives", "summary", "metrics", "results", "validated_payload")
)
# One target direction's evaluation of the plan, as the artifact stores it.
EVALUATION_FIELDS = ("field_order", "score", "scoring_scope")
# A scoring scope as stored and shown: what the score covers, with its operation and batch members counted.
SCORING_SCOPE_FIELDS = (
    "objective_scope",
    "components_known",
    "is_complete",
    "scheduled_operation_count",
    "complete_batch_count",
)
# The decode's summary: whether every operation of it was arranged, its counts and its failure details.
SUMMARY_FIELDS = ("success", "total_ops", "scheduled_ops", "failed_ops", "failure_details")
# The raw metrics the public candidate cards show, admitted as stored numbers (counts are exact integers).
SHOWN_METRICS_FIELDS = (
    "overdue_count",
    "total_tardiness_hours",
    "makespan_hours",
    "changeover_count",
    "weighted_tardiness_hours",
    "machine_used_count",
    "operator_used_count",
    "machine_busy_hours_total",
    "operator_busy_hours_total",
    "machine_util_avg",
    "operator_util_avg",
)
# The shown metrics and whether the utilisation averages are defined; ``completion`` is stored beside them as
# COMPLETION_FIELDS.
METRICS_FIELDS = SHOWN_METRICS_FIELDS + ("util_defined",)
# The decode's completion: the batches it did not complete.
COMPLETION_FIELDS = ("incomplete_batch_ids",)
# One arranged operation's trace; the candidate's task rows own the arrangement itself.
RESULT_TRACE_FIELDS = ("op_id", "seed_source")
# The summary counts adoption proves a complete decode with (candidate_archive._require_complete_summary).
_SUMMARY_COUNT_FIELDS = ("total_ops", "scheduled_ops", "failed_ops")

_ARTIFACT_KEYS = frozenset(ARTIFACT_FIELDS)
_SUMMARY_KEYS = frozenset(SUMMARY_FIELDS)
_METRICS_KEYS = frozenset(METRICS_FIELDS + ("completion",))
_COMPLETION_KEYS = frozenset(COMPLETION_FIELDS)
_RESULT_TRACE_KEYS = frozenset(RESULT_TRACE_FIELDS)
# The validated payload's conclusion besides its arrangement rows (D3-7): the operations it scheduled.
_VALIDATED_PAYLOAD_KEYS = frozenset(("scheduled_op_ids",))
_EVALUATION_KEYS = frozenset(EVALUATION_FIELDS)
_SCORING_SCOPE_KEYS = frozenset(SCORING_SCOPE_FIELDS)
_ORIGIN_KEYS = frozenset(ORIGIN_FIELDS)
_ALGO_MODES = get_field_spec("algo_mode").choices
_SORT_STRATEGIES = get_field_spec("sort_strategy").choices
_DISPATCH_MODES = get_field_spec("dispatch_mode").choices
_SEARCH_DEPTH_TIERS = get_field_spec("search_depth_tier").choices
# A tuple, as the choices above and OBJECTIVE_SCOPE_VALUES: a corrupt unhashable value is simply not a member.
_OBJECTIVES = tuple(OBJECTIVE_SPECS)


def validated_payload_record(scheduled_op_ids: AbstractSet[int]) -> Dict[str, Any]:
    """The validated payload's scheduled operations as the artifact stores them, in id order; adoption re-validates
    and compares this same record."""
    return {"scheduled_op_ids": sorted(scheduled_op_ids)}


def scoring_scope_record(scope: Dict[str, Any], *, scheduled: Sized, complete: Sized) -> Dict[str, Any]:
    """The SCORING_SCOPE_FIELDS of a scope whose members are the ``scheduled`` operations and ``complete`` batches
    (their ids in a plan's evaluation and the selection, their refs in the saved process)."""
    return {
        "objective_scope": scope["objective_scope"],
        "components_known": scope["components_known"],
        "is_complete": scope["is_complete"],
        "scheduled_operation_count": len(scheduled),
        "complete_batch_count": len(complete),
    }


def _keys_are(value: Any, keys: frozenset) -> bool:
    return type(value) is dict and value.keys() == keys


def _scoring_scope_is_admitted(scope: Any) -> bool:
    """A stored scoring scope as the scope views read it: its objective scope, its two flags and its counts."""
    return (
        _keys_are(scope, _SCORING_SCOPE_KEYS)
        and scope["objective_scope"] in OBJECTIVE_SCOPE_VALUES
        and type(scope["components_known"]) is bool
        and type(scope["is_complete"]) is bool
        and is_stored_number(scope["scheduled_operation_count"], integer=True)
        and is_stored_number(scope["complete_batch_count"], integer=True)
    )


def _settings_are_admitted(artifact: Dict[str, Any]) -> bool:
    """The chosen plan's settings as readers show and compare them: the algorithm mode, strategy and dispatch mode
    as their choice values, the search depth tier and the strategy parameters it ran with. The label is the computation's
    fixed Chinese title (``run/solve_candidates``), shown as it is."""
    return (
        artifact["algo_mode"] in _ALGO_MODES
        and artifact["sort_strategy"] in _SORT_STRATEGIES
        and artifact["dispatch_mode"] in _DISPATCH_MODES
        and artifact["search_depth_tier"] in _SEARCH_DEPTH_TIERS
        and type(artifact["used_params"]) is dict
    )


def _business_facts_are_admitted(artifact: Dict[str, Any]) -> bool:
    """The primary objective and the target directions the search derives from it, and the business facts tied
    to them: the directions the candidate represents (in target order, possibly none), one evaluation per
    direction with its scoring scope, its origin (ORIGIN_FIELDS) with the direction it searched, and the logical
    decode sequence number it was first found at."""
    objective = artifact["objective_name"]
    if objective not in _OBJECTIVES:
        return False
    targets = list(OBJECTIVE_SPECS[objective].target_objectives)
    representatives = artifact["representative_objectives"]
    evaluations, origin = artifact["evaluations"], artifact["origin"]
    return (
        artifact["target_objectives"] == targets
        and type(representatives) is list
        and representatives == [name for name in targets if name in representatives]
        and type(evaluations) is dict
        and evaluations.keys() == set(targets)
        and all(
            _keys_are(evaluation, _EVALUATION_KEYS) and _scoring_scope_is_admitted(evaluation["scoring_scope"])
            for evaluation in evaluations.values()
        )
        and _keys_are(origin, _ORIGIN_KEYS)
        and origin["search_objective"] in targets
        and is_exact_positive_int(artifact["first_found_seq"])
    )


def _outcome_is_admitted(artifact: Dict[str, Any]) -> bool:
    """The decode outcome as readers use it: the summary's success and counts, the shown metrics with the
    utilisation flag, the incomplete batches' ids, and the validated operations, each with one engine trace."""
    summary, metrics, results = artifact["summary"], artifact["metrics"], artifact["results"]
    incomplete = metrics["completion"]["incomplete_batch_ids"]
    scheduled = artifact["validated_payload"]["scheduled_op_ids"]
    return (
        type(summary["success"]) is bool
        and all(is_stored_number(summary[name], integer=True) for name in _SUMMARY_COUNT_FIELDS)
        and all(is_stored_number(metrics[name], integer=name.endswith("_count")) for name in SHOWN_METRICS_FIELDS)
        and type(metrics["util_defined"]) is bool
        and type(incomplete) is list
        and all(type(batch_id) is str and batch_id != "" for batch_id in incomplete)
        and type(scheduled) is list
        and all(is_exact_positive_int(op_id) for op_id in scheduled)
        and len(set(scheduled)) == len(scheduled)
        and all(type(row["op_id"]) is int for row in results)
        and len(results) == len(scheduled)
        and {row["op_id"] for row in results} == set(scheduled)
    )


def admit_artifact(artifact: Dict[str, Any]) -> Dict[str, Any]:
    """Admit a stored artifact once: its exact nested key sets and the values its readers use; anything else is
    a corrupt archive."""
    if not (
        _keys_are(artifact, _ARTIFACT_KEYS)
        and _keys_are(artifact["summary"], _SUMMARY_KEYS)
        and _keys_are(artifact["metrics"], _METRICS_KEYS)
        and _keys_are(artifact["metrics"]["completion"], _COMPLETION_KEYS)
        and _keys_are(artifact["validated_payload"], _VALIDATED_PAYLOAD_KEYS)
        and type(artifact["results"]) is list
        and all(_keys_are(row, _RESULT_TRACE_KEYS) for row in artifact["results"])
        and _settings_are_admitted(artifact)
        and _business_facts_are_admitted(artifact)
        and _outcome_is_admitted(artifact)
    ):
        corrupt()
    return artifact
