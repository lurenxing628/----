"""Read-only preview, then a validated adoption prepared outside the write lock and one durable official plan."""

import getpass
import hashlib
import uuid
from dataclasses import dataclass
from functools import partial
from typing import Any, Callable, Dict, Mapping, Optional

from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_run_adoption import (
    ADOPT_ACTION,
    CandidateAdoptionBlocked,
    CandidateAdoptionEvidence,
    adoption_input,
)
from core.models.workbench_run_job import validate_run_ref
from core.services.workbench import messages
from core.services.workbench.plan.official_persistence import (
    PreparedOfficialPlan,
    generation_adoption_labels,
    generation_resource,
    prepare_official_plan,
    write_official_plan_in_tx,
)
from core.shared.strict_json import canonical_json

from .adoption_host import AdoptionCommandHost
from .candidate_adoption_validation import (
    admit_loaded_adoption,
    adoption_provenance_and_snapshots,
    load_adoption,
    validate_admitted_adoption,
    validate_adoption,
)


def _digest_preview(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class _PreparedCandidateAdoption:
    """One validated candidate adoption ready to write under the write lock."""

    candidate_ref: str
    run_ref: str
    plan: PreparedOfficialPlan


def _prepare_adoption(
    evidence: CandidateAdoptionEvidence,
    intent,
    request_key: str,
    *,
    receipt_ref: str,
    application_operator: str,
    adopted_at,
) -> _PreparedCandidateAdoption:
    provenance, task_snapshots = adoption_provenance_and_snapshots(evidence)
    audit = {
        "source": "workbench_candidate_adoption",
        "action": "adopt_run_candidate",
        "request_key": request_key,
        "candidate_ref": evidence.candidate_ref,
        "run_ref": evidence.run_ref,
        "reason": intent["reason"],
        "declared_operator": intent["declared_operator"],
    }
    plan = prepare_official_plan(
        prepared=evidence.prepared,
        payload=evidence.payload,
        baseline=evidence.baseline,
        provenance=provenance,
        task_snapshots=task_snapshots,
        deferred_reasons=evidence.deferred_reasons,
        audit=audit,
        receipt_ref=receipt_ref,
        application_operator=application_operator,
        adopted_at=adopted_at,
        adoption_labels=generation_adoption_labels(evidence.generation_facts),
        frozen_resource=partial(generation_resource, evidence.generation_facts),
    )
    return _PreparedCandidateAdoption(evidence.candidate_ref, evidence.run_ref, plan)


def _write_adoption_in_tx(conn, prepared: _PreparedCandidateAdoption) -> WorkbenchCommandOutcome:
    written = write_official_plan_in_tx(conn, prepared.plan)
    plan = {**written.official_plan, "source_run_ref": prepared.run_ref}
    return WorkbenchCommandOutcome(
        "committed",
        {
            "candidate_ref": prepared.candidate_ref,
            "run_ref": prepared.run_ref,
            "official_plan": plan,
            "row_count": written.row_count,
        },
    )


class WorkbenchRunCandidateAdoptionService(AdoptionCommandHost):
    _action = ADOPT_ACTION
    _blocked_error = CandidateAdoptionBlocked
    _disabled_code = "candidate_adoption_not_connected"
    _outer_message = "Candidate adoption must own the outer transaction"

    def _valid_preview_payload(self, candidate_ref: str, evidence: CandidateAdoptionEvidence) -> Dict[str, Any]:
        return {
            "candidate_ref": candidate_ref,
            "run_ref": evidence.run_ref,
            **self._preview_result(evidence, warnings=()),
        }

    def preview(self, candidate_ref: str) -> Dict[str, Any]:
        self._outer()
        validate_run_ref(candidate_ref)
        try:
            evidence = self._prepare_preview(candidate_ref, validate_adoption)
        except WorkbenchCommandRejected as exc:
            if not isinstance(exc, CandidateAdoptionBlocked) and (exc.code != "snapshot_stale" or not exc.conflicts):
                raise
            reason = {"code": exc.code, "message": str(exc), "severity": "blocker"}
            issues = (
                exc.conflicts if exc.conflicts and exc.conflicts[0]["code"] == exc.code else [reason, *exc.conflicts]
            )
            return {
                "candidate_ref": candidate_ref,
                "validation": {"status": "blocked", "can_adopt": False, "issues": issues},
                "capabilities": {ADOPT_ACTION: False},
                "blocked_reasons": issues,
            }
        return self._valid_preview_payload(candidate_ref, evidence)

    def adopt(
        self,
        candidate_ref: str,
        request_key: str,
        value: Any,
        *,
        expected_snapshot: Optional[Mapping[str, Any]] = None,
        expected_preview_digest: Optional[str] = None,
        confirm_in_lock: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        validate_run_ref(candidate_ref)
        intent = adoption_input(value, default_reason="正式采用排产方案")
        receipt_ref = uuid.uuid4().hex

        def _confirm_in_lock(_prepared: _PreparedCandidateAdoption) -> None:
            if confirm_in_lock is not None:
                confirm_in_lock()

        def prefetch():
            loaded = load_adoption(self.conn, candidate_ref, clock=self.clock)
            # 新鲜度复核先于预检基线核对：正式计划已变的合法旧预检照常报过期与现场分裂明细，不被基线核对抢报 stale_write。
            admitted = admit_loaded_adoption(loaded)
            if expected_snapshot is not None and admitted.snapshot != expected_snapshot:
                raise WorkbenchCommandRejected("stale_write", messages.STALE)
            evidence = validate_admitted_adoption(admitted)
            if expected_preview_digest is not None:
                if _digest_preview(self._valid_preview_payload(candidate_ref, evidence)) != expected_preview_digest:
                    raise WorkbenchCommandRejected("stale_write", messages.STALE)
            return (
                _prepare_adoption(
                    evidence,
                    intent,
                    request_key,
                    receipt_ref=receipt_ref,
                    application_operator=getpass.getuser(),
                    adopted_at=loaded.evaluated_at,
                ),
                loaded.facts.stamp,
            )

        return self._execute_adoption(
            receipt_ref=receipt_ref,
            prefetch=prefetch,
            confirm_in_lock=_confirm_in_lock,
            write=partial(_write_adoption_in_tx, self.conn),
        )
