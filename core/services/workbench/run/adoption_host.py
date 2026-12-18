"""One command session for adopting a validated plan into the official schedule.

An adoption reads its facts in a short read transaction, validates them and prepares the whole official plan with no
transaction open (``prefetch``), and only writes it under BEGIN IMMEDIATE (``write``), in the shared two-attempt
protocol of ``WorkbenchCommandService.execute_prepared_prefetched``.
"""

import threading
from datetime import datetime
from typing import Any, Callable, Dict, Protocol, Sequence, Tuple, Type, TypeVar

from core.models.schedule_arrangement import ValidatedSchedulePayload
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.services.scheduler.schedule_lock import RUN_SCHEDULE_LOCK
from core.services.workbench import messages
from core.services.workbench.command_prefetch import run_with_stamp_retry
from core.services.workbench.commands import (
    AdmittedTicket,
    WorkbenchCommandService,
    admit_command_intent,
)

_ADOPTION_LOCK = threading.Lock()
_PreparedT = TypeVar("_PreparedT")


class AdoptionEvidence(Protocol):
    """What the shared session reads from CandidateAdoptionEvidence and TrialAdoptionEvidence."""

    @property
    def baseline(self) -> Dict[str, Any]: ...

    @property
    def snapshot(self) -> Dict[str, Any]: ...

    @property
    def payload(self) -> ValidatedSchedulePayload: ...


class AdoptionCommandHost:
    _action: str
    _blocked_error: Type[WorkbenchCommandRejected]
    _disabled_code: str
    _outer_message: str
    _busy_message: str

    def __init__(self, conn, *, integration_enabled, context_factory, context_admitter,
                 clock: Callable[[], datetime]):
        self.conn = conn
        self.clock = clock
        # 只有配置明确开通（``True``）才接通采用；路由原样交来配置值，未配置或其他值都按未开通。
        self.integration_enabled = integration_enabled is True
        self.context_factory = context_factory
        self.context_admitter = context_admitter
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

    def _preview_result(
        self, context_ref, evidence: AdoptionEvidence, *, warnings: Sequence[Dict[str, Any]]
    ):
        issues = list(warnings)
        return {
            "baseline": {"plan_ref": evidence.baseline["plan_ref"], "version": evidence.baseline["version"]},
            "task_count": len(evidence.payload.schedule_rows),
            "validation": {"status": "warning" if issues else "valid", "can_adopt": True, "issues": issues},
            "write_context": self.context_factory(context_ref, [self._action], evidence.snapshot),
        }

    def _execute_adoption(
        self,
        context_ref,
        write_token,
        request_key,
        intent,
        *,
        prefetch: Callable[[Any], Tuple[_PreparedT, Any]],
        write: Callable[[_PreparedT], WorkbenchCommandOutcome],
    ):
        """``prefetch(ticket)`` reads the adoption's facts in a short read transaction (sampling ``self.clock`` once
        after its first read), then with no transaction open validates them, confirms ``ticket``'s snapshot and prepares
        the official plan and its history digests, returning ``(prepared, write_stamp)``. ``write(prepared)`` only
        writes, under the write lock that re-checks the ticket is still live."""
        prepared_intent = admit_command_intent(
            action=self._action, context_ref=context_ref, normalized_input=intent
        )
        # A committed intent replays even while the scheduler refuses new work or the ticket expired.
        replayed = self.commands.replay_prepared(request_key=request_key, intent=prepared_intent)
        if replayed is not None:
            return replayed

        def admit_ticket():
            ticket = self.context_admitter(write_token, context_ref, self._action)
            self._enabled()
            return ticket

        admitted = self.commands.admit_ticket_or_replay(
            request_key=request_key, intent=prepared_intent, admit_ticket=admit_ticket
        )
        if not isinstance(admitted, AdmittedTicket):
            return admitted

        def confirm_in_lock(ticket, _facts_changed):
            ticket.confirm_live()

        # Short adoption requests share one mutex; never wait behind a long run.
        # BEGIN IMMEDIATE still serializes writers on independent connections, and the commit looks the receipt up
        # again under it before confirming the ticket.
        with _ADOPTION_LOCK:
            if not RUN_SCHEDULE_LOCK.acquire(blocking=False):
                # A concurrent request with the same request_key may have committed just before a worker took
                # RUN_SCHEDULE_LOCK: it replays rather than reporting the scheduler busy.
                replayed = self.commands.replay_prepared(request_key=request_key, intent=prepared_intent)
                if replayed is not None:
                    return replayed
                raise WorkbenchCommandRejected("scheduling_busy", self._busy_message)
            try:
                return self.commands.execute_prepared_prefetched(
                    request_key=request_key,
                    intent=prepared_intent,
                    admitted_ticket=admitted,
                    prefetch=prefetch,
                    confirm_in_lock=confirm_in_lock,
                    mutate=write,
                )
            finally:
                RUN_SCHEDULE_LOCK.release()
