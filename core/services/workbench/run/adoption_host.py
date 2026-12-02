"""One command session for adopting a validated plan into the official schedule."""

import getpass
import threading
from datetime import datetime
from typing import Any, Callable, Dict, Protocol, Type

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.scheduler.schedule_lock import RUN_SCHEDULE_LOCK
from core.services.workbench import messages
from core.services.workbench.commands import (
    AdmittedTicket,
    WorkbenchCommandService,
    admit_command_intent,
)

_ADOPTION_LOCK = threading.Lock()


class AdoptionEvidence(Protocol):
    """What the shared session reads from CandidateAdoptionEvidence and TrialAdoptionEvidence."""

    @property
    def baseline(self) -> Dict[str, Any]: ...

    @property
    def snapshot(self) -> Dict[str, Any]: ...

    @property
    def outcome(self) -> Any: ...


class AdoptionCommandHost:
    _action: str
    _blocked_error: Type[WorkbenchCommandRejected]
    _disabled_code: str
    _outer_message: str
    _busy_message: str

    def __init__(self, conn, *, integration_enabled=False, context_factory, context_admitter,
                 clock: Callable[[], datetime]):
        self.conn = conn
        self.clock = clock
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
        self._enabled()
        return validate(self.conn, context_ref)

    def _preview_result(self, context_ref, evidence: AdoptionEvidence):
        return {"baseline": {"plan_ref": evidence.baseline["plan_ref"], "version": evidence.baseline["version"]},
                "task_count": len(evidence.outcome.validated_payload.schedule_rows),
                "validation": {"status": "valid", "can_adopt": True, "issues": []},
                "write_context": self.context_factory(context_ref, [self._action], evidence.snapshot)}

    def _execute_adoption(self, context_ref, write_token, request_key, intent, *, validate, persist):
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

        def guard(ticket):
            ticket.confirm_live()
            evidence = validate(self.conn, context_ref)
            ticket.confirm_snapshot(evidence.snapshot)
            return evidence

        def mutate(evidence):
            # The adoption time is read once here; the plan head, its log and the history entry all record it.
            return persist(self.conn, evidence, intent, request_key, application_operator=getpass.getuser(),
                           adopted_at=self.clock())

        # Short adoption requests share one mutex; never wait behind a long run.
        # BEGIN IMMEDIATE still serializes writers on independent connections.
        with _ADOPTION_LOCK:
            acquired = RUN_SCHEDULE_LOCK.acquire(blocking=False)
            try:
                # A concurrent request with the same request_key may have committed while waiting on
                # _ADOPTION_LOCK or just before a worker took RUN_SCHEDULE_LOCK; check once for both paths.
                replayed = self.commands.replay_prepared(request_key=request_key, intent=prepared_intent)
                if replayed is not None:
                    return replayed
                if not acquired:
                    raise WorkbenchCommandRejected("scheduling_busy", self._busy_message)
                return self.commands.execute_prepared(
                    request_key=request_key,
                    intent=prepared_intent,
                    admitted_ticket=admitted,
                    guard=guard,
                    mutate=mutate,
                )
            finally:
                if acquired:
                    RUN_SCHEDULE_LOCK.release()
