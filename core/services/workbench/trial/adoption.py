"""One saved scenario or transactional save-and-adopt, one official adoption and durable receipt."""

import getpass
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

from core.models.schedule_arrangement import ValidatedSchedulePayload
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_run_adoption import adoption_input
from core.models.workbench_run_compute import EntryDigests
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
from core.services.workbench import messages
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.trial_origin import TrialOrigin
from core.services.workbench.facts.trial_policy import admitted_draft_scalars, load_draft
from core.services.workbench.facts.trial_scenario_archive import (
    load_scenario_scalar_header,
    rename_issue_task_refs,
    scenario_issue_refs,
)
from core.services.workbench.history_entries.writer import prepare_trial_adoption_digests, record_adoption_entry
from core.services.workbench.plan.official_persistence import (
    PreparedOfficialPlan,
    prepare_official_plan,
    write_official_plan_in_tx,
)
from core.services.workbench.run.adoption_host import AdoptionCommandHost
from core.services.workbench.run.preflight_facts import LivePreflightFacts
from core.shared.refs import new_ref
from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository, official_adoption_entry
from data.repositories.workbench_preflight_facts_repo import WorkbenchActiveScopeRepository
from data.repositories.workbench_trial_repo import WorkbenchTrialRepository

from .adoptable_work import check_trial_adoptable_work
from .adoption_gates import (
    VerifiedAdoptionPlan,
    bind_admitted_capture,
    early_adoption_gate,
    verify_adoption_gates,
)
from .adoption_validation import (
    adoption_error_boundary,
    assemble_adoption_evidence,
    validate_trial_adoption,
    validate_trial_adoption_preview,
)
from .facts import TRIAL_DRAFT_READ_SOURCE_KEYS, materialize_trial_checks, project_live, read_live_context
from .impacts import impact_color_summary
from .scenario_build import (
    BuiltScenario,
    ScenarioWrite,
    encode_prepared_scenario,
    evaluate_scenario_for_adopt,
    prepare_scenario_for_adopt,
    scenario_operation_effort,
    scenario_write,
    write_scenario,
)


def read_trial_scenario_adoption(conn, scenario_ref: str) -> Dict[str, Any]:
    """Read the single official adoption entry (if any) for one saved scenario in one read snapshot."""
    reference(scenario_ref)
    with candidate_read_snapshot(conn):
        _, header = load_scenario_scalar_header(conn, scenario_ref)
        entry = official_adoption_entry(conn, source_kind="trial_adoption", ref_value=scenario_ref)
        if entry is None:
            return {"adoption": None}
        latest_version = SchedulePlanQueryRepository(conn).latest_version()
    version = entry["version"]
    return {
        "adoption": {
            "receipt_ref": entry["receipt_ref"],
            "request_key": entry["request_key"],
            "scenario_ref": header["scenario_ref"],
            "draft_ref": header["draft_ref"],
            "saved_by": header["local_operator"],
            "save_request_key": header["request_key"],
            "committed_at_utc": entry["committed_at_utc"],
            "committed_plan": {
                "plan_ref": entry["plan_ref"],
                "version": version,
                "row_count": entry["op_count"],
            },
            "current_state": "current" if version == latest_version else "historical",
            "adoption": {
                key: entry[key] for key in ("reason", "declared_operator", "application_operator", "adopted_at")
            },
        }
    }


@dataclass(frozen=True)
class _PreparedTrialAdoption:
    """One validated trial adoption ready to write, only what its write consumes: the scenario and draft it adopts,
    its provenance, its request key, its official plan and its history entry digests."""

    scenario_ref: str
    draft_ref: str
    provenance: Dict[str, Any]
    request_key: str
    plan: PreparedOfficialPlan
    entry_digests: EntryDigests


def _prepare_trial_adoption(
    evidence: TrialAdoptionEvidence, intent, request_key, *, application_operator
) -> _PreparedTrialAdoption:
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
    plan = prepare_official_plan(
        prepared=evidence.prepared,
        payload=evidence.payload,
        baseline=evidence.baseline,
        provenance=evidence.provenance,
        task_snapshots=evidence.task_snapshots,
        deferred_reasons=evidence.deferred_reasons,
        audit=audit,
        application_operator=application_operator,
        adopted_at=evidence.evaluated_at,
        adoption_labels=evidence.adoption_labels,
        # 冻结实绩段归建稿准入：按段上的永久身份取建稿时的名称。
        frozen_resource=lambda kind, key: evidence.labels.current_resource(kind, refs[kind, key], new_slot=False),
        run_window=evidence.run_window,
    )
    return _PreparedTrialAdoption(
        evidence.scenario_ref,
        evidence.draft_ref,
        evidence.provenance,
        request_key,
        plan,
        prepare_trial_adoption_digests(evidence.scenario_ref, evidence.scenario),
    )


