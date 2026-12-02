"""Settle unfinished runs in this single-host runtime; no time-based retry or lease expiry.

A run's candidates, receipt and terminal state commit in one completion transaction (``worker.py``
with ``run/terminal.py``), so an unfinished run never has saved results to settle from.
"""

from datetime import datetime
from typing import Callable

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_run_receipt import FailedReceipt
from core.services.scheduler.schedule_lock import RUN_SCHEDULE_LOCK
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from data.repositories.workbench_run_repo import WorkbenchRunRepository

from .terminal import prepare_terminal_without_results, record_terminal_without_results


def recover_unfinished_runs(
    conn,
    *,
    clock: Callable[[], datetime],
    run_ref=None,
):
    """Settle every unfinished run in scope as interrupted while holding the local scheduler lock."""
    if conn.in_transaction:
        raise RuntimeError("Run recovery must own the outer transaction")
    repo = WorkbenchRunRepository(conn)
    lock = RUN_SCHEDULE_LOCK
    if not lock.acquire(blocking=False):
        return {"recovered": [], "scheduling_busy": True}
    try:
        to_recover = []
        with candidate_read_snapshot(conn):
            for row in repo.unfinished(run_ref):
                result = FailedReceipt(
                    "interrupted",
                    {"code": "run_interrupted", "message": "本次排产已中断，未生成候选方案。请重新排产。"},
                    None,
                )
                entry_digests = prepare_terminal_without_results(conn, row["run_ref"], result)
                to_recover.append((row, result, entry_digests))
        if not to_recover:
            return {"recovered": [], "scheduling_busy": False}
        recovered = []
        with TransactionManager(conn).transaction(begin_immediate=True):
            now = clock().isoformat(timespec="microseconds")
            for row, result, entry_digests in to_recover:
                record_terminal_without_results(conn, row, result, now, entry_digests=entry_digests)
                recovered.append(row["run_ref"])
        return {"recovered": recovered, "scheduling_busy": False}
    finally:
        lock.release()
