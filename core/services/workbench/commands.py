"""Atomic SQLite intent handling. Callers provide normalized input and domain actions."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from typing import Any, Callable, Dict, Generic, Iterator, Optional, Tuple, TypeVar, Union

from core.errors import BusinessError, ValidationError
from core.infrastructure.transaction import TransactionManager
from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.services.workbench.command_prefetch import FactsChanged, write_stamp
from data.repositories.workbench_command_repo import WorkbenchCommandRepository

_DEFAULT_CONFLICT_MESSAGE = "这个操作编号对应的内容和上次提交的不一样，请先核对上次的结果。"
_NOT_SAVED_MESSAGE = "这次保存结果尚未确认，请直接重试核对上次结果；仍不行请联系维护人员。"
_TicketT = TypeVar("_TicketT")
_PreparedT = TypeVar("_PreparedT")


@dataclass(frozen=True)
class PreparedCommandIntent:
    """One command intent validated and canonicalized once for replay and commit."""

    action: str
    context_ref: str
    input_text: str


@dataclass(frozen=True)
class AdmittedTicket(Generic[_TicketT]):
    """Step 0 ticket admitted in memory before taking any domain or SQLite write lock."""

    ticket: _TicketT


def admit_command_intent(*, action: object, context_ref: object, normalized_input: Any) -> PreparedCommandIntent:
    """Validate action/context_ref and serialize ``normalized_input`` once without touching SQLite."""
    # ``request_key`` was admitted with the command envelope (``command_body``). The action and context ref are
    # judged here: some routes pass raw request-body values as the context ref (for example a preview_ref).
    if not isinstance(action, str) or not action or not isinstance(context_ref, str) or not context_ref:
        raise WorkbenchCommandRejected("invalid_input", "没有指定要操作哪条记录或做什么操作。", 400)
    try:
        input_text = content_text(normalized_input, json_input=True)
    except (TypeError, ValueError, OverflowError) as exc:
        raise WorkbenchCommandRejected("invalid_input", "提交的内容里有存不下来的数据，操作没有完成。", 400) from exc
    return PreparedCommandIntent(action, context_ref, input_text)


@contextmanager
def _command_storage_boundary() -> Iterator[None]:
    try:
        yield
    except (WorkbenchCommandRejected, BusinessError, ValidationError):
        raise
    except Exception as exc:
        raise WorkbenchCommandRejected("storage_failure", _NOT_SAVED_MESSAGE, 500) from exc


class WorkbenchCommandService:
    def __init__(self, conn, logger=None):
        self.conn = conn
        self.repo = WorkbenchCommandRepository(conn, logger=logger)
        self.tx = TransactionManager(conn)

    def replay_prepared(self, *, request_key: str, intent: PreparedCommandIntent) -> Optional[Dict[str, Any]]:
        """Read-only replay using an already canonicalized ``PreparedCommandIntent``."""
        with _command_storage_boundary():
            return self._replay(request_key, intent.action, intent.context_ref, intent.input_text)

    def admit_ticket_or_replay(
        self,
        *,
        request_key: str,
        intent: PreparedCommandIntent,
        admit_ticket: Callable[[], _TicketT],
    ) -> Union[Dict[str, Any], AdmittedTicket[_TicketT]]:
        """Step 0 ticket admission before any domain lock or SQL read, with concurrent replay reconciliation."""
        try:
            ticket = admit_ticket()
        except (WorkbenchCommandRejected, BusinessError, ValidationError):
            with _command_storage_boundary():
                with self.tx.transaction(begin_immediate=True):
                    row = self._replay_row(request_key, intent.action, intent.context_ref, intent.input_text)
                if row is not None:
                    return self.repo.public_result(row)
            raise
        return AdmittedTicket(ticket)

    def execute_prepared(
        self,
        *,
        request_key: str,
        intent: PreparedCommandIntent,
        admitted_ticket: AdmittedTicket[_TicketT],
        guard: Callable[[_TicketT], Any],
        mutate: Callable[[Any], WorkbenchCommandOutcome],
    ) -> Dict[str, Any]:
        """Commit an already canonicalized ``PreparedCommandIntent`` after pre-lock replay and ``admit_ticket_or_replay``."""
        if self.conn.in_transaction:
            raise RuntimeError("工作台命令必须拥有最外层事务，不能在调用方未提交的事务中声称已保存。")
        with _command_storage_boundary():
            return self._commit(
                request_key,
                intent.action,
                intent.context_ref,
                intent.input_text,
                partial(guard, admitted_ticket.ticket),
                mutate,
            )

    def execute(
        self,
        *,
        request_key: str,
        action: object,
        context_ref: object,
        normalized_input: Any,
        admit_ticket: Callable[[], _TicketT],
        guard: Callable[[_TicketT], Any],
        mutate: Callable[[Any], WorkbenchCommandOutcome],
    ) -> Dict[str, Any]:
        """Own the outer transaction; replay before checking a now-expired edit token.

        ``admit_ticket`` runs in memory after replay and before ``BEGIN IMMEDIATE``, then passes its
        admitted ticket to ``guard(ticket)`` under the write lock.
        ``mutate`` uses this same connection and existing nested domain transactions.
        It must not perform file/remote actions or commit the connection directly.
        """
        intent = admit_command_intent(action=action, context_ref=context_ref, normalized_input=normalized_input)
        if self.conn.in_transaction:
            raise RuntimeError("工作台命令必须拥有最外层事务，不能在调用方未提交的事务中声称已保存。")
        with _command_storage_boundary():
            result = self._replay(request_key, intent.action, intent.context_ref, intent.input_text)
            if result is not None:
                return result
            admitted = self.admit_ticket_or_replay(
                request_key=request_key, intent=intent, admit_ticket=admit_ticket
            )
            if not isinstance(admitted, AdmittedTicket):
                return admitted
            return self._commit(
                request_key,
                intent.action,
                intent.context_ref,
                intent.input_text,
                partial(guard, admitted.ticket),
                mutate,
            )

    def execute_prefetched(
        self,
        *,
        request_key: str,
        action: object,
        context_ref: object,
        normalized_input: Any,
        admit_ticket: Callable[[], _TicketT],
        prefetch: Callable[[_TicketT], Tuple[_PreparedT, Any]],
        confirm_in_lock: Callable[[_TicketT, bool], None],
        mutate: Callable[[_PreparedT], WorkbenchCommandOutcome],
    ) -> Dict[str, Any]:
        """Own Step 0 replay and ticket admission, then the two-attempt three-phase commit.

        ``prefetch(ticket)`` reads its facts in a short read transaction, takes ``write_stamp`` there and computes
        the write payload with no transaction open, returning ``(prepared, stamp)``; a further read that depends on
        that computation goes through ``read_at_stamp``. Under ``BEGIN IMMEDIATE`` the receipt is looked up again,
        then ``confirm_in_lock(ticket, facts_changed)`` re-checks the ticket; ``mutate(prepared)`` only writes.
        Facts that changed after the first prefetch are prefetched once more outside the lock; changed again, the
        command rejects as stale. Nothing is recomputed under the write lock.
        """
        intent = admit_command_intent(action=action, context_ref=context_ref, normalized_input=normalized_input)
        if self.conn.in_transaction:
            raise RuntimeError("工作台命令必须拥有最外层事务，不能在调用方未提交的事务中声称已保存。")
        with _command_storage_boundary():
            result = self._replay(request_key, intent.action, intent.context_ref, intent.input_text)
            if result is not None:
                return result
            admitted = self.admit_ticket_or_replay(
                request_key=request_key, intent=intent, admit_ticket=admit_ticket
            )
            if not isinstance(admitted, AdmittedTicket):
                return admitted
            return self._run_prefetched_attempts(
                request_key, intent, admitted.ticket, prefetch, confirm_in_lock, mutate
            )

    def execute_prepared_prefetched(
        self,
        *,
        request_key: str,
        intent: PreparedCommandIntent,
        admitted_ticket: AdmittedTicket[_TicketT],
        prefetch: Callable[[_TicketT], Tuple[_PreparedT, Any]],
        confirm_in_lock: Callable[[_TicketT, bool], None],
        mutate: Callable[[_PreparedT], WorkbenchCommandOutcome],
    ) -> Dict[str, Any]:
        """``execute_prefetched`` for a caller that already replayed ``intent`` and admitted its ticket
        (``admit_ticket_or_replay``) before taking its own domain locks."""
        if self.conn.in_transaction:
            raise RuntimeError("工作台命令必须拥有最外层事务，不能在调用方未提交的事务中声称已保存。")
        with _command_storage_boundary():
            return self._run_prefetched_attempts(
                request_key, intent, admitted_ticket.ticket, prefetch, confirm_in_lock, mutate
            )

    def _run_prefetched_attempts(
        self,
        request_key: str,
        intent: PreparedCommandIntent,
        ticket: _TicketT,
        prefetch: Callable[[_TicketT], Tuple[_PreparedT, Any]],
        confirm_in_lock: Callable[[_TicketT, bool], None],
        mutate: Callable[[_PreparedT], WorkbenchCommandOutcome],
    ) -> Dict[str, Any]:
        action, context_ref, input_text = intent.action, intent.context_ref, intent.input_text
        for _attempt in range(2):
            # The second attempt prefetches without holding on to the first attempt's stale payload.
            prefetched: Optional[Tuple[_PreparedT, Any]] = None
            try:
                prefetched = prefetch(ticket)
            except FactsChanged:
                # A read at the stamp (``read_at_stamp``) saw a newer commit. It is settled under the lock like a
                # changed stamp, so a concurrent same-key receipt or a ticket rejection still wins over staleness.
                pass
            except (WorkbenchCommandRejected, BusinessError, ValidationError):
                with self.tx.transaction(begin_immediate=True):
                    row = self._replay_row(request_key, action, context_ref, input_text)
                if row is not None:
                    return self.repo.public_result(row)
                raise
            with self.tx.transaction(begin_immediate=True):
                row = self._replay_row(request_key, action, context_ref, input_text)
                if row is None:
                    if prefetched is not None and write_stamp(self.conn) == prefetched[1]:
                        confirm_in_lock(ticket, False)
                        return self._record(request_key, action, context_ref, input_text, mutate(prefetched[0]))
                    confirm_in_lock(ticket, True)
            if row is not None:
                return self.repo.public_result(row)
        raise FactsChanged()

    def _commit(
        self,
        request_key: str,
        action: str,
        context_ref: str,
        input_text: str,
        guard: Callable[[], Any],
        mutate: Callable[[Any], WorkbenchCommandOutcome],
    ) -> Dict[str, Any]:
        replayed_row = None
        with self.tx.transaction(begin_immediate=True):
            # Another connection may have admitted this intent after the
            # read-only lookup. Keep the second lookup under the write lock.
            replayed_row = self._replay_row(request_key, action, context_ref, input_text)
            if replayed_row is None:
                return self._apply(request_key, action, context_ref, input_text, guard, mutate)
        return self.repo.public_result(replayed_row)

    def _replay_row(self, request_key: str, action: str, context_ref: str, input_text: str) -> Optional[Dict[str, Any]]:
        row = self.repo.get(request_key)
        if not row:
            return None
        self._check_replay(row, action, context_ref, input_text)
        return row

    def _replay(self, request_key: str, action: str, context_ref: str, input_text: str) -> Optional[Dict[str, Any]]:
        row = self._replay_row(request_key, action, context_ref, input_text)
        return None if row is None else self.repo.public_result(row)

    def _check_replay(self, row, action: str, context_ref: str, input_text: str) -> None:
        if (row["action"], row["context_ref"]) != (action, context_ref) or row["input_json"] != input_text:
            raise WorkbenchCommandRejected("request_key_conflict", _DEFAULT_CONFLICT_MESSAGE)

    def _apply(self, request_key, action, context_ref, input_text, guard, mutate):
        return self._record(request_key, action, context_ref, input_text, mutate(guard()))

    def _record(self, request_key, action, context_ref, input_text, outcome: WorkbenchCommandOutcome):
        receipt_ref = uuid.uuid4().hex
        public_result, committed_at_utc = self.repo.insert(
            request_key=request_key, receipt_ref=receipt_ref, action=action,
            context_ref=context_ref, input_json=input_text, outcome=outcome,
        )
        if outcome.after_receipt is not None:
            outcome.after_receipt(receipt_ref, committed_at_utc)
        return public_result
