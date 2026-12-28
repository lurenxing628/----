"""Revalidate exact saved arrangements against current production: read in one short read transaction and sealed
(Phase 1), checked with no transaction open (Phase 2)."""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Callable, Dict, Mapping, NamedTuple, Optional, Sequence, Tuple

from core.errors import AppError
from core.models.content import StoredJsonCorrupt
from core.models.schedule_arrangement import ValidatedSchedulePayload
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_adoption import CandidateAdoptionBlocked, adoption_business_rejection
from core.models.workbench_run_compute import CandidateRunInputError
from core.models.workbench_trial_adoption import TrialAdoptionBlocked, TrialAdoptionEvidence
from core.services.workbench import messages
from core.services.workbench.command_prefetch import DomainRevisionStamp
from core.services.workbench.facts.candidate_projection import baseline_capture
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.trial_policy import admitted_draft_scalars
from core.services.workbench.facts.trial_scenario_archive import (
    SavedTrialScenario,
    bind_scenario_without_resources,
    load_scenario_scalar_header,
    with_scenario_resources,
)
from core.services.workbench.plan.official_persistence import (
    AdoptionLabels,
    build_task_snapshot,
    build_work_snapshot,
)
from core.services.workbench.run.preflight_facts import LivePreflightFacts
from core.shared.strict_json import canonical_json
from data.repositories.schedule_version_archive_repo import VERSION_HEAD_FIELDS
from data.repositories.workbench_preflight_facts_repo import WorkbenchActiveScopeRepository
from data.repositories.workbench_trial_repo import WorkbenchTrialRepository

from .adoptable_work import check_trial_adoptable_work
from .adoption_gates import VerifiedAdoptionPlan, bind_admitted_capture, early_adoption_gate, verify_adoption_gates
from .arrangements import TrialLabels, is_new_slot
from .facts import materialize_trial_checks, project_live, read_live_context
from .impacts import load_trial_impact_summary
from .materials import run_window
from .validation import TrialValidator

_SCENARIO_CORRUPT = "试调数据读不出来，正式计划没有改变。请刷新后重试。"


class _ValidatedTrialAdoption(NamedTuple):
    scenario: Any
    baseline: Dict[str, Any]
    snapshot: Dict[str, Any]
    plan: VerifiedAdoptionPlan
    warnings: Tuple[Dict[str, Any], ...]


class TrialAdoptionPreview(NamedTuple):
    """Validated adoption preview evidence before commit-only provenance, task snapshots and labels."""

    scenario: Any
    baseline: Dict[str, Any]
    snapshot: Dict[str, Any]
    plan: VerifiedAdoptionPlan
    warnings: Tuple[Dict[str, Any], ...]
    impact_summary: Dict[str, int]

    @property
    def payload(self) -> ValidatedSchedulePayload:
        return self.plan.payload

    @property
    def draft_ref(self) -> str:
        return self.scenario.head["draft_ref"]

    @property
    def scenario_task_count(self) -> int:
        return len(self.scenario.rows)


@contextmanager
def adoption_error_boundary():
    """Translate adoption-time domain rejections into ``TrialAdoptionBlocked`` without hiding storage errors."""
    try:
        yield
    except CandidateAdoptionBlocked as exc:
        raise TrialAdoptionBlocked(
            exc.code, "试调方案没有通过采用前的核对，正式计划没有改变。请回到试调列表重新预检。"
        ) from exc
    except TrialAdoptionBlocked:
        raise
    except WorkbenchCommandRejected as exc:
        if exc.code != "trial_snapshot_invalid":
            raise
        raise TrialAdoptionBlocked(exc.code, str(exc)) from exc
    except CandidateRunInputError as exc:
        raise TrialAdoptionBlocked(
            "scenario_constraint_unproven", "试调方案的排产输入没有通过核对，正式计划没有改变。请回到试调列表重新预检。"
        ) from exc
    except AppError as exc:
        if not adoption_business_rejection(exc):
            raise
        raise TrialAdoptionBlocked(
            "scenario_constraint_unproven", "试调方案的现场数据、编号或约束资料不完整，没有执行正式采用。"
        ) from exc


class _LoadedTrialAdoption(NamedTuple):
    """A saved scenario without its resources and its sealed live read (``read_live_context``, one
    ``LivePreflightFacts.open``), as its read transaction read them."""

    scenario: SavedTrialScenario
    read: Dict[str, Any]


