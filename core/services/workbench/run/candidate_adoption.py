"""Read-only preview, then serialized revalidation and one durable adoption receipt."""

from functools import partial

from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_run_adoption import (
    ADOPT_ACTION,
    CandidateAdoptionBlocked,
    CandidateAdoptionEvidence,
    adoption_input,
)
from core.models.workbench_run_job import validate_run_ref
from core.services.workbench.history_entries.writer import record_candidate_adoption_entry
from core.services.workbench.plan.official_persistence import (
    generation_adoption_labels,
    generation_resource,
    persist_official_plan_in_tx,
)

from .adoption_host import AdoptionCommandHost
from .candidate_adoption_validation import adoption_provenance_and_snapshots, validate_adoption


def _persist_adoption_in_tx(
    conn, evidence: CandidateAdoptionEvidence, intent, request_key, *, application_operator, adopted_at
):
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
    written = persist_official_plan_in_tx(
        conn,
        prepared=evidence.prepared,
        payload=evidence.outcome.validated_payload,
        baseline=evidence.baseline,
        provenance=provenance,
        task_snapshots=task_snapshots,
        deferred_reasons=evidence.deferred_reasons,
        audit=audit,
        application_operator=application_operator,
        adopted_at=adopted_at,
        adoption_labels=generation_adoption_labels(evidence.generation_facts),
        frozen_resource=partial(generation_resource, evidence.generation_facts),
    )
    plan = {**written.official_plan, "source_run_ref": evidence.run_ref}
    return WorkbenchCommandOutcome(
        "committed",
        {"candidate_ref": evidence.candidate_ref, "run_ref": evidence.run_ref, "official_plan": plan,
         "row_count": written.row_count},
        after_receipt=lambda receipt_ref, committed_at_utc: record_candidate_adoption_entry(
            conn,
            request_key=request_key,
            receipt_ref=receipt_ref,
            committed_at_utc=committed_at_utc,
            provenance=provenance,
            capture=evidence.capture,
            facts=evidence.generation_facts,
            receipt=evidence.receipt,
            candidate=evidence.candidate,
            tasks=evidence.tasks,
            plan_ref=plan["plan_ref"],
            plan_version=plan["version"],
            adopted_at=written.adopted_second,
            schedule_time=written.schedule_time,
        ),
    )


class WorkbenchRunCandidateAdoptionService(AdoptionCommandHost):
    _action = ADOPT_ACTION
    _blocked_error = CandidateAdoptionBlocked
    _disabled_code = "candidate_adoption_not_connected"
    _outer_message = "Candidate adoption must own the outer transaction"
    _busy_message = "正在排产，这次采用没有执行，正式计划没有改动。请等排产结束后点「重新预检」，核对通过后再确认采用。"

    def preview(self, candidate_ref):
        self._outer()
        validate_run_ref(candidate_ref)
        try:
            evidence = self._prepare_preview(candidate_ref, validate_adoption)
        except WorkbenchCommandRejected as exc:
            if not isinstance(exc, CandidateAdoptionBlocked) and (exc.code != "snapshot_stale" or not exc.conflicts):
                raise
            reason = {"code": exc.code, "message": str(exc), "severity": "blocker"}
            issues = (
                exc.conflicts
                if exc.conflicts and exc.conflicts[0]["code"] == exc.code
                else [reason, *exc.conflicts]
            )
            return {
                "candidate_ref": candidate_ref,
                "validation": {"status": "blocked", "can_adopt": False, "issues": issues},
                "write_context": {
                    "write_token": None,
                    "expires_at": None,
                    "capabilities": {ADOPT_ACTION: False},
                    "blocked_reasons": issues,
                },
            }
        return {"candidate_ref": candidate_ref, "run_ref": evidence.run_ref,
                **self._preview_result(candidate_ref, evidence, warnings=())}

    def adopt(self, candidate_ref, write_token, request_key, value):
        validate_run_ref(candidate_ref)
        intent = adoption_input(value, default_reason="正式采用排产方案")

        def validate(conn, ref, confirm_snapshot, *, evaluated_at):
            evidence = validate_adoption(conn, ref, evaluated_at=evaluated_at)
            confirm_snapshot(evidence.snapshot)
            return evidence

        return self._execute_adoption(candidate_ref, write_token, request_key, intent,
                                      validate=validate, persist=_persist_adoption_in_tx)
