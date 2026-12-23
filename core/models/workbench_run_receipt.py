"""A run's receipt (``WorkbenchRunReceipts.result_json``) as one of its two real forms.

A run that saved candidate results keeps their manifest, selection and requirement ledger
(``PersistedReceipt``); each candidate's decode summary is in its own artifact, its search process is
saved once, in its decision read model (``WorkbenchRunDecisionReadModels.process_json``), and its
operation dispositions live on
``WorkbenchRunJobs.dispositions_json``. A failed or interrupted run saved no candidates
(``FailedReceipt``); only a failed one records the internal error it failed with. Writers build
these values directly and store ``document()``; ``CandidateStore.receipt`` admits a stored body
back into the same form once.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Union

PERSISTED_RECEIPT_KEYS = (
    "result_persisted",
    "state",
    "error",
    "candidates",
    "selection",
    "operation_effort",
)
FAILED_RECEIPT_KEYS = ("state", "result_persisted", "candidates", "error")
FAILED_RECEIPT_OPTIONAL_KEYS = ("diagnostic",)


@dataclass(frozen=True)
class PersistedReceipt:
    state: str
    candidates: List[Dict[str, Any]]
    selection: Dict[str, Any]
    operation_effort: Dict[str, Any]
    candidates_by_ref: Dict[str, Dict[str, Any]] = field(repr=False, compare=False)

    def document(self) -> Dict[str, Any]:
        return {
            "result_persisted": True,
            "state": self.state,
            "error": None,
            "candidates": self.candidates,
            "selection": self.selection,
            "operation_effort": self.operation_effort,
        }

    def operation_effort_for(self, candidate_ref: str) -> Dict[str, Any]:
        """Return the single-candidate operation_effort payload for ``candidate_ref``."""
        return {
            "effort_basis": self.operation_effort["effort_basis"],
            "items": self.operation_effort["by_candidate"][candidate_ref],
        }


@dataclass(frozen=True)
class FailedReceipt:
    """``diagnostic`` is the internal error a failed run recorded; an interrupted run has none."""

    state: str
    error: Dict[str, str]
    diagnostic: Optional[Dict[str, str]]

    def document(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {"state": self.state, "result_persisted": False, "candidates": [], "error": self.error}
        if self.diagnostic is not None:
            result["diagnostic"] = self.diagnostic
        return result


RunReceipt = Union[PersistedReceipt, FailedReceipt]
