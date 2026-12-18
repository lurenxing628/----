"""A run's end: encoded with no transaction open, then written inside the caller's completion transaction.

Every end, with or without saved results, takes one finish time and encodes its receipt, terminal state and history
entry before the worker or restart recovery opens its write transaction; the transaction only allocates the receipt
ref and writes the encoded columns. Everything written rolls back together, so a failed history entry leaves neither a
receipt nor a terminal state behind.
"""

from dataclasses import dataclass
from typing import Any, Dict, Mapping

from core.models.workbench_run_compute import EntryDigests
from core.models.workbench_run_receipt import FailedReceipt, RunReceipt
from core.services.workbench.facts.candidate_facts import GenerationFacts
from core.services.workbench.facts.decision_read_model import failure_header
from core.services.workbench.history_entries.writer import (
    EncodedRunEntry,
    encode_run_finished_entry,
    prepare_run_entry_digests,
    record_run_finished,
)
from core.shared.strict_json import canonical_json
from data.repositories.workbench_run_repo import WorkbenchRunRepository, encode_result


@dataclass(frozen=True)
class PreparedTerminal:
    """One run's end, every stored column encoded: ``result`` is the receipt (``encode_result``), ``finished_at`` the
    end's one clock reading the job, the receipt and the history entry all store."""

    run_ref: str
    finished_at: str
    result: Mapping[str, str]
    entry: EncodedRunEntry


@dataclass(frozen=True)
class PreparedFailedTerminal:
    """A failed or interrupted run's end: its decision read model header beside the common terminal columns."""

    header_json: str
    terminal: PreparedTerminal


def prepare_run_terminal(
    row: Mapping[str, Any], body: RunReceipt, entry_digests: EntryDigests, finished_at: str
) -> PreparedTerminal:
    """Encode the end of the claimed run ``row`` with receipt ``body`` at ``finished_at``."""
    run_ref = row["run_ref"]
    return PreparedTerminal(
        run_ref,
        finished_at,
        encode_result(body.document()),
        encode_run_finished_entry(
            run_ref=run_ref,
            accepted_at=row["accepted_at"],
            started_at=row["started_at"],
            finished_at=finished_at,
            result=body,
            entry_digests=entry_digests,
        ),
    )


def prepare_terminal_without_results(
    row: Mapping[str, Any], capture: Mapping[str, Any], facts: GenerationFacts, result: FailedReceipt, finished_at: str
) -> PreparedFailedTerminal:
    """Encode a failed or interrupted end from the run archive its caller admitted once (``capture`` with its
    ``facts``): the worker's for its computation, restart recovery's from ``unfinished``."""
    digests = prepare_run_entry_digests(row["run_ref"], capture, facts, result, None, None)
    return PreparedFailedTerminal(
        canonical_json(failure_header(result)), prepare_run_terminal(row, result, digests, finished_at)
    )


def record_run_terminal(conn, terminal: PreparedTerminal) -> Dict[str, Any]:
    """Store the encoded receipt and terminal state, then the history entry under the receipt ref just allocated."""
    written = WorkbenchRunRepository(conn).finish_prepared(terminal.run_ref, terminal.result, terminal.finished_at)
    record_run_finished(conn, terminal.entry, written["receipt_ref"])
    return written


def record_terminal_without_results(conn, failed: PreparedFailedTerminal) -> Dict[str, Any]:
    """A failed or interrupted run: its read model's header, then the receipt, terminal state and entry."""
    terminal = failed.terminal
    WorkbenchRunRepository(conn).finish_failed_decision_read_model(terminal.run_ref, failed.header_json)
    return record_run_terminal(conn, terminal)
