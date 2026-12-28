"""One saved scenario or transactional save-and-adopt, one official adoption and durable receipt."""

import getpass
import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Tuple

from core.models.schedule_arrangement import ValidatedSchedulePayload
from core.models.workbench_command import SHAPE_REJECTED, WorkbenchCommandOutcome, WorkbenchCommandRejected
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
from core.services.workbench import messages
from core.services.workbench.command_prefetch import run_with_stamp_retry
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.trial_origin import TrialOrigin
from core.services.workbench.facts.trial_policy import admitted_draft_scalars, load_draft
from core.services.workbench.facts.trial_scenario_archive import load_scenario_scalar_header
from core.services.workbench.plan.official_persistence import (
    PreparedOfficialPlan,
    prepare_official_plan,
    write_official_plan_in_tx,
)
from core.services.workbench.run.adoption_host import AdoptionCommandHost
from core.services.workbench.run.preflight_facts import LivePreflightFacts
from core.shared.refs import new_ref
from core.shared.strict_json import canonical_json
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
    adoption_preview_digest,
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


_ADOPT_STALE = "本页数据已过期，试调方案尚未采用。请刷新页面后重新点「确认正式采用」。"
_SAVE_AND_ADOPT_STALE = "本页数据已过期，试调方案尚未保存或采用。请刷新页面后重新点「确认保存并采用」。"


def _strip_preview_ref(value: Any, *, require_preview: bool) -> Tuple[Optional[Any], Any]:
    if type(value) is not dict:
        if require_preview:
            reject("invalid_input", SHAPE_REJECTED, 400)
        return None, value
    if require_preview and "preview_ref" not in value:
        reject("invalid_input", SHAPE_REJECTED, 400)
    if "preview_ref" not in value:
        return None, value
    return value["preview_ref"], {key: val for key, val in value.items() if key != "preview_ref"}


@dataclass(frozen=True)
class _PreparedTrialAdoption:
    """One validated trial adoption ready to write under the write lock."""

    scenario_ref: str
    draft_ref: str
    request_key: str
    plan: PreparedOfficialPlan


def _prepare_trial_adoption(
    evidence: TrialAdoptionEvidence,
    intent,
    request_key: str,
    *,
    receipt_ref: str,
    application_operator: str,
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
        receipt_ref=receipt_ref,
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
        request_key,
        plan,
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
    )


class WorkbenchTrialAdoptionService(AdoptionCommandHost):
    _action = ADOPT_ACTION
    _blocked_error = TrialAdoptionBlocked
    _disabled_code = "scenario_adoption_not_connected"
    _outer_message = "Scenario adoption must own the outer transaction"

    def __init__(
        self,
        conn,
        *,
        integration_enabled=False,
        preview_retainer=None,
        preview_admitter=None,
        clock: Callable[[], datetime],
    ):
        super().__init__(conn, integration_enabled=integration_enabled, clock=clock)
        self.preview_retainer = preview_retainer
        self.preview_admitter = preview_admitter

    def preview(self, scenario_ref):
        self._outer()
        reference(scenario_ref)
        try:
            evidence = self._prepare_preview(scenario_ref, validate_trial_adoption_preview)
        except TrialAdoptionBlocked as exc:
            return {
                "scenario_ref": scenario_ref,
                "preview_ref": None,
                "validation": {"status": "blocked", "can_adopt": False, "issues": exc.issues},
                "capabilities": {ADOPT_ACTION: False},
                "blocked_reasons": exc.issues,
            }
        digest = adoption_preview_digest(
            scenario_ref,
            draft_ref=evidence.draft_ref,
            scenario_task_count=evidence.scenario_task_count,
            baseline=evidence.baseline,
            task_count=len(evidence.payload.schedule_rows),
            warnings=evidence.warnings,
        )
        preview_ref = (
            self.preview_retainer(
                ADOPT_ACTION,
                target_identity=(
                    "adopt",
                    scenario_ref,
                    evidence.baseline["plan_ref"],
                    evidence.baseline["version"],
                ),
                normalized_input=evidence.snapshot,
                preview_output_digest=digest,
            )
            if self.preview_retainer is not None
            else None
        )
        return {
            "scenario_ref": scenario_ref,
            "draft_ref": evidence.draft_ref,
            "scenario_task_count": evidence.scenario_task_count,
            "impact_summary": evidence.impact_summary,
            "preview_ref": preview_ref,
            **self._preview_result(evidence, warnings=evidence.warnings),
        }

    def adopt(self, scenario_ref, request_key, value):
        reference(scenario_ref)
        preview_ref, user_input = _strip_preview_ref(value, require_preview=self.preview_admitter is not None)
        intent = adoption_input(user_input, default_reason="正式采用试调方案")
        expected_snapshot: Optional[Mapping[str, Any]] = None
        expected_digest: Optional[str] = None
        admitter = self.preview_admitter
        if admitter is not None:
            record = admitter(ADOPT_ACTION, preview_ref, stale_message=_ADOPT_STALE)
            if type(record.target_identity) is not tuple or record.target_identity[:2] != ("adopt", scenario_ref):
                raise WorkbenchCommandRejected("stale_write", _ADOPT_STALE)
            expected_snapshot = record.normalized_input
            expected_digest = record.preview_output_digest
        receipt_ref = uuid.uuid4().hex

        def _confirm_preview(_prepared: _PreparedTrialAdoption) -> None:
            if admitter is not None:
                admitter(ADOPT_ACTION, preview_ref, stale_message=_ADOPT_STALE)

        def prefetch():
            evidence, stamp = validate_trial_adoption(
                self.conn,
                scenario_ref,
                clock=self.clock,
                expected_snapshot=expected_snapshot,
                expected_preview_digest=expected_digest,
            )
            return (
                _prepare_trial_adoption(
                    evidence,
                    intent,
                    request_key,
                    receipt_ref=receipt_ref,
                    application_operator=getpass.getuser(),
                ),
                stamp,
            )

        return self._execute_adoption(
            receipt_ref=receipt_ref,
            prefetch=prefetch,
            confirm_in_lock=_confirm_preview,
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
    repo: WorkbenchTrialRepository,
    header: Dict[str, Any],
    *,
    evaluated_at: datetime,
    confirm_snapshot: Optional[Callable[[Dict[str, Any]], None]],
) -> _LoadedDraftAdoption:
    """Read an editing draft's admitted scalars, archives and live facts inside the caller's read snapshot,
    sealed when this returns. Checking editing status, the write ticket and the early gate first keeps a stale
    or blocked draft from reading its archives or the execution ledger; one the early gate blocks leaves that
    read sealed with no write stamp."""
    if header["status"] != "editing":
        if confirm_snapshot is not None:
            raise WorkbenchCommandRejected("stale_write", messages.STALE)
        raise TrialAdoptionBlocked("draft_closed", "该草稿已放弃，只能查看不能修改。")
    draft_ref = header["draft_ref"]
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
        head, rows, source = load_draft(
            repo, {**header, "admission_json": repo.draft_admission_json(draft_ref)}, names=True
        )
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


