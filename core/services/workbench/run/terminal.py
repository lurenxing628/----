"""A run's end inside the caller's completion transaction: receipt, terminal state and history entry.

The worker and restart recovery already own the write transaction; everything written here rolls
back with it, so a failed history entry leaves neither a receipt nor a terminal state behind.
"""

from typing import Any, Dict, Mapping, Optional, Tuple

from core.models.workbench_run_receipt import FailedReceipt, RunReceipt
from core.services.workbench.facts.candidate_facts import admit_generation_facts
from core.services.workbench.facts.candidate_store import CandidateStore, decode_capture_row
from core.services.workbench.facts.decision_read_model import failure_header
from core.services.workbench.history_entries.writer import prepare_run_entry_digests, record_run_finished
from data.repositories.workbench_run_repo import WorkbenchRunRepository, encode_result


def record_run_terminal(
    conn,
    run_ref: str,
    encoded: Mapping[str, str],
    body: RunReceipt,
    now: str,
    *,
    accepted_at: Optional[str],
    started_at: Optional[str],
    entry_digests: Tuple[Dict[str, Any], Optional[str], Optional[str]],
) -> Dict[str, Any]:
    """Store the encoded receipt and terminal state, then catalogue ``body``, the same receipt before encoding."""
    written = WorkbenchRunRepository(conn).finish_prepared(run_ref, encoded, now)
    record_run_finished(
        conn,
        run_ref=run_ref,
        state=written["state"],
        accepted_at=accepted_at,
        started_at=started_at,
        finished_at=now,
        receipt_ref=written["receipt_ref"],
        result=body,
        entry_digests=entry_digests,
    )
    return written


def prepare_terminal_without_results_from_row(
    row: Mapping[str, Any], result: FailedReceipt
) -> Tuple[Dict[str, Any], Optional[str], Optional[str]]:
    """Precompute history-entry digests from a full WorkbenchRunJobs row already read by the caller."""
    run_ref = row["run_ref"]
    capture = decode_capture_row(run_ref, row)
    return prepare_run_entry_digests(run_ref, capture, admit_generation_facts(capture), result, None, None)


def prepare_terminal_without_results(
    conn, run_ref: str, result: FailedReceipt
) -> Tuple[Dict[str, Any], Optional[str], Optional[str]]:
    """Precompute history-entry digests for a failed or interrupted run outside the write transaction."""
    store = CandidateStore(conn)
    capture = store.capture(run_ref)
    return prepare_run_entry_digests(run_ref, capture, store.generation_facts(capture), result, None, None)


def record_terminal_without_results(
    conn,
    row: Mapping[str, Any],
    result: FailedReceipt,
    now: str,
    *,
    entry_digests: Tuple[Dict[str, Any], Optional[str], Optional[str]],
) -> Dict[str, Any]:
    """A failed or interrupted run: its read model's header, then the receipt, terminal state and entry."""
    run_ref = row["run_ref"]
    WorkbenchRunRepository(conn).finish_failed_decision_read_model(run_ref, failure_header(result))
    return record_run_terminal(
        conn,
        run_ref,
        encode_result(result.document()),
        result,
        now,
        accepted_at=row["accepted_at"],
        started_at=row["started_at"],
        entry_digests=entry_digests,
    )
