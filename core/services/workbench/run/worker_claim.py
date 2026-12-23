"""Claim a queued run in one short write transaction; a SQLite lock surfaces as ``RunClaimBusy``."""

import sqlite3
from typing import Any, Dict, Optional

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_job import PROCESS_EXECUTOR_REF
from data.repositories.workbench_run_repo import WorkbenchRunRepository


class RunClaimBusy(RuntimeError):
    """The claim transaction met a SQLite lock at ``BEGIN``, inside it or at ``COMMIT``; nothing was computed.

    The caller retries only after a fresh connection reads the run still queued; any other unfinished state
    goes to reconciliation.
    """


def is_sqlite_lock(exc: sqlite3.OperationalError) -> bool:
    # Python 3.8 exposes no SQLite error code; SQLITE_BUSY / SQLITE_LOCKED carry exactly these messages.
    return str(exc) in ("database is locked", "database table is locked")


def claim_run(conn, run_ref, now) -> Optional[Dict[str, Any]]:
    """``None`` once this transaction claimed the queued run; otherwise the run's lightweight head state.

    The transaction reads only the run head; the admitted archive is the caller's to read after the claim.
    """
    repo = WorkbenchRunRepository(conn)
    try:
        with TransactionManager(conn).transaction(begin_immediate=True):
            head = repo.head(run_ref)
            if head is None:
                raise WorkbenchCommandRejected(
                    "entity_not_found", "找不到这次排产，页面没有打开。请到「排产记录」重新选择。", 404
                )
            if head["state"] != "queued":
                return {"run_ref": run_ref, "state": head["state"]}
            repo.claim(run_ref, PROCESS_EXECUTOR_REF, now())
        return None
    except sqlite3.OperationalError as exc:
        if is_sqlite_lock(exc):
            raise RunClaimBusy("Run claim hit a transient SQLite lock before computation") from exc
        raise