@dataclass(frozen=True)
class _PreparedSaveAndAdoptWrite:
    """A save-and-adopt ready to write: what saving its scenario writes, its local operator and its prepared adoption
    (whose request key the save records too)."""

    scenario: ScenarioWrite
    application_operator: str
    adoption: _PreparedTrialAdoption


def _save_and_adopt_preview_digest(draft_ref: str, prepared: _PreparedSaveAndAdopt) -> str:
    payload = {
        "draft_ref": draft_ref,
        "draft_revision": prepared.snapshot["revision"],
        "baseline": {
            "plan_ref": prepared.baseline["plan_ref"],
            "version": prepared.baseline["version"],
        },
        "task_count": len(prepared.payload.schedule_rows),
        "impact_summary": impact_color_summary(prepared.built.impact_rows),
        "warnings": list(prepared.warnings),
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _write_save_and_adopt_in_tx(conn, prepared: _PreparedSaveAndAdoptWrite) -> WorkbenchCommandOutcome:
    scenario = prepared.scenario
    write_scenario(conn, scenario, request_key=prepared.adoption.request_key, actor=prepared.application_operator)
    outcome = _write_trial_adoption_in_tx(conn, prepared.adoption)
    return WorkbenchCommandOutcome(
        outcome.result,
        {**outcome.data, "scenario_name": scenario.name},
    )


class WorkbenchTrialSaveAndAdoptService(AdoptionCommandHost):
    """Save an editing draft as a scenario, write its impacts and adopt it in one write transaction."""

    _action = SAVE_AND_ADOPT
    _blocked_error = TrialAdoptionBlocked
    _disabled_code = "scenario_adoption_not_connected"
    _outer_message = "Scenario adoption must own the outer transaction"

    def __init__(
        self,
        conn,
        *,
        integration_enabled=False,
        preview_retainer=None,
        preview_admitter=None,
        clock: Callable[[], datetime],
    ):
        super().__init__(conn, integration_enabled=integration_enabled, clock=clock)
        self.preview_retainer = preview_retainer
        self.preview_admitter = preview_admitter

    def preview_save_and_adopt(self, draft_ref, *, expected_revision: int):
        self._outer()
        reference(draft_ref)

        def attempt():
            with candidate_read_snapshot(self.conn):
                repo = WorkbenchTrialRepository(self.conn)
                header = repo.draft_scalar_header(draft_ref)
                evaluated_at = self.clock()
                if header is None:
                    reject("entity_not_found", "未找到该试调草稿，请刷新列表后重新选择。", 404)
                if header["revision"] != expected_revision:
                    raise WorkbenchCommandRejected("stale_write", messages.STALE)
                verified_revision = header["revision"]
                try:
                    self._enabled()
                    with adoption_error_boundary():
                        loaded = _load_draft_save_and_adopt(
                            self.conn,
                            repo,
                            header,
                            evaluated_at=evaluated_at,
                            confirm_snapshot=None,
                        )
                except TrialAdoptionBlocked as exc:
                    return verified_revision, exc
            try:
                with adoption_error_boundary():
                    return _prepare_draft_save_and_adopt(loaded, scenario_ref=new_ref(), name="")
            except TrialAdoptionBlocked as exc:
                return verified_revision, exc

        outcome = run_with_stamp_retry(attempt)
        if not isinstance(outcome, _PreparedSaveAndAdopt):
            verified_revision, exc = outcome
            return {
                "draft_ref": draft_ref,
                "draft_revision": verified_revision,
                "preview_ref": None,
                "validation": {"status": "blocked", "can_adopt": False, "issues": exc.issues},
                "capabilities": {SAVE_AND_ADOPT: False},
                "blocked_reasons": exc.issues,
            }
        warnings = outcome.warnings
        digest = _save_and_adopt_preview_digest(draft_ref, outcome)
        preview_ref = (
            self.preview_retainer(
                SAVE_AND_ADOPT,
                target_identity=(
                    "trial_draft",
                    draft_ref,
                    outcome.snapshot["revision"],
                    outcome.baseline["plan_ref"],
                    outcome.baseline["version"],
                ),
                normalized_input=outcome.snapshot,
                preview_output_digest=digest,
            )
            if self.preview_retainer is not None
            else None
        )
        return {
            "draft_ref": draft_ref,
            "draft_revision": outcome.snapshot["revision"],
            "impact_summary": impact_color_summary(outcome.built.impact_rows),
            "preview_ref": preview_ref,
            **self._preview_result(outcome, warnings=warnings),
        }

    def save_and_adopt(self, draft_ref, request_key, value):
        reference(draft_ref)
        preview_ref, user_input = _strip_preview_ref(value, require_preview=self.preview_admitter is not None)
        intent = save_and_adopt_input(user_input)
        expected_snapshot: Optional[Mapping[str, Any]] = None
        expected_digest: Optional[str] = None
        admitter = self.preview_admitter
        if admitter is not None:
            record = admitter(SAVE_AND_ADOPT, preview_ref, stale_message=_SAVE_AND_ADOPT_STALE)
            if type(record.target_identity) is not tuple or record.target_identity[:2] != ("trial_draft", draft_ref):
                raise WorkbenchCommandRejected("stale_write", _SAVE_AND_ADOPT_STALE)
            expected_snapshot = record.normalized_input
            expected_digest = record.preview_output_digest
        receipt_ref = uuid.uuid4().hex

        def _confirm_preview(_prepared: _PreparedSaveAndAdoptWrite) -> None:
            if admitter is not None:
                admitter(SAVE_AND_ADOPT, preview_ref, stale_message=_SAVE_AND_ADOPT_STALE)

        def confirm_snapshot(snapshot: Dict[str, Any]) -> None:
            if expected_snapshot is not None and snapshot != expected_snapshot:
                raise WorkbenchCommandRejected("stale_write", _SAVE_AND_ADOPT_STALE)

        def prefetch():
            scenario_ref = new_ref()
            with adoption_error_boundary():
                with candidate_read_snapshot(self.conn):
                    repo = WorkbenchTrialRepository(self.conn)
                    header = repo.draft_scalar_header(draft_ref)
                    evaluated_at = self.clock()
                    if header is None:
                        reject("entity_not_found", "未找到该试调草稿，请刷新列表后重新选择。", 404)
                    loaded = _load_draft_save_and_adopt(
                        self.conn,
                        repo,
                        header,
                        evaluated_at=evaluated_at,
                        confirm_snapshot=confirm_snapshot if expected_snapshot is not None else None,
                    )
                prepared = _prepare_draft_save_and_adopt(loaded, scenario_ref=scenario_ref, name=intent["name"])
                if (
                    expected_digest is not None
                    and _save_and_adopt_preview_digest(draft_ref, prepared) != expected_digest
                ):
                    raise WorkbenchCommandRejected("stale_write", _SAVE_AND_ADOPT_STALE)
                evidence = assemble_adoption_evidence(
                    scenario_ref=scenario_ref,
                    scenario=prepared.built.scenario,
                    baseline=prepared.baseline,
                    snapshot=prepared.snapshot,
                    plan=prepared.plan,
                    evaluated_at=loaded.read["evaluated_at"],
                )
            application_operator = getpass.getuser()
            adoption = _prepare_trial_adoption(
                evidence,
                intent,
                request_key,
                receipt_ref=receipt_ref,
                application_operator=application_operator,
            )
            stamp = loaded.read["preflight_facts"].stamp
            return _PreparedSaveAndAdoptWrite(scenario_write(prepared.built), application_operator, adoption), stamp

        return self._execute_adoption(
            receipt_ref=receipt_ref,
            prefetch=prefetch,
            confirm_in_lock=_confirm_preview,
            write=partial(_write_save_and_adopt_in_tx, self.conn),
        )
