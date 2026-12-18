"""Shared scenario builder primitives for ordinary save and transactional save-and-adopt: both build the one compact
archive (``prepare_scenario_for_adopt`` → ``encode_prepared_scenario``), never a page projection, settle and encode
what saving it writes before the write lock (``scenario_write``) and write only that under it (``write_scenario``)."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from core.models.workbench_trial_scenario_archive import (
    EncodedScenario,
    encode_scenario,
    encode_scenario_resources,
)
from core.services.workbench.facts.operation_effort_evidence import saved_operation_efforts
from core.services.workbench.facts.trial_origin import TrialOrigin, invalid_trial_snapshot
from core.services.workbench.facts.trial_policy import load_draft, public_source_identity
from core.services.workbench.facts.trial_scenario_archive import SavedTrialScenario, scenario_issue_refs
from core.services.workbench.run.preflight_facts import LivePreflightFacts
from core.services.workbench.run.schedule_row_constraints import MERGED_EXTERNAL_ACTUAL, WIP_CONTINUATION
from core.shared.refs import new_ref
from data.repositories.workbench_plan_impacts_repo import EncodedImpactRow, WorkbenchPlanImpactsRepository
from data.repositories.workbench_trial_repo import WorkbenchTrialRepository

from .delivery import delivery_sides
from .effort import operation_effort_ledger
from .facts import materialize_trial_checks, read_live_context, saved_capture, stored_trial_scope
from .impacts import build_trial_impacts, encode_trial_impacts, trial_batch_summaries
from .preparation import effective_closed_out_unarranged_refs
from .projection import (
    resources_projection,
    scenario_resources_snapshot,
    unplanned_operations,
)
from .protection import archive_freeze_policy
from .validation import TrialEvaluation, TrialValidator


@dataclass(frozen=True)
class PreparedScenario:
    """One scenario assembled in memory before JSON archive encoding and byte-limit verification."""

    scenario: SavedTrialScenario
    impact_rows: List[Dict[str, Any]]
    archive_tasks: Sequence[Mapping[str, Any]]


@dataclass(frozen=True)
class BuiltScenario:
    """One scenario built once from editing draft rows and live context, without JSON round-trip."""

    scenario: SavedTrialScenario
    encoded: EncodedScenario
    resources_json: str
    impact_rows: List[Dict[str, Any]]


@dataclass(frozen=True)
class ScenarioWrite:
    """What saving one built scenario writes under the write lock (``write_scenario``), all of it settled and encoded
    before it (``scenario_write``): its draft's ref and revision, its own ref, name and save time, its compact archive,
    save-time resources and batch impacts."""

    draft_ref: str
    draft_revision: int
    scenario_ref: str
    name: str
    saved_at: str
    encoded: EncodedScenario
    resources_json: str
    impacts: Tuple[EncodedImpactRow, ...]


def load_live_draft(
    conn,
    repo,
    draft_ref: str,
    *,
    header: Mapping[str, Any],
    source_state: Dict[str, int],
    latest: Mapping[str, Any],
    evaluated_at: datetime,
    names: bool,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[str, Any]]:
    """Load an admitted draft's head, rows and live read (``read_live_context``) in the caller's read snapshot: the
    live read is one managed read (``LivePreflightFacts.open``) of this transaction's capture under ``source_state``,
    sealed with its write stamp when this returns, for ``project_live``. ``latest`` is the newest official plan head
    the caller point-read once in that snapshot (``WorkbenchActiveScopeRepository.latest_official_head``), the live
    closure's head and the live read's baseline; ``names`` when the reading names the rows' original side (the draft
    view, ``trial_policy.load_draft``)."""
    full_header = {**header, **repo.draft_archives(draft_ref)}
    head, rows, source = load_draft(repo, full_header, names=names)
    origin = TrialOrigin.saved(head["admission"], rows, source)
    with LivePreflightFacts.open(conn, capture=saved_capture(conn, head["admission"], source_state)) as facts:
        facts.bind_scope(stored_trial_scope(conn, origin, latest))
        read = read_live_context(facts, origin, baseline=latest, evaluated_at=evaluated_at)
        materialize_trial_checks(facts.capture, rows)
    return head, rows, read


def _bind_scenario_rows(rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """The scenario's own rows, each keeping the draft task and row it was saved from (``draft_task_ref``)."""
    return [
        {
            "row_ref": new_ref(),
            "task_ref": new_ref(),
            "operation_ref": row["operation_ref"],
            "ordinal": row["ordinal"],
            "original": row["original"],
            "current": row["current"],
            "draft_row_ref": row["row_ref"],
            "draft_task_ref": row["task_ref"],
            "source_row_ref": row["source_row_ref"],
            "source_task_ref": row["source_task_ref"],
        }
        for row in rows
    ]


