"""Writers, their outside-transaction encoders and condition digests for WorkbenchHistoryEntries."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Tuple

from core.models.workbench_run_compute import EntryDigests
from core.models.workbench_run_receipt import PersistedReceipt, RunReceipt
from core.services.workbench.facts.candidate_facts import GenerationFacts
from core.services.workbench.facts.trial_scenario_archive import SavedTrialScenario
from core.shared.local_datetime import datetime_to_us
from core.shared.strict_json import canonical_json
from data.repositories.workbench_history_catalog_repo import WorkbenchHistoryCatalogRepository

from .conditions import extract_entry_condition_digests, unrecorded_objective
from .metric_window import history_window_bounds
from .packets import RunPacket, TrialPacket


def _require_write_tx(conn) -> None:
    if not conn.in_transaction:
        raise RuntimeError("History entry writer requires the caller's write transaction")


def _entry_digests(packet) -> EntryDigests:
    objective, static_digest, cal_7d_digest = extract_entry_condition_digests(packet, history_window_bounds(packet))
    return EntryDigests(canonical_json(objective), static_digest, cal_7d_digest)


def prepare_run_admitted_entry(
    *,
    head: Mapping[str, Any],
    accepted: datetime,
    baseline: Mapping[str, Any],
) -> Tuple[Any, ...]:
    """The admitted run's history entry row, built from its head and the official ``baseline`` its admission
    captured, without a database read; the admission writes it under its write lock with
    ``insert_admitted_run_entry``.

    ``accepted`` is the admission's one factory-local clock reading, which ``head["accepted_at"]`` stores as text;
    the entry's occurrence is taken from it directly. A queued run has scored no candidate, so its objective is the
    fixed unrecorded basis; ``record_run_finished`` replaces it with the finished run's own."""
    run_ref = head["run_ref"]
    entry_ref = "run:" + run_ref
    accepted_at = head["accepted_at"]
    times = {
        "accepted_at": accepted_at,
        "started_at": head["started_at"],
        "finished_at": head["finished_at"],
        "adopted_at": None,
        "committed_at_utc": None,
        "schedule_time": None,
    }
    return (
        entry_ref,
        head["state"],
        accepted_at,
        accepted.date().isoformat(),
        datetime_to_us(accepted),
        "accepted_at_factory_local",
        run_ref,
        head["request_key"],
        baseline["plan_ref"],
        baseline["version"],
        canonical_json(times),
        canonical_json(unrecorded_objective(RunPacket.kind, run_ref)),
    )


def insert_admitted_run_entry(conn, row: Tuple[Any, ...]) -> None:
    _require_write_tx(conn)
    WorkbenchHistoryCatalogRepository(conn).insert_run_entry(row)


def prepare_run_entry_digests(
    run_ref: str,
    capture: Mapping[str, Any],
    facts: GenerationFacts,
    result: RunReceipt,
    candidate: Optional[Dict[str, Any]],
    raw_tasks: Optional[List[Dict[str, Any]]],
) -> EntryDigests:
    """A run archive's encoded objective and condition digests for ``candidate`` with its saved tasks, computed from
    already-verified archive facts with no transaction open: a finished run's entry digests its selected candidate,
    a candidate adoption's entry the adopted one."""
    return _entry_digests(RunPacket(run_ref, capture, facts, result, candidate, raw_tasks))


def prepare_trial_adoption_digests(scenario_ref: str, scenario: SavedTrialScenario) -> EntryDigests:
    """A saved scenario's encoded objective and condition digests for its trial adoption entry, computed with no
    transaction open before the adoption takes its write lock."""
    return _entry_digests(
        TrialPacket(scenario_ref, scenario.saved, scenario.head, scenario.rows, scenario.origin)
    )


@dataclass(frozen=True)
class EncodedRunEntry:
    """A finished run's history entry columns, encoded before its completion transaction
    (``encode_run_finished_entry``); the transaction adds only the receipt ref it allocates (``record_run_finished``)."""

    entry_ref: str
    state: str
    selected_candidate_ref: Optional[str]
    selection_json: str
    times_json: str
    objective_json: str
    static_digest: Optional[str]
    cal_7d_digest: Optional[str]


