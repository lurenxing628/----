"""One command session for adopting a validated plan into the official schedule.

An adoption reads its facts in a short read transaction, validates them and prepares the whole official plan with no
transaction open (``prefetch``), and only writes it under BEGIN IMMEDIATE (``write``), with single-layer bounded
``SQLITE_BUSY`` backoff and zero coarse process locks.
"""

import sqlite3
import time
from datetime import datetime
from typing import Any, Callable, Dict, Protocol, Sequence, Tuple, Type, TypeVar

from core.infrastructure.database import is_sqlite_lock
from core.models.schedule_arrangement import ValidatedSchedulePayload
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.services.workbench import messages
from core.services.workbench.command_prefetch import DomainRevisionStamp, run_with_stamp_retry
from core.services.workbench.commands import WorkbenchCommandService

_BUSY_MAX_RETRIES = 6
_PreparedT = TypeVar("_PreparedT")


def _noop_confirm(_prepared: Any) -> None:
    return None


class AdoptionEvidence(Protocol):
    """What the shared session reads from CandidateAdoptionEvidence and TrialAdoptionEvidence."""

    @property
    def baseline(self) -> Dict[str, Any]: ...

    @property
    def payload(self) -> ValidatedSchedulePayload: ...


class AdoptionCommandHost:
    _action: str
    _blocked_error: Type[WorkbenchCommandRejected]
    _disabled_code: str
    _outer_message: str

    def __init__(self, conn, *, integration_enabled, clock: Callable[[], datetime]):
        self.conn = conn
        self.clock = clock
        # 只有配置明确开通（``True``）才接通采用；路由原样交来配置值，未配置或其他值都按未开通。
        self.integration_enabled = integration_enabled is True
        self.commands = WorkbenchCommandService(conn)

    def _outer(self):
        if self.conn.in_transaction:
            raise RuntimeError(self._outer_message)

    def _enabled(self):
        if not self.integration_enabled:
            raise self._blocked_error(self._disabled_code, messages.UNAVAILABLE)

    def _prepare_preview(self, context_ref, validate):
        """``validate(conn, context_ref, clock=...)`` reads in its own short read transaction, samples ``clock`` once
        after its first read and validates with no transaction open; a read at its stamp that meets a newer commit
        reruns the whole check once (``run_with_stamp_retry``)."""
        self._enabled()
        return run_with_stamp_retry(lambda: validate(self.conn, context_ref, clock=self.clock))

    def _preview_result(self, evidence: AdoptionEvidence, *, warnings: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        issues = list(warnings)
        return {
            "baseline": {"plan_ref": evidence.baseline["plan_ref"], "version": evidence.baseline["version"]},
            "task_count": len(evidence.payload.schedule_rows),
            "validation": {"status": "warning" if issues else "valid", "can_adopt": True, "issues": issues},
            "capabilities": {self._action: True},
            "blocked_reasons": [],
        }

    def _execute_adoption(
        self,
        *,
        receipt_ref: str,
        prefetch: Callable[[], Tuple[_PreparedT, DomainRevisionStamp]],
        write: Callable[[_PreparedT], WorkbenchCommandOutcome],
        confirm_in_lock: Callable[[_PreparedT], None] = _noop_confirm,
    ) -> Dict[str, Any]:
        """Run unlocked ``prefetch()`` and commit via ``BEGIN IMMEDIATE`` with bounded ``SQLITE_BUSY`` backoff."""
        self._enabled()
        attempt = 0
        while True:
            try:
                return self.commands.execute_prefetched(
                    action=self._action,
                    prefetch=prefetch,
                    confirm_in_lock=confirm_in_lock,
                    mutate=write,
                    receipt_ref=receipt_ref,
                )
            except WorkbenchCommandRejected as exc:
                cause = exc.__cause__
                if (
                    not (isinstance(cause, sqlite3.OperationalError) and is_sqlite_lock(cause))
                    or attempt >= _BUSY_MAX_RETRIES
                ):
                    raise
                attempt += 1
                time.sleep(min(0.5, 0.05 * attempt))
