"""Read-only piece proof of a formal adoption.

Adoption requires the whole scope and proves it again over the facts its caller read, with no transaction open.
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

from .adoption_evaluate import AdoptionVerdicts
from .candidate_adoption_constraints import PIECE_SCOPE_INCOMPLETE, adoption_issue, require_adoption_schedule_scope


def validate_piece_adoption(*, prepared, payload):
    """Validate formal adoption for a piece scope; raise a typed blocker without writes or repair.

    prepared uses the PreparedBusinessInput fields, including raw operations,
    dispositions with complete ExecutionProjection.to_dict(), original batches,
    calendar, seeds and full execution guards. Its material-deferred operations were rebuilt from the current site
    and matched to the run archive's by the adoption check, so they are not checked again here. ``prepared`` must allow
    exactly the piece scope's active, unskipped operations before the kernel frame is built, and the payload must
    arrange exactly the operations it allows (``require_adoption_schedule_scope``), before any constraint issue.
    No proof is inferred from the engine's completion flag.
    """
    with _piece_validation_blockers():
        active_scope_ids = {work.op_id for work in prepared.piece_scope.operations} - prepared.closed_out_op_ids
        expected_ids = active_scope_ids - {row["op_id"] for row in prepared.dispositions if row["status"] == "skipped"}
        if prepared.allowed_op_ids != expected_ids:
            block("piece_scope_incomplete", PIECE_SCOPE_INCOMPLETE)
        verdicts = AdoptionVerdicts(prepared, payload)
        require_adoption_schedule_scope(prepared, verdicts.payload)
        issue = adoption_issue(prepared, verdicts)
        if issue is not None:
            block(issue["code"], issue["message"])
        return verdicts.payload


@contextmanager
def _piece_validation_blockers():
    """The piece proof's business refusals as one typed blocker; storage and system errors surface unchanged."""
    try:
        yield
    except PieceAdoptionBlocked:
        raise
    except (CandidateRunInputError, CandidateAdoptionBlocked, PointEventError) as exc:
        raise PieceAdoptionBlocked(exc.code, str(exc)) from exc
    except AppError as exc:
        if not adoption_business_rejection(exc):
            raise
        code = (exc.details or {}).get("reason", "piece_constraint_unproven")
        raise PieceAdoptionBlocked(code, str(exc)) from exc