def _read_trial_adoption(conn, scenario_ref, *, clock: Callable[[], datetime]) -> _LoadedTrialAdoption:
    """Read a saved scenario for adoption in the caller's read transaction, as one managed live read sealed when this
    returns (``LivePreflightFacts.open``), never reading ``resources_json``: the early gate (``early_adoption_gate``)
    answers before any scenario snapshot, row, whole admission or the execution ledger is read, and a rejection on the
    way leaves that read sealed with no write stamp. The check's moment is ``clock`` sampled once after the first
    read."""
    with LivePreflightFacts.open(conn) as facts:
        try:
            repo, scalar_header = load_scenario_scalar_header(conn, scenario_ref)
            evaluated_at = clock()
            latest_head = WorkbenchActiveScopeRepository(conn).latest_official_head()
            early_adoption_gate(facts, admitted_draft_scalars(repo, scalar_header["draft_ref"]), latest_head)
            header = {**scalar_header, **repo.scenario_snapshot_archive(scenario_ref)}
            scenario = bind_scenario_without_resources(repo, header)
        except StoredJsonCorrupt as exc:
            raise TrialAdoptionBlocked("trial_snapshot_invalid", _SCENARIO_CORRUPT) from exc
        admission = scenario.head["admission"]
        bind_admitted_capture(facts, admission, scenario.origin, latest_head)
        read = read_live_context(facts, scenario.origin, baseline=admission["baseline"], evaluated_at=evaluated_at)
        materialize_trial_checks(facts.capture, scenario.rows)
    return _LoadedTrialAdoption(scenario, read)


def _check_trial_adoption(scenario_ref, loaded: _LoadedTrialAdoption) -> _ValidatedTrialAdoption:
    """Check a saved scenario its read transaction read and sealed, with no transaction open."""
    scenario, read = loaded
    live = project_live(read)
    admission = scenario.head["admission"]
    baseline = admission["baseline"]
    evaluation = TrialValidator(admission, scenario.rows, live).evaluate()
    plan = verify_adoption_gates(
        admission, scenario.origin, scenario.rows, live, evaluation, saved_scenario=scenario.saved
    )
    check_trial_adoptable_work(
        plan.prepared, plan.payload, plan.deferred_reasons, live, adopted_effort=scenario.saved["operation_effort"]
    )
    head = scenario.head
    binding = {
        "scenario_ref": scenario_ref,
        "draft_ref": head["draft_ref"],
        "scenario_revision": head["scenario_revision"],
        "baseline_ref": baseline["plan_ref"],
        "baseline_version": baseline["version"],
    }
    return _ValidatedTrialAdoption(scenario, baseline, {"binding": binding}, plan, evaluation.issues)


def validate_trial_adoption_preview(conn, scenario_ref, *, clock: Callable[[], datetime]) -> TrialAdoptionPreview:
    """Validate a saved scenario for adoption without reading ``resources_json`` or building commit payloads."""
    with adoption_error_boundary():
        with candidate_read_snapshot(conn):
            loaded = _read_trial_adoption(conn, scenario_ref, clock=clock)
            impact_summary = load_trial_impact_summary(
                conn, loaded.scenario.head["admission"], scenario_ref=scenario_ref
            )
        validated = _check_trial_adoption(scenario_ref, loaded)
        return TrialAdoptionPreview(
            validated.scenario,
            validated.baseline,
            validated.snapshot,
            validated.plan,
            validated.warnings,
            impact_summary,
        )