def _write_trial_adoption_in_tx(conn, prepared: _PreparedTrialAdoption) -> WorkbenchCommandOutcome:
    written = write_official_plan_in_tx(conn, prepared.plan)
    plan = {
        **written.official_plan,
        "source_scenario_ref": prepared.scenario_ref,
        "source_draft_ref": prepared.draft_ref,
    }
    return WorkbenchCommandOutcome(
        "committed",
        {
            "scenario_ref": prepared.scenario_ref,
            "draft_ref": prepared.draft_ref,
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


class WorkbenchTrialAdoptionService(AdoptionCommandHost):
    _action = ADOPT_ACTION
    _blocked_error = TrialAdoptionBlocked
    _disabled_code = "scenario_adoption_not_connected"
    _outer_message = "Scenario adoption must own the outer transaction"
    _busy_message = "正在排产，请等排产结束后点「重新预检」，核对通过后再确认正式采用。"

    def preview(self, scenario_ref):
        self._outer()
        reference(scenario_ref)
        try:
            evidence = self._prepare_preview(scenario_ref, validate_trial_adoption_preview)
        except TrialAdoptionBlocked as exc:
            return {
                "scenario_ref": scenario_ref,
                "validation": {"status": "blocked", "can_adopt": False, "issues": exc.issues},
                "write_context": {
                    "write_token": None,
                    "expires_at": None,
                    "capabilities": {ADOPT_ACTION: False},
                    "blocked_reasons": exc.issues,
                },
            }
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

        def prefetch(ticket):
            evidence, stamp = validate_trial_adoption(self.conn, scenario_ref, clock=self.clock)
            ticket.confirm_snapshot(evidence.snapshot)
            return _prepare_trial_adoption(evidence, intent, request_key, application_operator=getpass.getuser()), stamp

        return self._execute_adoption(
            scenario_ref,
            write_token,
            request_key,
            intent,
            prefetch=prefetch,
            write=partial(_write_trial_adoption_in_tx, self.conn),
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
    def payload(self) -> ValidatedSchedulePayload:
        return self.plan.payload


class _LoadedDraftAdoption(NamedTuple):
    """An editing draft and its sealed live read (``read_live_context``, one ``LivePreflightFacts.open``) as its read
    transaction read them, and the draft's write snapshot."""

    head: Dict[str, Any]
    rows: List[Dict[str, Any]]
    read: Dict[str, Any]
    snapshot: Dict[str, Any]


def _load_draft_save_and_adopt(
    conn,
    draft_ref: str,
    *,
    clock: Callable[[], datetime],
    expected_revision: Optional[int],
    confirm_snapshot: Optional[Callable[[Dict[str, Any]], None]],
) -> _LoadedDraftAdoption:
    """Read an editing draft for saving and adopting it in one short read transaction, its live facts one managed read
    (``LivePreflightFacts.open``) from the early gate on, sealed when this returns. The draft's scalar head and admitted
    scalars are checked first (its revision, that it is still editing, the write ticket and the early gate), so a stale
    or blocked draft never reads its archives or the execution ledger; one the early gate blocks leaves that read
    sealed with no write stamp. The check's moment is ``clock`` sampled once after the first read."""
    with candidate_read_snapshot(conn):
        repo = WorkbenchTrialRepository(conn)
        header = repo.draft_scalar_header(draft_ref)
        evaluated_at = clock()
        if header is None:
            reject("entity_not_found", "未找到该试调草稿，请刷新列表后重新选择。", 404)
        if expected_revision is not None and header["revision"] != expected_revision:
            raise WorkbenchCommandRejected("stale_write", messages.STALE)
        if header["status"] != "editing":
            if confirm_snapshot is not None:
                raise WorkbenchCommandRejected("stale_write", messages.STALE)
            raise TrialAdoptionBlocked("draft_closed", "该草稿已放弃，只能查看不能修改。")
        admitted = admitted_draft_scalars(repo, draft_ref)
        snapshot = draft_write_snapshot(
            header,
            baseline_ref=admitted.baseline["plan_ref"],
            baseline_version=admitted.baseline["version"],
        )
        if confirm_snapshot is not None:
            confirm_snapshot(snapshot)
        latest_head = WorkbenchActiveScopeRepository(conn).latest_official_head()
        with LivePreflightFacts.open(conn, stamp_keys=TRIAL_DRAFT_READ_SOURCE_KEYS) as facts:
            early_adoption_gate(facts, admitted, latest_head)
            archives = repo.draft_archives(draft_ref)
            head, rows, source = load_draft(repo, {**header, **archives}, names=True)
            origin = TrialOrigin.saved(head["admission"], rows, source)
            bind_admitted_capture(facts, head["admission"], origin, latest_head)
            read = read_live_context(facts, origin, baseline=head["admission"]["baseline"], evaluated_at=evaluated_at)
            materialize_trial_checks(facts.capture, rows)
    return _LoadedDraftAdoption(head, rows, read, snapshot)


def _prepare_draft_save_and_adopt(
    loaded: _LoadedDraftAdoption, *, scenario_ref: str, name: str
) -> _PreparedSaveAndAdopt:
    """Check a loaded draft through every adoption gate and build its scenario, with no transaction open."""
    head, rows, read, snapshot = loaded
    live = project_live(read)
    scenario_rows, evaluation = evaluate_scenario_for_adopt(head, rows, live)
    try:
        plan = verify_adoption_gates(
            head["admission"],
            live["origin"],
            scenario_rows,
            live,
            evaluation,
            saved_scenario=None,
        )
        operation_effort = scenario_operation_effort(head, scenario_rows, evaluation, live)
        check_trial_adoptable_work(
            plan.prepared,
            plan.payload,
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
        saved_at=live["evaluated_at"].isoformat(timespec="seconds"),
    )
    return _PreparedSaveAndAdopt(
        built=encode_prepared_scenario(prepared),
        baseline=head["admission"]["baseline"],
        snapshot=snapshot,
        plan=plan,
        warnings=evaluation.issues,
    )


def _preview_save_and_adopt(conn, draft_ref: str, *, clock, expected_revision: int) -> _PreparedSaveAndAdopt:
    with adoption_error_boundary():
        loaded = _load_draft_save_and_adopt(
            conn, draft_ref, clock=clock, expected_revision=expected_revision, confirm_snapshot=None
        )
        return _prepare_draft_save_and_adopt(loaded, scenario_ref=new_ref(), name="")


@dataclass(frozen=True)
class _PreparedSaveAndAdoptWrite:
    """A save-and-adopt ready to write: what saving its scenario writes, its local operator and its prepared adoption
    (whose request key the save records too)."""

    scenario: ScenarioWrite
    application_operator: str
    adoption: _PreparedTrialAdoption


def _write_save_and_adopt_in_tx(conn, prepared: _PreparedSaveAndAdoptWrite) -> WorkbenchCommandOutcome:
    scenario = prepared.scenario
    write_scenario(conn, scenario, request_key=prepared.adoption.request_key, actor=prepared.application_operator)
    outcome = _write_trial_adoption_in_tx(conn, prepared.adoption)
    return WorkbenchCommandOutcome(
        outcome.result,
        {**outcome.data, "scenario_name": scenario.name},
        after_receipt=outcome.after_receipt,
    )


class WorkbenchTrialSaveAndAdoptService(AdoptionCommandHost):
    """Save an editing draft as a scenario, write its impacts and adopt it in one write transaction."""

    _action = SAVE_AND_ADOPT
    _blocked_error = TrialAdoptionBlocked
    _disabled_code = "scenario_adoption_not_connected"
    _outer_message = "Scenario adoption must own the outer transaction"
    _busy_message = "正在排产，请等排产结束后点「重新预检」，核对通过后再点「确认保存并采用」。"

    def preview_save_and_adopt(self, draft_ref, *, expected_revision: int):
        self._outer()
        reference(draft_ref)
        try:
            evidence: _PreparedSaveAndAdopt = self._prepare_preview(
                draft_ref, partial(_preview_save_and_adopt, expected_revision=expected_revision)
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

        def prefetch(ticket):
            scenario_ref = new_ref()
            with adoption_error_boundary():
                loaded = _load_draft_save_and_adopt(
                    self.conn,
                    draft_ref,
                    clock=self.clock,
                    expected_revision=None,
                    confirm_snapshot=ticket.confirm_snapshot,
                )
                prepared = _prepare_draft_save_and_adopt(loaded, scenario_ref=scenario_ref, name=intent["name"])
                evidence = assemble_adoption_evidence(
                    scenario_ref=scenario_ref,
                    scenario=prepared.built.scenario,
                    baseline=prepared.baseline,
                    snapshot=prepared.snapshot,
                    plan=prepared.plan,
                    evaluated_at=loaded.read["evaluated_at"],
                )
            application_operator = getpass.getuser()
            adoption = _prepare_trial_adoption(evidence, intent, request_key, application_operator=application_operator)
            stamp = loaded.read["preflight_facts"].stamp
            return _PreparedSaveAndAdoptWrite(scenario_write(prepared.built), application_operator, adoption), stamp

        return self._execute_adoption(
            draft_ref,
            write_token,
            request_key,
            intent,
            prefetch=prefetch,
            write=partial(_write_save_and_adopt_in_tx, self.conn),
        )