def scenario_operation_effort(
    head: Mapping[str, Any],
    scenario_rows: Sequence[Mapping[str, Any]],
    evaluation: TrialEvaluation,
    live: Mapping[str, Any],
) -> Optional[Dict[str, Any]]:
    """Compute the scenario's requirement ledger once, reusing ``evaluation.prepared_slot_work``."""
    admission = head["admission"]
    origin = live["origin"]
    member_ids = {row["operation_ref"]: row["original"]["operation"]["id"] for row in scenario_rows}
    member_ids.update((ref, member["operation"]["id"]) for ref, member in origin.unarranged.items())
    before_efforts = saved_operation_efforts(
        admission["source"]["operation_effort"], known_identities=member_ids, on_corrupt=invalid_trial_snapshot
    )
    return operation_effort_ledger(
        scenario_rows,
        admission,
        trial_rows=evaluation.trial_intervals.rows,
        before_efforts=before_efforts,
        unarranged_refs=origin.unarranged,
        effective_refs=evaluation.effective_refs,
        dispositions=evaluation.dispositions,
        live_execution=live["execution"],
        prepared_slot_work=evaluation.prepared_slot_work,
    )


def _adopt_archive_source(
    head: Mapping[str, Any],
    scenario_rows: Sequence[Mapping[str, Any]],
    evaluation: TrialEvaluation,
    live: Mapping[str, Any],
    *,
    operation_effort: Optional[Dict[str, Any]],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[str, Any], List[Dict[str, Any]]]:
    """Build compact archive metadata, task payloads, save-time resources and batch impacts of a scenario about to be
    saved (alone or with its adoption) without ``trial_capacity``, ``comparison`` summary dicts or ``time_scope``: the
    resources are the save's live capture (``scenario_resources_snapshot``), the one a draft read names its slots by."""
    admission = head["admission"]
    origin = live["origin"]
    contexts = origin.contexts(scenario_rows)
    closed_out_unarranged = effective_closed_out_unarranged_refs(
        contexts, evaluation.effective_refs, live["execution"]
    )
    trial_rows = evaluation.trial_intervals.rows
    op_summaries_by_ref = trial_batch_summaries(
        scenario_rows,
        participating_refs=origin.participating_refs,
        contexts=contexts,
        effective_refs=evaluation.effective_refs,
        closed_out_unarranged_refs=closed_out_unarranged,
        trial_rows=trial_rows,
        origin=origin,
    )
    unplanned = unplanned_operations(
        contexts,
        evaluation.unarranged_issues,
        closed_out_unarranged_refs=closed_out_unarranged,
    )
    delivery = delivery_sides(
        scenario_rows,
        origin,
        evaluation=evaluation,
        live_execution=live["execution"],
        closed_out_unarranged_refs=closed_out_unarranged,
    )
    impact_rows = build_trial_impacts(op_summaries_by_ref, delivery, origin)
    resources_data = scenario_resources_snapshot(live, resources_projection(live, option_rows=None))
    archive_metadata = {
        "draft_ref": head["draft_ref"],
        "base": admission["input"]["base"],
        "base_identity": public_source_identity(admission["source"]),
        "derivation": admission["derivation"],
        "scope": admission["input"]["scope"],
        "baseline": {"plan_ref": admission["baseline"]["plan_ref"], "version": admission["baseline"]["version"]},
        "created_at": head["created_at"],
        "updated_at": head["updated_at"],
        "task_count": len(scenario_rows),
        "tasks_complete": True,
        "validation": evaluation.validation,
        "unplanned_operations": unplanned,
        "scope_complete": not unplanned,
        "validation_at_last_write": head["validation"],
        "operation_effort": operation_effort,
        "scenario_task_count": len(scenario_rows),
    }
    archive_tasks = [
        {
            "execution": trial_rows[row["operation_ref"]].execution,
            "locked": bool(evaluation.row_blocks[row["row_ref"]]),
        }
        for row in scenario_rows
    ]
    return archive_metadata, archive_tasks, resources_data, impact_rows


def evaluate_scenario_for_adopt(
    head: Mapping[str, Any], rows: Sequence[Mapping[str, Any]], live: Mapping[str, Any]
) -> Tuple[List[Dict[str, Any]], TrialEvaluation]:
    """Bind scenario task refs and run the single ``TrialValidator`` check of a scenario about to be saved, before any
    adoption gating."""
    scenario_rows, validator = _prepare_scenario_validator(head, rows, live)
    return scenario_rows, validator.evaluate()


def _prepare_scenario_validator(
    head: Mapping[str, Any], rows: Sequence[Mapping[str, Any]], live: Mapping[str, Any]
) -> Tuple[List[Dict[str, Any]], TrialValidator]:
    scenario_rows = _bind_scenario_rows(rows)
    admission = head["admission"]
    scenario_admission = dict(
        admission,
        base_issues=scenario_issue_refs(
            admission["base_issues"], scenario_rows, from_key="draft_task_ref", to_key="task_ref"
        ),
    )
    return scenario_rows, TrialValidator(scenario_admission, scenario_rows, live)


