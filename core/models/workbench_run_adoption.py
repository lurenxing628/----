"""Candidate adoption is a new official identity, never a candidate plan alias."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from core.errors import AppError, BusinessError, ErrorCode, ValidationError
from core.models.schedule_arrangement import ValidatedSchedulePayload
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_receipt import PersistedReceipt
from core.shared.filled_text import is_filled_text
from core.shared.key_sets import keys_conform

if TYPE_CHECKING:
    from core.services.workbench.facts.candidate_facts import GenerationFacts

ADOPT_ACTION = "scheduling.candidate.adopt"


class CandidateAdoptionBlocked(WorkbenchCommandRejected):
    def __init__(self, code: str, message: str, conflicts: Optional[List[Dict[str, Any]]] = None):
        super().__init__(code, message, 409, conflicts=conflicts)


@dataclass(frozen=True)
class CandidateAdoptionEvidence:
    """One candidate checked for adoption (``validate_adoption``): what its preview reports and its ticket binds.

    ``deferred_reasons`` maps, by op id, each operation the stage plan leaves pending for material to its deferral
    reason: the run archive's one ``material_deferred_reasons`` (``prove_adoption_scope``: its dispositions under its
    admitted settings), which the check proved the same as ``prepared``'s, its piece proof and snapshots used and the
    adoption persists. ``operation_refs`` binds each admitted operation to its ref (``prepared``'s dispositions).

    ``run``, ``capture``, ``generation_facts``, ``receipt``, ``candidate`` and ``tasks`` are the run archive that check
    read and verified: the run's head, its admitted capture and their generation facts, the run's receipt, the
    candidate record and its saved arrangements. An adoption checks it in its own write transaction; once its ticket's
    snapshot is confirmed it builds the official provenance and task snapshots from it
    (``adoption_provenance_and_snapshots``), and its history entry digests it as it is, without reading the archive
    again.
    """

    candidate_ref: str
    baseline: Dict[str, Any]
    snapshot: Dict[str, Any]
    prepared: Any
    payload: ValidatedSchedulePayload
    deferred_reasons: Dict[int, str]
    operation_refs: Dict[int, str]
    run: Dict[str, Any]
    capture: Dict[str, Any]
    generation_facts: "GenerationFacts"
    receipt: PersistedReceipt
    candidate: Dict[str, Any]
    tasks: List[Dict[str, Any]]

    @property
    def run_ref(self) -> str:
        return self.run["run_ref"]


def adoption_business_rejection(exc: AppError) -> bool:
    """Whether an ``AppError`` raised while a plan is proven rejects it on business grounds (invalid input, a business
    rule or a schedule conflict): the one split every proof boundary shares, from run admission, the preflight's
    merged external cycles and per-card publication to candidate, piece and trial adoption. Each boundary reports a
    business rejection in its own words; storage and other system failures (``DB_QUERY_ERROR`` and the rest) are not
    one, and surface as they are."""
    return isinstance(exc, (ValidationError, BusinessError)) or exc.code == ErrorCode.SCHEDULE_CONFLICT


def adoption_input(value, *, default_reason: str) -> Dict[str, str]:
    """Candidate and trial adoption input: a required declared operator and an optional reason.

    An omitted reason becomes the caller's ``default_reason``; the admitted pair is the one the command receipt and
    the plan history both record.
    """
    if not keys_conform(value, ("declared_operator",), ("reason",)):
        raise WorkbenchCommandRejected("invalid_input", "请填写经办人（采用原因选填），不要包含其他内容。", 400)
    return adoption_fields(value, default_reason=default_reason)


def adoption_fields(value, *, default_reason: str) -> Dict[str, str]:
    """The admitted declared operator and reason of an adoption input whose key set the caller already admitted: it
    holds ``declared_operator`` and may hold ``reason``; an omitted reason becomes ``default_reason``."""
    result = {"reason": default_reason}
    for key, limit, label in (("reason", 1000, "采用原因"), ("declared_operator", 100, "经办人")):
        if key not in value:  # 只有原因可以省略，经办人已由键集保证必有。
            continue
        text = value[key]
        if not is_filled_text(text, limit):
            raise WorkbenchCommandRejected(
                "invalid_input", f"{label}不能为空、超过 {limit} 字或包含无效字符。", 422, fields=(key,)
            )
        result[key] = text.strip()
    return result
