"""One command session for adopting a validated plan into the official schedule."""

import getpass
import threading
from datetime import datetime
from typing import Any, Callable, Dict, Protocol, Sequence, Type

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
        self._enabled()
        return validate(self.conn, context_ref, evaluated_at=self.clock())

    def _preview_result(
        self, context_ref, evidence: AdoptionEvidence, *, warnings: Sequence[Dict[str, Any]]
    ):
        issues = list(warnings)
        return {
            "baseline": {"plan_ref": evidence.baseline["plan_ref"], "version": evidence.baseline["version"]},
            "task_count": len(evidence.outcome.validated_payload.schedule_rows),
            "validation": {"status": "warning" if issues else "valid", "can_adopt": True, "issues": issues},
            "write_context": self.context_factory(context_ref, [self._action], evidence.snapshot),
        }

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
            adopted_at = self.clock()
            evidence = validate(self.conn, context_ref, ticket.confirm_snapshot, evaluated_at=adopted_at)
            return evidence, adopted_at

        def mutate(guarded):
            evidence, adopted_at = guarded
            # The adoption time is read once here; validation, the plan head, its log and the history entry all share it.
            return persist(self.conn, evidence, intent, request_key, application_operator=getpass.getuser(),
                           adopted_at=adopted_at)

        # Short adoption requests share one mutex; never wait behind a long run.
        # BEGIN IMMEDIATE still serializes writers on independent connections, and the commit looks the receipt up
        # again under it before guarding.
        with _ADOPTION_LOCK:
            if not RUN_SCHEDULE_LOCK.acquire(blocking=False):
                # A concurrent request with the same request_key may have committed just before a worker took
                # RUN_SCHEDULE_LOCK: it replays rather than reporting the scheduler busy.
                replayed = self.commands.replay_prepared(request_key=request_key, intent=prepared_intent)
                if replayed is not None:
                    return replayed
                raise WorkbenchCommandRejected("scheduling_busy", self._busy_message)
            try:
                return self.commands.execute_prepared(
                    request_key=request_key,
                    intent=prepared_intent,
                    admitted_ticket=admitted,
                    guard=guard,
                    mutate=mutate,
                )
            finally:
                RUN_SCHEDULE_LOCK.release()
