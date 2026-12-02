"""Transactional writers and condition digests for WorkbenchHistoryEntries."""

from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Tuple, Union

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


def _entry_digests(packet) -> Tuple[Dict[str, Any], Optional[str], Optional[str]]:
    window = history_window_bounds(packet)
    return extract_entry_condition_digests(packet, window)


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
) -> Tuple[Dict[str, Any], Optional[str], Optional[str]]:
    """Compute a finished run's objective and condition digests from already-verified archive facts."""
    return _entry_digests(RunPacket(run_ref, "run:" + run_ref, capture, facts, result, candidate, raw_tasks))


def record_run_finished(
    conn,
    *,
    run_ref: str,
    state: str,
    accepted_at: Optional[str],
    started_at: Optional[str],
    finished_at: str,
    receipt_ref: str,
    result: RunReceipt,
    entry_digests: Tuple[Dict[str, Any], Optional[str], Optional[str]],
) -> None:
    _require_write_tx(conn)
    repo = WorkbenchHistoryCatalogRepository(conn)
    entry_ref = "run:" + run_ref
    # Only a receipt with saved results records a selection, and it selects one of its own candidates
    # (result_preparation); a failed or interrupted run is catalogued with an empty selection.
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
    objective, static_digest, cal_7d_digest = entry_digests
    updated = repo.update_run_entry(
        (
            state,
            receipt_ref,
            selected,
            selected,
            canonical_json(selection),
            canonical_json(times),
            canonical_json(objective),
            static_digest,
            cal_7d_digest,
            entry_ref,
        )
    )
    if updated != 1:
        raise ValueError("Run history entry update did not affect exactly one row")


_ADOPTION_LABELS = {"candidate_adoption": "候选正式采用", "trial_adoption": "试调正式采用"}


def record_candidate_adoption_entry(
    conn,
    *,
    request_key: str,
    receipt_ref: str,
    committed_at_utc: str,
    provenance: Mapping[str, Any],
    capture: Mapping[str, Any],
    facts: GenerationFacts,
    receipt: PersistedReceipt,
    candidate: Dict[str, Any],
    tasks: List[Dict[str, Any]],
    plan_ref: str,
    plan_version: int,
    adopted_at: datetime,
    schedule_time: str,
) -> None:
    """A candidate adoption's entry, digested from the run archive this adoption's write transaction read and
    verified (``validate_adoption``): written directly under its final receipt ref after receipt insertion."""
    run_ref = provenance["run_ref"]
    entry_ref = "adoption:" + receipt_ref
    packet = RunPacket(run_ref, entry_ref, capture, facts, receipt, candidate, tasks)
    _insert_adoption_entry(
        conn,
        packet,
        provenance=provenance,
        run_ref=run_ref,
        candidate_ref=provenance["source_ref"],
        scenario_ref=None,
        draft_ref=None,
        receipt_ref=receipt_ref,
        committed_at_utc=committed_at_utc,
        request_key=request_key,
        plan_ref=plan_ref,
        plan_version=plan_version,
        adopted_at=adopted_at,
        schedule_time=schedule_time,
    )


def record_trial_adoption_entry(
    conn,
    *,
    request_key: str,
    receipt_ref: str,
    committed_at_utc: str,
    scenario: SavedTrialScenario,
    provenance: Mapping[str, Any],
    plan_ref: str,
    plan_version: int,
    adopted_at: datetime,
    schedule_time: str,
) -> None:
    """A trial adoption's entry, digested from ``scenario``: written directly under its final receipt ref
    after receipt insertion."""
    scenario_ref = provenance["source_ref"]
    entry_ref = "adoption:" + receipt_ref
    packet = TrialPacket(
        scenario_ref,
        entry_ref,
        scenario.saved,
        scenario.head,
        scenario.rows,
        scenario.origin,
    )
    _insert_adoption_entry(
        conn,
        packet,
        provenance=provenance,
        run_ref=None,
        candidate_ref=None,
        scenario_ref=scenario_ref,
        draft_ref=provenance["draft_ref"],
        receipt_ref=receipt_ref,
        committed_at_utc=committed_at_utc,
        request_key=request_key,
        plan_ref=plan_ref,
        plan_version=plan_version,
        adopted_at=adopted_at,
        schedule_time=schedule_time,
    )


def _insert_adoption_entry(
    conn,
    packet: Union[RunPacket, TrialPacket],
    *,
    provenance: Mapping[str, Any],
    run_ref: Optional[str],
    candidate_ref: Optional[str],
    scenario_ref: Optional[str],
    draft_ref: Optional[str],
    receipt_ref: str,
    committed_at_utc: str,
    request_key: str,
    plan_ref: str,
    plan_version: int,
    adopted_at: datetime,
    schedule_time: str,
) -> None:
    _require_write_tx(conn)
    source_kind = provenance["source_kind"]
    adopted_text = adopted_at.isoformat(timespec="seconds")
    times = {
        "accepted_at": None,
        "started_at": None,
        "finished_at": None,
        "adopted_at": adopted_text,
        "committed_at_utc": committed_at_utc,
        "schedule_time": schedule_time,
    }
    objective, static_digest, cal_7d_digest = _entry_digests(packet)
    WorkbenchHistoryCatalogRepository(conn).insert_official_entry(
        (
            packet.entry_ref,
            source_kind,
            adopted_text,
            adopted_at.date().isoformat(),
            datetime_to_us(adopted_at),
            "adopted_at_factory_local",
            f"{_ADOPTION_LABELS[source_kind]} · 正式计划 v{plan_version}",
            run_ref,
            candidate_ref,
            scenario_ref,
            draft_ref,
            plan_ref,
            plan_version,
            receipt_ref,
            request_key,
            provenance["baseline_ref"],
            provenance["baseline_version"],
            canonical_json(times),
            canonical_json(objective),
            static_digest,
            cal_7d_digest,
        )
    )