def _scenario_archive_fields(
    evaluation: TrialEvaluation,
    live: Mapping[str, Any],
    *,
    scenario_ref: str,
    name: str,
    saved_at: str,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Split public saved-scenario fields from internal archive-only evidence: the freeze policy, the effective
    unarranged members' execution, and the merged external cycle each effective row and the effective continuation tail
    each row was settled on, by permanent operation ref (empty without one), which its reopening and decision history
    settle the rows on again (``constraints.build_archived_trial_intervals``)."""
    origin = live["origin"]
    refs = origin.refs_by_op_id
    public_fields = {
        "frozen_operation_refs": sorted(refs[op_id] for op_id in evaluation.held.freeze.frozen_op_ids),
        "scenario_ref": scenario_ref,
        "name": name,
        "status": "saved",
        "saved_at": saved_at,
        "preview_target": "/api/workbench/v1/trial/scenarios/" + scenario_ref,
    }
    archive_only_fields = {
        "freeze_policy": archive_freeze_policy(evaluation.held),
        "unplanned_execution": {
            ref: live["execution"][ref] for ref in origin.unarranged if ref in evaluation.effective_refs
        },
        "continuation_tails": {
            ref: {"start": start.isoformat(), "end": end.isoformat(), "machine_ref": machine_ref,
                  "operator_ref": operator_ref}
            for ref, facts in evaluation.trial_intervals.rows.items()
            if facts.current.role == WIP_CONTINUATION
            for start, end, machine_ref, operator_ref in facts.current.segments
        },
        "merged_cycles": {
            ref: {"start": facts.start.isoformat(), "end": facts.finish.isoformat()}
            for ref, facts in evaluation.trial_intervals.rows.items()
            if ref in evaluation.active_refs and facts.current.role == MERGED_EXTERNAL_ACTUAL
        },
    }
    return public_fields, archive_only_fields


def encode_prepared_scenario(prepared: PreparedScenario) -> BuiltScenario:
    """Encode a prepared scenario's resources and compact archive once under ``MAX_TRIAL_BYTES``."""
    resources_json, resources_bytes = encode_scenario_resources(prepared.scenario.resources)
    encoded = encode_scenario(
        prepared.scenario.saved, prepared.archive_tasks, prepared.scenario.rows, resources_bytes=resources_bytes
    )
    return BuiltScenario(
        scenario=prepared.scenario,
        encoded=encoded,
        resources_json=resources_json,
        impact_rows=prepared.impact_rows,
    )


def scenario_write(built: BuiltScenario) -> ScenarioWrite:
    """What saving ``built`` writes, with no transaction open: its archive and resources as built and its batch impacts
    bound to it and encoded (``encode_trial_impacts``)."""
    head, saved = built.scenario.head, built.scenario.saved
    return ScenarioWrite(
        draft_ref=head["draft_ref"],
        draft_revision=head["revision"],
        scenario_ref=saved["scenario_ref"],
        name=saved["name"],
        saved_at=saved["saved_at"],
        encoded=built.encoded,
        resources_json=built.resources_json,
        impacts=encode_trial_impacts(
            head["admission"], scenario_ref=saved["scenario_ref"], classified_rows=built.impact_rows
        ),
    )


def write_scenario(conn, write: ScenarioWrite, *, request_key: str, actor: str) -> None:
    """Save one scenario in the caller's write transaction: its archive, resources and rows, then its batch impacts,
    both as encoded."""
    WorkbenchTrialRepository(conn).save(
        draft_ref=write.draft_ref,
        draft_revision=write.draft_revision,
        scenario_ref=write.scenario_ref,
        name=write.name,
        encoded=write.encoded,
        resources_json=write.resources_json,
        saved_at=write.saved_at,
        request_key=request_key,
        actor=actor,
    )
    WorkbenchPlanImpactsRepository(conn).insert_encoded(write.impacts)


def prepare_scenario_for_adopt(
    head: Mapping[str, Any],
    scenario_rows: List[Dict[str, Any]],
    evaluation: TrialEvaluation,
    live: Mapping[str, Any],
    *,
    operation_effort: Optional[Dict[str, Any]],
    scenario_ref: str,
    name: str,
    saved_at: str,
) -> PreparedScenario:
    """Prepare a scenario's compact archive metadata, reusing ``evaluation`` and ``operation_effort`` without
    re-evaluating or recomputing the effort ledger: an ordinary save right after its check, a save-and-adopt once
    every adoption gate passed."""
    metadata, archive_tasks, resources_data, impact_rows = _adopt_archive_source(
        head, scenario_rows, evaluation, live, operation_effort=operation_effort
    )
    public_fields, archive_only_fields = _scenario_archive_fields(
        evaluation, live, scenario_ref=scenario_ref, name=name, saved_at=saved_at
    )
    metadata.update(public_fields)
    metadata.update(archive_only_fields)
    scenario = SavedTrialScenario(
        metadata, dict(head, scenario_revision=head["revision"]), scenario_rows, resources_data, live["origin"]
    )
    return PreparedScenario(
        scenario=scenario,
        impact_rows=impact_rows,
        archive_tasks=archive_tasks,
    )
