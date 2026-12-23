"""Read-only preview, then a validated adoption prepared outside the write lock and one durable adoption receipt."""

import getpass
from dataclasses import dataclass
from functools import partial
from typing import Any, Mapping

from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_run_adoption import (
    ADOPT_ACTION,
    CandidateAdoptionBlocked,
    CandidateAdoptionEvidence,
    adoption_input,
)
from core.models.workbench_run_compute import EntryDigests
from core.models.workbench_run_job import validate_run_ref
from core.services.workbench.history_entries.writer import prepare_run_entry_digests, record_adoption_entry
from core.services.workbench.plan.official_persistence import (
    PreparedOfficialPlan,
    generation_adoption_labels,
    generation_resource,
    prepare_official_plan,
    write_official_plan_in_tx,
)

from .adoption_host import AdoptionCommandHost
from .candidate_adoption_validation import (
    admit_loaded_adoption,
    adoption_provenance_and_snapshots,
    load_adoption,
    validate_admitted_adoption,
    validate_adoption,
)


@dataclass(frozen=True)
class _PreparedCandidateAdoption:
    """One validated candidate adoption ready to write under the write lock: its official plan, its history entry
    digests and the receipt's candidate and run."""

    candidate_ref: str
    run_ref: str
    request_key: str
    provenance: Mapping[str, Any]
    plan: PreparedOfficialPlan
    entry_digests: EntryDigests


def _prepare_adoption(evidence: CandidateAdoptionEvidence, intent, request_key, *, application_operator, adopted_at):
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
        application_operator=application_operator,
        adopted_at=adopted_at,
        adoption_labels=generation_adoption_labels(evidence.generation_facts),
        frozen_resource=partial(generation_resource, evidence.generation_facts),
    )
    digests = prepare_run_entry_digests(
        evidence.run_ref,
        evidence.capture,
        evidence.generation_facts,
        evidence.receipt,
        evidence.candidate,
        evidence.tasks,
    )
    return _PreparedCandidateAdoption(evidence.candidate_ref, evidence.run_ref, request_key, provenance, plan, digests)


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
        after_receipt=lambda receipt_ref, committed_at_utc: record_adoption_entry(
            conn,
            request_key=prepared.request_key,
            receipt_ref=receipt_ref,
            committed_at_utc=committed_at_utc,
            provenance=prepared.provenance,
            entry_digests=prepared.entry_digests,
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
                exc.conflicts if exc.conflicts and exc.conflicts[0]["code"] == exc.code else [reason, *exc.conflicts]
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
        return {
            "candidate_ref": candidate_ref,
            "run_ref": evidence.run_ref,
            **self._preview_result(candidate_ref, evidence, warnings=()),
        }

    def adopt(self, candidate_ref, write_token, request_key, value):
        validate_run_ref(candidate_ref)
        intent = adoption_input(value, default_reason="正式采用排产方案")

        def prefetch(ticket):
            loaded = load_adoption(self.conn, candidate_ref, clock=self.clock)
            # 新鲜度复核先于写票快照：正式计划已变的合法旧票照常报过期与现场分裂明细，不被快照核对抢报 stale_write。
            admitted = admit_loaded_adoption(loaded)
            ticket.confirm_snapshot(admitted.snapshot)
            evidence = validate_admitted_adoption(admitted)
            return _prepare_adoption(
                evidence, intent, request_key, application_operator=getpass.getuser(), adopted_at=loaded.evaluated_at
            ), loaded.facts.stamp

        return self._execute_adoption(
            candidate_ref,
            write_token,
            request_key,
            intent,
            prefetch=prefetch,
            write=partial(_write_adoption_in_tx, self.conn),
        )
