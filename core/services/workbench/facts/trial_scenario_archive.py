"""Load saved scenarios with their draft admission head and source."""

from dataclasses import dataclass, replace
from typing import Tuple

from core.models.schedule_arrangement import ValidatedScheduleRow
from core.models.workbench_trial import reference
from core.models.workbench_trial_codec import load_object
from core.models.workbench_trial_scenario_archive import validate_scenario_resources
from data.repositories.workbench_trial_repo import WorkbenchTrialRepository

from .candidate_store import CandidateStore
from .trial_origin import IDENTITY_CHANGED, TrialOrigin
from .trial_policy import (
    load_draft_admission_head,
    load_draft_source,
    load_scenario_with_resources,
    load_scenario_without_resources,
    require_scenario_header_without_resources,
    require_scenario_scalar_header,
)


@dataclass(frozen=True)
class SavedTrialScenario:
    """A verified saved scenario, its draft head, save-time resources and its own rows."""

    saved: dict
    head: dict
    rows: list
    resources: dict
    origin: TrialOrigin


def load_scenario_scalar_header(conn, scenario_ref) -> Tuple[WorkbenchTrialRepository, dict]:
    """(repository, scalar head row) of one saved scenario: one point read, no JSON archive columns.

    Caller has already admitted ``scenario_ref`` (``reference``)."""
    repo = WorkbenchTrialRepository(conn)
    return repo, require_scenario_scalar_header(repo, scenario_ref)


def _bind_scenario(repo, header, *, view: bool, store: CandidateStore) -> SavedTrialScenario:
    """The scenario ``header`` names, bound to its draft in the caller's read transaction: its view (``view``) reads
    its save-time resources and names its original side; a check (adoption, decision history) reads neither. A
    candidate base reads its run archive through ``store`` (``load_draft_source``)."""
    head = load_draft_admission_head(repo, header["draft_ref"])
    if view:
        saved, rows, resources = load_scenario_with_resources(repo, header["scenario_ref"])
    else:
        saved, rows = load_scenario_without_resources(repo, header["scenario_ref"], header=header)
        resources = {}
    source = load_draft_source(store, head, rows, names=view)
    scenario_head = dict(head, scenario_revision=header["revision"])
    origin = TrialOrigin.saved(scenario_head["admission"], rows, source)
    return SavedTrialScenario(saved, scenario_head, rows, resources, origin)


def load_verified_scenario_for_store(store: CandidateStore, scenario_ref) -> SavedTrialScenario:
    """A saved scenario bound to its draft (reads SQL-measured ``resources_bytes``, skipping ``resources_json``) on the
    connection of the caller's request-local ``store``: a candidate base's run archive is the one ``store`` reads for
    every reader of that run in the request (``HistoryReader``)."""
    reference(scenario_ref)
    repo = WorkbenchTrialRepository(store.conn)
    header = require_scenario_header_without_resources(repo, scenario_ref)
    return _bind_scenario(repo, header, view=False, store=store)


def bind_verified_scenario(repo, header) -> SavedTrialScenario:
    """The scenario ``header`` names, with its draft admission head, source, save-time resources and its own rows."""
    return _bind_scenario(repo, header, view=True, store=CandidateStore(repo.conn))


def bind_scenario_without_resources(repo, header) -> SavedTrialScenario:
    """The scenario ``header`` names, bound to its draft without fetching or decoding ``resources_json``."""
    return _bind_scenario(repo, header, view=False, store=CandidateStore(repo.conn))


def with_scenario_resources(scenario: SavedTrialScenario, raw: str) -> SavedTrialScenario:
    """An admitted scenario with its save-time resources: ``raw`` is its ``resources_json`` text, read once its
    adoption gates passed (``WorkbenchTrialRepository.scenario_resources_json``) and decoded here, after that read."""
    return replace(scenario, resources=validate_scenario_resources(load_object(raw)))


def saved_effective_members(saved, rows, origin):
    """(rows, their operation refs, effective operation refs) still effective when the scenario ``saved`` was saved,
    restored from what the save recorded, the same ones that check had (``TrialEvaluation.active_rows`` /
    ``active_refs`` / ``effective_refs``): every scenario row ``rows`` but those out of the trial since its draft was
    created (``TrialOrigin.exit_reasons``) and those whose operation was deleted or replaced since (the saved
    validation's ``operation_identity_changed`` naming the scenario's task), and the unarranged work members but those
    the saved unplanned list says were deleted or replaced since."""
    changed_tasks = {
        item["task_ref"]
        for item in saved["validation"]["issues"]
        if item["code"] == IDENTITY_CHANGED and "task_ref" in item
    }
    active_rows = [
        row for row in rows if row["operation_ref"] not in origin.exited_refs and row["task_ref"] not in changed_tasks
    ]
    active_refs = frozenset(row["operation_ref"] for row in active_rows)
    changed_unarranged = {
        item["operation_ref"] for item in saved["unplanned_operations"] if item["reason"]["code"] == IDENTITY_CHANGED
    }
    return active_rows, active_refs, origin.effective_refs(active_refs, changed_unarranged)


def schedule_rows(rows, trial_rows):
    """归档场景的安排，按候选采用同一种排程行交给写库前守卫：起止取各行当前侧准入后的展示安排（``trial_rows``，按工序
    永久编号的逐行事实）。"""
    return [
        ValidatedScheduleRow(
            op_id=row["original"]["operation"]["id"],
            source=row["original"]["operation"]["source"],
            machine_id=row["current"]["machine_id"],
            operator_id=row["current"]["operator_id"],
            start_time=trial_rows[row["operation_ref"]].current.span[0],
            end_time=trial_rows[row["operation_ref"]].current.span[1],
        )
        for row in rows
    ]