def encode_run_finished_entry(
    *,
    run_ref: str,
    accepted_at: str,
    started_at: Optional[str],
    finished_at: str,
    result: RunReceipt,
    entry_digests: EntryDigests,
) -> EncodedRunEntry:
    """The run's entry as its end leaves it, encoded with no transaction open. Only a receipt with saved results
    records a selection, one of its own candidates (``result_preparation``); a failed or interrupted run is catalogued
    with an empty selection. ``finished_at`` is the end's one clock reading, the one its job and receipt store."""
    if isinstance(result, PersistedReceipt):
        selection = result.selection
        selected = selection["selected_candidate_ref"]
    else:
        selection, selected = {}, None
    times = {
        "accepted_at": accepted_at,
        "started_at": started_at,
        "finished_at": finished_at,
        "adopted_at": None,
        "committed_at_utc": None,
        "schedule_time": None,
    }
    return EncodedRunEntry(
        "run:" + run_ref,
        result.state,
        selected,
        canonical_json(selection),
        canonical_json(times),
        entry_digests.objective_json,
        entry_digests.static_digest,
        entry_digests.cal_7d_digest,
    )


def record_run_finished(conn, entry: EncodedRunEntry, receipt_ref: str) -> None:
    """Replace the admitted run's entry with ``entry`` under the receipt ref its completion transaction allocated."""
    _require_write_tx(conn)
    updated = WorkbenchHistoryCatalogRepository(conn).update_run_entry(
        (
            entry.state,
            receipt_ref,
            entry.selected_candidate_ref,
            entry.selected_candidate_ref,
            entry.selection_json,
            entry.times_json,
            entry.objective_json,
            entry.static_digest,
            entry.cal_7d_digest,
            entry.entry_ref,
        )
    )
    if updated != 1:
        raise ValueError("Run history entry update did not affect exactly one row")


_ADOPTION_LABELS = {"candidate_adoption": "候选正式采用", "trial_adoption": "试调正式采用"}


def record_adoption_entry(
    conn,
    *,
    request_key: str,
    receipt_ref: str,
    committed_at_utc: str,
    provenance: Mapping[str, Any],
    entry_digests: EntryDigests,
    plan_ref: str,
    plan_version: int,
    adopted_at: datetime,
    schedule_time: str,
) -> None:
    """An official adoption's entry under its final receipt ref, written after receipt insertion. ``provenance`` is the
    adopted plan's (``source_kind`` ``candidate_adoption`` or ``trial_adoption``): its ``source_ref`` is the adopted
    candidate or scenario, its ``run_ref`` / ``draft_ref`` the candidate's run or the scenario's draft (None on the
    other kind). ``entry_digests`` were computed before the write lock from the verified run archive
    (``prepare_run_entry_digests``) or the saved scenario (``prepare_trial_adoption_digests``)."""
    _require_write_tx(conn)
    source_kind = provenance["source_kind"]
    label = _ADOPTION_LABELS[source_kind]
    by_candidate = source_kind == "candidate_adoption"
    adopted_text = adopted_at.isoformat(timespec="seconds")
    times = {
        "accepted_at": None,
        "started_at": None,
        "finished_at": None,
        "adopted_at": adopted_text,
        "committed_at_utc": committed_at_utc,
        "schedule_time": schedule_time,
    }
    WorkbenchHistoryCatalogRepository(conn).insert_official_entry(
        (
            "adoption:" + receipt_ref,
            source_kind,
            adopted_text,
            adopted_at.date().isoformat(),
            datetime_to_us(adopted_at),
            "adopted_at_factory_local",
            f"{label} · 正式计划 v{plan_version}",
            provenance["run_ref"],
            provenance["source_ref"] if by_candidate else None,
            None if by_candidate else provenance["source_ref"],
            provenance["draft_ref"],
            plan_ref,
            plan_version,
            receipt_ref,
            request_key,
            provenance["baseline_ref"],
            provenance["baseline_version"],
            canonical_json(times),
            entry_digests.objective_json,
            entry_digests.static_digest,
            entry_digests.cal_7d_digest,
        )
    )
