"""Run computation persistence result types and deterministic input-error helpers."""

from dataclasses import dataclass
from typing import Any, Dict, List, NoReturn, Tuple

from core.models.workbench_preflight import issue
from core.models.workbench_run_receipt import PersistedReceipt


@dataclass(frozen=True)
class PreparedRunResult:
    """The computation's identities, serializable rows, immutable read models and encoded plan impacts.

    ``result_body`` is the receipt, encoded with the run's finish time (``terminal.prepare_run_terminal``);
    ``encoded_impacts`` are the run's plan impact rows, encoded before the completion transaction
    (``workbench_plan_impacts_repo.encode_impact_rows``).
    """

    candidates: List[Dict[str, Any]]
    result_body: PersistedReceipt
    read_models: Dict[str, Any]
    encoded_impacts: Tuple[Tuple[Any, ...], ...]


class CandidateRunInputError(ValueError):
    def __init__(self, reason: str, message: str, *, issues):
        super().__init__(message)
        self.code = reason
        self.reason = reason
        self.issues = list(issues)


def fail(reason, message, **context) -> NoReturn:
    raise CandidateRunInputError(reason, message, issues=[issue(reason, message, **context)])
