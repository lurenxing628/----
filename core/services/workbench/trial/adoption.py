"""One saved scenario or transactional save-and-adopt, one official adoption and durable receipt."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, Optional, Tuple

from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_run_adoption import adoption_input
from core.models.workbench_trial import (
    SAVE_AND_ADOPT,
    draft_write_snapshot,
    reference,
    reject,
    save_and_adopt_input,
)
from core.models.workbench_trial_adoption import (
    ADOPT_ACTION,
    TrialAdoptionBlocked,
    TrialAdoptionEvidence,
)
from core.services.scheduler.execution.execution_ledger_adapter import ledger_read_snapshot
from core.services.workbench import messages
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.trial_origin import TrialOrigin
from core.services.workbench.facts.trial_policy import admitted_draft_scalars, load_draft
from core.services.workbench.facts.trial_scenario_archive import rename_issue_task_refs, scenario_issue_refs
from core.services.workbench.history_entries.writer import record_trial_adoption_entry
from core.services.workbench.plan.official_persistence import persist_official_plan_in_tx
from core.services.workbench.run.adoption_host import AdoptionCommandHost
from core.shared.refs import new_ref
from data.repositories.workbench_trial_repo import WorkbenchTrialRepository

from .adoptable_work import check_trial_adoptable_work
from .adoption_gates import (
    VerifiedAdoptionPlan,
    admit_adoption_capture,
    bind_admitted_capture,
    verify_adoption_gates,
)
from .adoption_validation import (
    adoption_error_boundary,
    assemble_adoption_evidence,
    validate_trial_adoption,
    validate_trial_adoption_preview,
)
from .facts import live_context
from .impacts import impact_color_summary, persist_trial_impacts
from .scenario_build import (
    BuiltScenario,
    encode_prepared_scenario,
    evaluate_scenario_for_adopt,
    prepare_scenario_for_adopt,
    scenario_operation_effort,
)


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
    refs = evidence.prepared.facts.refs
    written = persist_official_plan_in_tx(
        conn,
        prepared=evidence.prepared,
        payload=evidence.outcome.validated_payload,
        baseline=evidence.baseline,
        provenance=evidence.provenance,
        task_snapshots=evidence.task_snapshots,
        deferred_reasons=evidence.deferred_reasons,
        audit=audit,
        application_operator=application_operator,
        adopted_at=adopted_at,
        adoption_labels=evidence.adoption_labels,
        # 冻结实绩段归建稿准入：按段上的永久身份取建稿时的名称。
        frozen_resource=lambda kind, key: evidence.labels.current_resource(kind, refs[kind, key], new_slot=False),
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
            evidence = self._prepare_preview(scenario_ref, validate_trial_adoption_preview)
        except TrialAdoptionBlocked as exc:
            return {"scenario_ref": scenario_ref,
                    "validation": {"status": "blocked", "can_adopt": False, "issues": exc.issues},
                    "write_context": {"write_token": None, "expires_at": None,
                        "capabilities": {ADOPT_ACTION: False}, "blocked_reasons": exc.issues}}
        return {
            "scenario_ref": scenario_ref,
            "draft_ref": evidence.draft_ref,
            "scenario_task_count": evidence.scenario_task_count,
            "impact_summary": evidence.impact_summary,
            **self._preview_result(scenario_ref, evidence, warnings=evidence.warnings),
        }

    def adopt(self, scenario_ref, write_token, request_key, value):
        reference(scenario_ref)
        intent = adoption_input(value, default_reason="正式采用试调方案")

        def validate(conn, ref, confirm_snapshot, *, evaluated_at):
            evidence = validate_trial_adoption(conn, ref, evaluated_at=evaluated_at)
            confirm_snapshot(evidence.snapshot)
            return evidence

        return self._execute_adoption(
            scenario_ref,
            write_token,
            request_key,
            intent,
            validate=validate,
            persist=_persist_trial_adoption_in_tx,
        )


@dataclass(frozen=True)
class _PreparedSaveAndAdopt:
    """Validated draft ready for preview response or commit-only adoption evidence assembly."""

    built: BuiltScenario
    baseline: Dict[str, Any]
    snapshot: Dict[str, Any]
    plan: VerifiedAdoptionPlan
    warnings: Tuple[Dict[str, Any], ...]

    @property
    def outcome(self) -> Any:
        return self.plan.outcome


@dataclass(frozen=True)
class _SaveAndAdoptEvidence:
    """Built scenario plus its full commit-ready adoption evidence."""

    built: BuiltScenario
    adoption: TrialAdoptionEvidence


def _prepare_draft_save_and_adopt(
    conn,
    draft_ref: str,
    *,
    scenario_ref: str,
    name: str,
    evaluated_at: datetime,
    expected_revision: Optional[int],
    confirm_snapshot: Optional[Callable[[Dict[str, Any]], None]],
) -> _PreparedSaveAndAdopt:
    with adoption_error_boundary():
        with candidate_read_snapshot(conn):
            repo = WorkbenchTrialRepository(conn)
            header = repo.draft_scalar_header(draft_ref)
            if header is None:
                reject("entity_not_found", "未找到指定草稿，未改查其他草稿或最新计划。", 404)
            if expected_revision is not None and header["revision"] != expected_revision:
                raise WorkbenchCommandRejected("stale_write", messages.STALE)
            if header["status"] != "editing":
                if confirm_snapshot is not None:
                    raise WorkbenchCommandRejected("stale_write", messages.STALE)
                raise TrialAdoptionBlocked("draft_closed", "该草稿已明确放弃，只能读取原记录。")
            admitted = admitted_draft_scalars(repo, draft_ref)
            snapshot = draft_write_snapshot(
                header,
                baseline_ref=admitted.baseline["plan_ref"],
                baseline_version=admitted.baseline["version"],
            )
            if confirm_snapshot is not None:
                confirm_snapshot(snapshot)
            latest_head = repo.latest_official_head()
            capture = admit_adoption_capture(conn, admitted, latest_head)
            archives = repo.draft_archives(draft_ref)
            head, rows, source = load_draft(repo, {**header, **archives})
            origin = TrialOrigin.saved(head["admission"], rows, source)
            bind_admitted_capture(conn, capture, head["admission"], origin, latest_head["version"])
            baseline = head["admission"]["baseline"]
            with ledger_read_snapshot(conn) as ledger:
                live = live_context(
                    conn,
                    origin,
                    capture,
                    ledger=ledger,
                    baseline=baseline,
                    evaluated_at=evaluated_at,
                )
                scenario_rows, evaluation = evaluate_scenario_for_adopt(head, rows, live)
                try:
                    plan = verify_adoption_gates(
                        head["admission"],
                        origin,
                        scenario_rows,
                        live,
                        evaluation,
                        saved_scenario=None,
                    )
                    operation_effort = scenario_operation_effort(head, scenario_rows, evaluation, live)
                    check_trial_adoptable_work(
                        plan.prepared,
                        plan.outcome,
                        plan.deferred_reasons,
                        live,
                        adopted_effort=operation_effort,
                    )
                except TrialAdoptionBlocked as exc:
                    # 拒绝自带的公开明细带任务定位时，就地换回草稿任务编号，原样重抛。
                    rename_issue_task_refs(exc.issues, scenario_rows, from_key="task_ref", to_key="draft_task_ref")
                    raise
                prepared = prepare_scenario_for_adopt(
                    head,
                    scenario_rows,
                    evaluation,
                    live,
                    operation_effort=operation_effort,
                    scenario_ref=scenario_ref,
                    name=name,
                    saved_at=evaluated_at.isoformat(timespec="seconds"),
                )
                built = encode_prepared_scenario(prepared)
                return _PreparedSaveAndAdopt(
                    built=built,
                    baseline=baseline,
                    snapshot=snapshot,
                    plan=plan,
                    warnings=evaluation.issues,
                )


def _validate_draft_save_and_adopt(
    conn,
    draft_ref: str,
    *,
    name: str,
    evaluated_at: datetime,
    confirm_snapshot: Callable[[Dict[str, Any]], None],
) -> _SaveAndAdoptEvidence:
    scenario_ref = new_ref()
    prepared = _prepare_draft_save_and_adopt(
        conn,
        draft_ref,
        scenario_ref=scenario_ref,
        name=name,
        evaluated_at=evaluated_at,
        expected_revision=None,
        confirm_snapshot=confirm_snapshot,
    )
    with adoption_error_boundary():
        adoption = assemble_adoption_evidence(
            scenario_ref=scenario_ref,
            scenario=prepared.built.scenario,
            baseline=prepared.baseline,
            snapshot=prepared.snapshot,
            plan=prepared.plan,
        )
    return _SaveAndAdoptEvidence(built=prepared.built, adoption=adoption)


def _persist_save_and_adopt_in_tx(
    conn,
    evidence: _SaveAndAdoptEvidence,
    intent,
    request_key,
    *,
    application_operator,
    adopted_at,
):
    built = evidence.built
    head = built.scenario.head
    saved = built.scenario.saved
    WorkbenchTrialRepository(conn).save(
        head,
        saved,
        built.encoded,
        built.resources_json,
        request_key,
        application_operator,
        saved["saved_at"],
    )
    persist_trial_impacts(
        conn,
        head["admission"],
        scenario_ref=saved["scenario_ref"],
        classified_rows=built.impact_rows,
    )
    outcome = _persist_trial_adoption_in_tx(
        conn,
        evidence.adoption,
        intent,
        request_key,
        application_operator=application_operator,
        adopted_at=adopted_at,
    )
    return WorkbenchCommandOutcome(
        outcome.result,
        {**outcome.data, "scenario_name": saved["name"]},
        after_receipt=outcome.after_receipt,
    )


class WorkbenchTrialSaveAndAdoptService(AdoptionCommandHost):
    """Save an editing draft as a scenario, write its impacts and adopt it in one write transaction."""

    _action = SAVE_AND_ADOPT
    _blocked_error = TrialAdoptionBlocked
    _disabled_code = "scenario_adoption_not_connected"
    _outer_message = "Scenario adoption must own the outer transaction"
    _busy_message = "正在排产，这次保存并采用没有执行。请等排产结束后点「重新预检」，核对通过后再确认采用。"

    def preview_save_and_adopt(self, draft_ref, *, expected_revision: int):
        self._outer()
        reference(draft_ref)
        try:
            evidence = self._prepare_preview(
                draft_ref,
                lambda conn, ref, *, evaluated_at: _prepare_draft_save_and_adopt(
                    conn,
                    ref,
                    scenario_ref=new_ref(),
                    name="",
                    evaluated_at=evaluated_at,
                    expected_revision=expected_revision,
                    confirm_snapshot=None,
                ),
            )
        except TrialAdoptionBlocked as exc:
            return {
                "draft_ref": draft_ref,
                "validation": {"status": "blocked", "can_adopt": False, "issues": exc.issues},
                "write_context": {
                    "write_token": None,
                    "expires_at": None,
                    "capabilities": {SAVE_AND_ADOPT: False},
                    "blocked_reasons": exc.issues,
                },
            }
        # 方案自己的核对明细原样留在归档里；带任务定位的预检警告另换成草稿任务编号的新行。
        warnings = scenario_issue_refs(
            evidence.warnings, evidence.built.scenario.rows, from_key="task_ref", to_key="draft_task_ref"
        )
        return {
            "draft_ref": draft_ref,
            "impact_summary": impact_color_summary(evidence.built.impact_rows),
            **self._preview_result(draft_ref, evidence, warnings=warnings),
        }

    def save_and_adopt(self, draft_ref, write_token, request_key, value):
        reference(draft_ref)
        intent = save_and_adopt_input(value)
        return self._execute_adoption(
            draft_ref,
            write_token,
            request_key,
            intent,
            validate=lambda conn, ref, confirm_snapshot, *, evaluated_at: _validate_draft_save_and_adopt(
                conn,
                ref,
                name=intent["name"],
                evaluated_at=evaluated_at,
                confirm_snapshot=confirm_snapshot,
            ),
            persist=_persist_save_and_adopt_in_tx,
        )
