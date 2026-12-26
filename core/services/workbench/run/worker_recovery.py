"""Settle unfinished runs in this single-host runtime; no time-based retry or lease expiry.

A run's candidates, receipt and terminal state commit in one completion transaction (``worker.py``
with ``run/terminal.py``), so an unfinished run never has saved results to settle from.
"""

import sqlite3
import time
from datetime import datetime
from typing import Callable, TypeVar

from core.infrastructure.database import is_sqlite_lock
from core.infrastructure.transaction import TransactionManager
from core.models.workbench_run_receipt import FailedReceipt
from core.services.scheduler.schedule_lock import RUN_SCHEDULE_LOCK
from core.services.workbench.facts.candidate_facts import admit_generation_facts
from core.services.workbench.facts.candidate_store import decode_capture_row
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from data.repositories.workbench_run_repo import WorkbenchRunRepository

from .terminal import prepare_terminal_without_results, record_terminal_without_results

# 定向对账（``run_ref`` 已知）等排产锁的上限：worker 刚在写结果时失败放锁，只等可能抢到锁的在途采用请求那一小段。
_TARGETED_LOCK_TIMEOUT_SECONDS = 5.0
_TARGETED_SQLITE_LOCK_RETRIES = 12
_T = TypeVar("_T")


def _retry_targeted_sqlite_lock(run_ref, operation: Callable[[], _T]) -> _T:
    if run_ref is None:
        return operation()
    attempt = 0
    while True:
        try:
            return operation()
        except sqlite3.OperationalError as exc:
            if not is_sqlite_lock(exc) or attempt >= _TARGETED_SQLITE_LOCK_RETRIES:
                raise
            attempt += 1
            time.sleep(min(0.5, 0.05 * attempt))


INTERRUPTED_RECEIPT = FailedReceipt(
    "interrupted", {"code": "run_interrupted", "message": "本次排产已中断，未生成候选方案。请重新排产。"}, None
)


def recover_unfinished_runs(
    conn,
    *,
    clock: Callable[[], datetime],
    run_ref=None,
):
    """Settle every unfinished run in scope as interrupted while holding the local scheduler lock.

    Startup recovery (``run_ref is None``) only tries the lock; targeted reconciliation of one run waits for it a
    bounded time. The read snapshot only reads each run's head with its archive documents in one query
    (``unfinished``). After it closes, the whole batch takes one finish time and every run's end is encoded from its
    archive, admitted once; one ``BEGIN IMMEDIATE`` transaction then writes them all, so a failure leaves none. With
    nothing to settle no clock is read and no write transaction opens."""
    if conn.in_transaction:
        raise RuntimeError("Run recovery must own the outer transaction")
    repo = WorkbenchRunRepository(conn)
    lock = RUN_SCHEDULE_LOCK
    acquired = lock.acquire(blocking=False) if run_ref is None else lock.acquire(timeout=_TARGETED_LOCK_TIMEOUT_SECONDS)
    if not acquired:
        return {"recovered": [], "scheduling_busy": True}
    try:

        def _read_unfinished():
            with candidate_read_snapshot(conn):
                return repo.unfinished(run_ref)

        rows = _retry_targeted_sqlite_lock(run_ref, _read_unfinished)
        if not rows:
            return {"recovered": [], "scheduling_busy": False}
        finished_at = clock().isoformat(timespec="microseconds")
        ends = []
        for row in rows:
            capture = decode_capture_row(row["run_ref"], row)
            ends.append(
                prepare_terminal_without_results(
                    row, capture, admit_generation_facts(capture), INTERRUPTED_RECEIPT, finished_at
                )
            )

        def _write_ends():
            with TransactionManager(conn).transaction(begin_immediate=True):
                for end in ends:
                    record_terminal_without_results(conn, end)

        _retry_targeted_sqlite_lock(run_ref, _write_ends)
        return {"recovered": [row["run_ref"] for row in rows], "scheduling_busy": False}
    finally:
        lock.release()