def adoption_preview_digest(
    scenario_ref: str,
    *,
    draft_ref: str,
    scenario_task_count: int,
    baseline: Mapping[str, Any],
    task_count: int,
    warnings: Sequence[Mapping[str, Any]],
) -> str:
    """Deterministic SHA-256 preview digest shared by saved-scenario adopt preview and commit."""
    payload = {
        "scenario_ref": scenario_ref,
        "draft_ref": draft_ref,
        "scenario_task_count": scenario_task_count,
        "baseline": {"plan_ref": baseline["plan_ref"], "version": baseline["version"]},
        "task_count": task_count,
        "warnings": list(warnings),
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def validate_trial_adoption(
    conn,
    scenario_ref,
    *,
    clock: Callable[[], datetime],
    expected_snapshot: Optional[Mapping[str, Any]] = None,
    expected_preview_digest: Optional[str] = None,
) -> Tuple[TrialAdoptionEvidence, DomainRevisionStamp]:
    """The checked adoption evidence of a saved scenario and the domain revision stamp of the read transaction its
    facts were read in. Its save-time resources are read only once every gate passed, at that same stamp
    (``LivePreflightFacts.read_at_stamp``)."""
    with adoption_error_boundary():
        with candidate_read_snapshot(conn):
            loaded = _read_trial_adoption(conn, scenario_ref, clock=clock)
        validated = _check_trial_adoption(scenario_ref, loaded)
        if expected_snapshot is not None and validated.snapshot != expected_snapshot:
            raise WorkbenchCommandRejected("stale_write", messages.STALE)
        if expected_preview_digest is not None:
            digest = adoption_preview_digest(
                scenario_ref,
                draft_ref=validated.scenario.head["draft_ref"],
                scenario_task_count=len(validated.scenario.rows),
                baseline=validated.baseline,
                task_count=len(validated.plan.payload.schedule_rows),
                warnings=validated.warnings,
            )
            if digest != expected_preview_digest:
                raise WorkbenchCommandRejected("stale_write", messages.STALE)
        preflight = loaded.read["preflight_facts"]
        raw = preflight.read_at_stamp(lambda: WorkbenchTrialRepository(conn).scenario_resources_json(scenario_ref))
        try:
            scenario = with_scenario_resources(validated.scenario, raw)
        except StoredJsonCorrupt as exc:
            raise TrialAdoptionBlocked("trial_snapshot_invalid", _SCENARIO_CORRUPT) from exc
        evidence = assemble_adoption_evidence(
            scenario_ref=scenario_ref,
            scenario=scenario,
            baseline=validated.baseline,
            snapshot=validated.snapshot,
            plan=validated.plan,
            evaluated_at=loaded.read["evaluated_at"],
        )
        return evidence, preflight.stamp


def _adopted_operation_effort(effort, origin):
    """Filter the scenario requirement ledger to ``TrialOrigin.participating_refs``."""
    if effort is None:
        return None
    return dict(effort, items=[item for item in effort["items"] if item["operation_ref"] in origin.participating_refs])


def _provenance_and_snapshots(scenario_ref, scenario, labels, payload, prepared, deferred_reasons):
    """Build official provenance and task/work snapshots for kept rows and deferred operations: each row's slot is
    named by its role (``is_new_slot``), a new slot by the save-time names, any other by the draft admission's."""
    saved, head, rows, origin = scenario.saved, scenario.head, scenario.rows, scenario.origin
    admission = head["admission"]
    base_meta = baseline_capture(admission["baseline"], head["created_at"], kind="trial_creation_official")
    provenance = {
        "source_kind": "trial_adoption",
        "source_ref": scenario_ref,
        "source_label": saved["name"],
        "run_ref": None,
        "draft_ref": head["draft_ref"],
        "accepted_at": head["created_at"],
        "finished_at": saved["saved_at"],
        "algorithm_json": None,
        "baseline_version": base_meta["version"],
        "baseline_ref": base_meta["baseline_ref"],
        "baseline_kind": base_meta["kind"],
        "baseline_captured_at": base_meta["captured_at"],
        "baseline_captured_task_count": base_meta["captured_task_count"],
        "operation_effort": _adopted_operation_effort(saved["operation_effort"], origin),
    }
    rows_by_op_id = {item["original"]["operation"]["id"]: item for item in rows}
    task_snapshots = {}
    for sched_row in payload.schedule_rows:
        trial_row = rows_by_op_id[sched_row.op_id]
        orig, ref, current = trial_row["original"], trial_row["operation_ref"], trial_row["current"]
        new_slot = is_new_slot(current)
        op_type_ref, op_type_label = labels.slot_type(trial_row, new_slot=new_slot)
        task_snapshots[sched_row.op_id] = build_task_snapshot(
            operation=orig["operation"],
            batch=orig["batch"],
            execution=admission["execution"][ref],
            quantity_basis="trial_creation",
            op_type_ref=op_type_ref,
            op_type_label=op_type_label,
            machine=labels.current_resource("machine", current["machine_ref"], new_slot=new_slot),
            operator=labels.current_resource("operator", current["operator_ref"], new_slot=new_slot),
            supplier=labels.supplier(trial_row),
        )
    for op_id in deferred_reasons:
        ref = prepared.facts.operation_refs[op_id]
        member = origin.unarranged[ref]
        op_type_ref, op_type_label = labels.work_type(member["operation"])
        task_snapshots[op_id] = build_work_snapshot(
            operation=member["operation"],
            batch=member["batch"],
            execution=admission["execution"][ref],
            quantity_basis="trial_creation",
            op_type_ref=op_type_ref,
            op_type_label=op_type_label,
            supplier=labels.work_supplier(member["operation"]),
        )
    return provenance, task_snapshots


def assemble_adoption_evidence(
    *, scenario_ref, scenario, baseline, snapshot, plan: VerifiedAdoptionPlan, evaluated_at: datetime
) -> TrialAdoptionEvidence:
    """Assemble commit-only adoption evidence (provenance, snapshots, labels) after all gates pass."""
    labels = TrialLabels.saved(scenario.origin, scenario.resources)
    provenance, task_snapshots = _provenance_and_snapshots(
        scenario_ref, scenario, labels, plan.payload, plan.prepared, plan.deferred_reasons
    )
    return TrialAdoptionEvidence(
        scenario=scenario,
        baseline=baseline,
        snapshot=snapshot,
        prepared=plan.prepared,
        payload=plan.payload,
        run_window=run_window(scenario.origin.source),
        provenance=provenance,
        task_snapshots=task_snapshots,
        deferred_reasons=plan.deferred_reasons,
        adoption_labels=_adoption_labels(scenario),
        labels=labels,
        evaluated_at=evaluated_at,
    )


def _adoption_labels(scenario) -> AdoptionLabels:
    """The draft admission's operation names and batch heads for ``prepare_official_plan``."""
    return {
        "operation_names": {op_id: row["op_type_name"] for op_id, row in scenario.origin.admission_operations.items()},
        "batches": {
            scenario.origin.delivery_batches[ref]["batch_id"]: {
                col: scenario.origin.delivery_batches[ref][col] for col in VERSION_HEAD_FIELDS
            }
            for ref in scenario.origin.participating_batch_refs
        },
    }
