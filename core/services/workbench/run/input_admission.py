"""Use the worker's read-only input preparation before run authorization."""

from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from core.errors import AppError
from core.models.workbench_run_adoption import CandidateAdoptionBlocked, adoption_business_rejection
from core.models.workbench_run_compute import CandidateRunInputError

from .input import PreparedBusinessInput, prepare_business_input
from .preflight import PreparedPreflight


@dataclass(frozen=True)
class PreparedAdmission:
    preflight: PreparedPreflight
    business_input: Optional[PreparedBusinessInput]
    issues: Tuple[Dict[str, Any], ...]


def prepare_candidate_admission(*, prepared: PreparedPreflight) -> PreparedAdmission:
    """The run's business input from the preflight's own handoff: its selection, official plan, admitted execution
    scope, configuration and held arrangements."""
    try:
        if prepared.config_error is not None:
            raise prepared.config_error.with_traceback(None)
        business_input = prepare_business_input(
            prepared.run_input,
            prepared.execution_projections,
            facts=prepared.preflight_facts,
            selection=prepared.selection,
            evaluated_at=prepared.evaluated_at,
            config_snapshot=prepared.config_snapshot,
            baseline_version=prepared.baseline_version,
            held=prepared.held_arrangements,
            preflight=prepared,
        )
    except (CandidateRunInputError, CandidateAdoptionBlocked) as exc:
        return PreparedAdmission(
            preflight=prepared, business_input=None, issues=({"code": exc.code, "message": str(exc)},)
        )
    except AppError as exc:
        if not adoption_business_rejection(exc):
            raise
        return PreparedAdmission(
            preflight=prepared,
            business_input=None,
            issues=(
                {
                    "code": (exc.details or {}).get("reason", "candidate_input_unproven"),
                    "message": exc.message,
                },
            ),
        )
    return PreparedAdmission(preflight=prepared, business_input=business_input, issues=())
