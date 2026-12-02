"""One saved scenario, one transactional official adoption and durable receipt."""

from core.models.workbench_command import WorkbenchCommandOutcome
from core.models.workbench_run_adoption import adoption_input
from core.models.workbench_trial import reference
from core.models.workbench_trial_adoption import ADOPT_ACTION, TrialAdoptionBlocked, TrialAdoptionEvidence
from core.services.workbench.history_entries.writer import record_trial_adoption_entry
from core.services.workbench.plan.official_persistence import persist_official_plan_in_tx
from core.services.workbench.run.adoption_host import AdoptionCommandHost

from .adoption_validation import validate_trial_adoption


def _persist_trial_adoption_in_tx(
    conn, evidence: TrialAdoptionEvidence, intent, request_key, *, application_operator, adopted_at
):
    audit = {
        "source": "workbench_trial_adoption",
        "action": "adopt_trial_scenario",
        "request_key": request_key,
        "scenario_ref": evidence.scenario_ref,
        "draft_ref": evidence.draft_ref,
        "reason": intent["reason"],
        "declared_operator": intent["declared_operator"],
    }
    written = persist_official_plan_in_tx(
        conn,
        prepared=evidence.prepared,
        payload=evidence.outcome.validated_payload,
        baseline=evidence.baseline,
        provenance=evidence.provenance,
        task_snapshots=evidence.task_snapshots,
        audit=audit,
        application_operator=application_operator,
        adopted_at=adopted_at,
        run_window=evidence.run_window,
    )
    plan = {**written.official_plan, "source_scenario_ref": evidence.scenario_ref,
            "source_draft_ref": evidence.draft_ref}
    return WorkbenchCommandOutcome(
        "committed",
        {"scenario_ref": evidence.scenario_ref, "draft_ref": evidence.draft_ref, "official_plan": plan,
         "row_count": written.row_count},
        after_receipt=lambda receipt_ref, committed_at_utc: record_trial_adoption_entry(
            conn,
            request_key=request_key,
            receipt_ref=receipt_ref,
            committed_at_utc=committed_at_utc,
            scenario=evidence.scenario,
            provenance=evidence.provenance,
            plan_ref=plan["plan_ref"],
            plan_version=plan["version"],
            adopted_at=written.adopted_second,
            schedule_time=written.schedule_time,
        ),
    )


class WorkbenchTrialAdoptionService(AdoptionCommandHost):
    _action = ADOPT_ACTION
    _blocked_error = TrialAdoptionBlocked
    _disabled_code = "scenario_adoption_not_connected"
    _outer_message = "Scenario adoption must own the outer transaction"
    _busy_message = "正在排产，这次采用没有执行。请等排产结束后点「重新预检」，核对通过后再确认采用。"

    def preview(self, scenario_ref):
        self._outer()
        reference(scenario_ref)
        try:
            evidence = self._prepare_preview(scenario_ref, validate_trial_adoption)
        except TrialAdoptionBlocked as exc:
            return {"scenario_ref": scenario_ref,
                    "validation": {"status": "blocked", "can_adopt": False, "issues": exc.issues},
                    "write_context": {"write_token": None, "expires_at": None,
                        "capabilities": {ADOPT_ACTION: False}, "blocked_reasons": exc.issues}}
        return {
            "scenario_ref": scenario_ref,
            "draft_ref": evidence.draft_ref,
            "scenario_task_count": evidence.scenario_task_count,
            **self._preview_result(scenario_ref, evidence),
        }

    def adopt(self, scenario_ref, write_token, request_key, value):
        reference(scenario_ref)
        intent = adoption_input(value)
        return self._execute_adoption(scenario_ref, write_token, request_key, intent,
                                      validate=validate_trial_adoption, persist=_persist_trial_adoption_in_tx)
