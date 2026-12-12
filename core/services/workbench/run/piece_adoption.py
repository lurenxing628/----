"""Read-only piece proof shared by candidate publication and formal adoption.

Publication accepts a closed partial scope; adoption requires the whole scope.
Adoption repeats its proof in the caller's write transaction.
The caller still owns saved-source/raw equality, candidate/scenario identity,
baseline admission, request receipts and append-only official persistence.
This replaces the batch-only constraints/execution check for a piece scope; do
not also run the legacy flat-seq downstream check over independent pieces.
"""

from contextlib import contextmanager

from core.errors import AppError
from core.models.workbench_piece_adoption import PieceAdoptionBlocked
from core.models.workbench_run_adoption import CandidateAdoptionBlocked, adoption_business_rejection
from core.models.workbench_run_compute import CandidateRunInputError
from core.services.workbench.facts.piece_scope import block
from core.services.workbench.facts.zero_duration import PointEventError

from .candidate_adoption_constraints import (
    PIECE_SCOPE_INCOMPLETE,
    arrangement_calendar,
    evaluate_schedule_constraints,
    prepare_schedule_validation_context,
    require_adoption_schedule_scope,
)


def validate_piece_candidate(*, prepared, calendar, payload, context, failure_details):
    """Validate a candidate for publication while retaining every protected seed."""
    with _piece_validation_snapshot(prepared.facts, preserve_run_input_error=True):
        return _unblocked(evaluate_schedule_constraints(
            prepared, calendar, payload, purpose="publication", context=context, failure_details=failure_details
        ))


def validate_piece_adoption(*, prepared, payload):
    """Validate formal adoption for a piece scope; raise a typed blocker without writes or repair.

    prepared uses the PreparedBusinessInput fields, including raw operations,
    dispositions with complete ExecutionProjection.to_dict(), original batches,
    calendar, seeds and full execution guards. Its material-deferred operations were rebuilt from the current site
    and matched to the run archive's by the adoption check, so they are not checked again here; the payload must
    arrange exactly the operations it allows (``require_adoption_schedule_scope``), before any constraint issue.
    No proof is inferred from the engine's completion flag.
    """
    with _piece_validation_snapshot(prepared.facts):
        context = _prepare_piece_validation_context(prepared)
        outcome = evaluate_schedule_constraints(prepared, arrangement_calendar(prepared, payload), payload, context=context)
        require_adoption_schedule_scope(prepared, outcome.validated_payload)
        return _unblocked(outcome)


@contextmanager
def _piece_validation_snapshot(facts, *, preserve_run_input_error: bool = False):
    try:
        with facts.read_snapshot():
            yield
    except PieceAdoptionBlocked:
        raise
    except CandidateRunInputError as exc:
        if preserve_run_input_error:
            raise
        raise PieceAdoptionBlocked(exc.code, str(exc)) from exc
    except (CandidateAdoptionBlocked, PointEventError) as exc:
        raise PieceAdoptionBlocked(exc.code, str(exc)) from exc
    except AppError as exc:
        if not adoption_business_rejection(exc):
            raise
        code = (exc.details or {}).get("reason", "piece_constraint_unproven")
        raise PieceAdoptionBlocked(code, str(exc)) from exc


def prepare_piece_validation_context(prepared, *, validation_context):
    """Prepare shared proof inside the current snapshot, never across requests; publication shares one
    ``validation_context`` (``compute_validation.prepare_candidate_validation_context``) across its candidates."""
    with _piece_validation_snapshot(prepared.facts):
        return _prepare_piece_validation_context(prepared, validation_context=validation_context)


def _prepare_piece_validation_context(prepared, *, validation_context=None):
    active_scope_ids = {work.op_id for work in prepared.piece_scope.operations} - prepared.closed_out_op_ids
    expected_ids = active_scope_ids - {row["op_id"] for row in prepared.dispositions if row["status"] == "skipped"}
    if prepared.allowed_op_ids != expected_ids:
        block("piece_scope_incomplete", PIECE_SCOPE_INCOMPLETE)
    return prepare_schedule_validation_context(prepared, validation_context=validation_context)


def _unblocked(outcome):
    if outcome.issues:
        first = outcome.issues[0]
        block(first["code"], first["message"])
    return outcome
