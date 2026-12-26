"""Atomic SQLite intent handling. Callers provide normalized input and domain actions."""

from __future__ import annotations

import threading
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from typing import Any, Callable, Dict, Generic, Iterator, Optional, Set, Tuple, TypeVar, Union

from core.errors import BusinessError, ValidationError
from core.infrastructure.operation_logging import OperationLogger
from core.infrastructure.transaction import TransactionManager
from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.services.workbench.command_prefetch import DomainRevisionStamp, FactsChanged
from data.repositories.workbench_command_repo import WorkbenchCommandRepository

_IN_FLIGHT_COMMIT_CONDITION = threading.Condition()
_IN_FLIGHT_COMMIT_KEYS: Set[str] = set()
_CURRENT_COMMAND_RECEIPT_REF: ContextVar[Optional[str]] = ContextVar("_CURRENT_COMMAND_RECEIPT_REF", default=None)


def current_command_receipt_ref() -> str:
    """读取当前正在执行 ``mutate`` 的工作台命令预生成的 32 位回执编号。"""
    receipt_ref = _CURRENT_COMMAND_RECEIPT_REF.get()
    if receipt_ref is None:
        raise RuntimeError("当前不在工作台命令写入事务中，无法读取预生成的命令回执编号。")
    return receipt_ref


@contextmanager
def _in_flight_request_key(request_key: str) -> Iterator[None]:
    """仅围绕最终写事务登记同键在途提交并唤醒等待者；预取阶段绝不持有，SQLite 事务外等待。"""
    with _IN_FLIGHT_COMMIT_CONDITION:
        while request_key in _IN_FLIGHT_COMMIT_KEYS:
            _IN_FLIGHT_COMMIT_CONDITION.wait()
        _IN_FLIGHT_COMMIT_KEYS.add(request_key)
    try:
        yield
    finally:
        with _IN_FLIGHT_COMMIT_CONDITION:
            _IN_FLIGHT_COMMIT_KEYS.remove(request_key)
            _IN_FLIGHT_COMMIT_CONDITION.notify_all()


_DEFAULT_CONFLICT_MESSAGE = "这个操作编号对应的内容和上次提交的不一样，请先核对上次的结果。"
_NOT_SAVED_MESSAGE = "这次保存结果尚未确认，请直接重试核对上次结果；仍不行请联系维护人员。"
_TicketT = TypeVar("_TicketT")
_PreparedT = TypeVar("_PreparedT")
#: 全 7 类文件导入确认动作 -> (操作日志模块, 操作日志动作, 表种)；仅首次 committed 同事务写 1 条 OperationLogs。
_FILE_IMPORT_AUDIT: Dict[str, Tuple[str, str, str]] = {
    "process_route_import.confirm": ("process", "import_route", "route"),
    "process_hours_import.confirm": ("process", "import_hours", "hours"),
    "material.import": ("material", "import_material", "material"),
    "op_type.import": ("resource", "import_op_type", "op_type"),
    "machine.import": ("equipment", "import_machine", "machine"),
    "operator.import": ("personnel", "import_operator", "operator"),
    "supplier.import": ("resource", "import_supplier", "supplier"),
    "batch.import_confirm": ("batch", "import_batch", "batch"),
    "operator_machine.import": ("personnel", "import_operator_machine", "operator_machine"),
    "work_calendar.import": ("calendar", "import_work_calendar", "work_calendar"),
    "operator_calendar.import": ("calendar", "import_operator_calendar", "operator_calendar"),
}


def _import_audit_detail(table_kind: str, action: str, data: Dict[str, Any]) -> Dict[str, Any]:
    detail: Dict[str, Any] = {"table_kind": table_kind, "command_action": action}
    if table_kind == "batch":
        entries = data["items"]
        detail["deleted_count"] = data["deleted_count"]
        detail["mode"] = data["mode"]
    else:
        entries = data["rows"]
        detail["summary"] = data["summary"]
    detail["total_rows"] = len(entries)
    detail["changed_rows"] = sum(1 for row in entries if row["result"] == "committed")
    return detail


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
        self.logger = logger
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
        """Step 0 ticket admission before any domain lock or SQL read, with read-only concurrent replay reconciliation."""
        try:
            ticket = admit_ticket()
        except (WorkbenchCommandRejected, BusinessError, ValidationError):
            with _command_storage_boundary():
                replayed = self._replay_after_rejection(
                    request_key, intent.action, intent.context_ref, intent.input_text
                )
                if replayed is not None:
                    return replayed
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
            admitted = self.admit_ticket_or_replay(request_key=request_key, intent=intent, admit_ticket=admit_ticket)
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
        prefetch: Callable[[_TicketT], Tuple[_PreparedT, DomainRevisionStamp]],
        confirm_in_lock: Callable[[_TicketT], None],
        mutate: Callable[[_PreparedT], WorkbenchCommandOutcome],
    ) -> Dict[str, Any]:
        """Own Step 0 replay and ticket admission, then the two-attempt three-phase commit.

        ``prefetch(ticket)`` reads its facts in a short read transaction, takes a ``DomainRevisionStamp`` there and
        computes the write payload with no transaction open, returning ``(prepared, stamp)``; a further read that
        depends on that computation goes through ``read_at_stamp``. Under ``BEGIN IMMEDIATE`` the receipt is looked up
        again, then ``confirm_in_lock(ticket)`` re-checks the ticket and domain permanent guards; ``mutate(prepared)``
        only writes while ``stamp.unchanged(conn)``. Facts that changed after the first prefetch are prefetched once
        more outside the lock; changed again, the command rejects as stale. Nothing is recomputed under the write lock.
        """
        intent = admit_command_intent(action=action, context_ref=context_ref, normalized_input=normalized_input)
        if self.conn.in_transaction:
            raise RuntimeError("工作台命令必须拥有最外层事务，不能在调用方未提交的事务中声称已保存。")
        with _command_storage_boundary():
            result = self._replay(request_key, intent.action, intent.context_ref, intent.input_text)
            if result is not None:
                return result
            admitted = self.admit_ticket_or_replay(request_key=request_key, intent=intent, admit_ticket=admit_ticket)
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
        prefetch: Callable[[_TicketT], Tuple[_PreparedT, DomainRevisionStamp]],
        confirm_in_lock: Callable[[_TicketT], None],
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
        prefetch: Callable[[_TicketT], Tuple[_PreparedT, DomainRevisionStamp]],
        confirm_in_lock: Callable[[_TicketT], None],
        mutate: Callable[[_PreparedT], WorkbenchCommandOutcome],
    ) -> Dict[str, Any]:
        action, context_ref, input_text = intent.action, intent.context_ref, intent.input_text
        for _attempt in range(2):
            # The second attempt prefetches without holding on to the first attempt's stale payload.
            prefetched: Optional[Tuple[_PreparedT, DomainRevisionStamp]] = None
            try:
                prefetched = prefetch(ticket)
            except FactsChanged:
                # A read at the stamp (``read_at_stamp``) saw a newer commit. It is settled under the lock like a
                # changed stamp, so a concurrent same-key receipt or a ticket rejection still wins over staleness.
                pass
            except (WorkbenchCommandRejected, BusinessError, ValidationError):
                replayed = self._replay_after_rejection(request_key, action, context_ref, input_text)
                if replayed is not None:
                    return replayed
                raise
            with _in_flight_request_key(request_key):
                with self.tx.transaction(begin_immediate=True):
                    row = self._replay_row(request_key, action, context_ref, input_text)
                    if row is None:
                        confirm_in_lock(ticket)
                        if prefetched is not None and prefetched[1].unchanged(self.conn):
                            return self._run_mutate_and_record(
                                request_key, action, context_ref, input_text, mutate, prefetched[0]
                            )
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
        with _in_flight_request_key(request_key):
            with self.tx.transaction(begin_immediate=True):
                # Another connection may have admitted this intent after the
                # read-only lookup. Keep the second lookup under the write lock.
                replayed_row = self._replay_row(request_key, action, context_ref, input_text)
                if replayed_row is None:
                    return self._run_mutate_and_record(request_key, action, context_ref, input_text, mutate, guard())
        return self.repo.public_result(replayed_row)

    def _replay_after_rejection(
        self, request_key: str, action: str, context_ref: str, input_text: str
    ) -> Optional[Dict[str, Any]]:
        if self.conn.in_transaction:
            raise RuntimeError("只读回执重放等待同键提交前不能持有未关闭的 SQLite 事务。")
        with _IN_FLIGHT_COMMIT_CONDITION:
            while request_key in _IN_FLIGHT_COMMIT_KEYS:
                _IN_FLIGHT_COMMIT_CONDITION.wait()
        return self._replay(request_key, action, context_ref, input_text)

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

    def _run_mutate_and_record(
        self,
        request_key: str,
        action: str,
        context_ref: str,
        input_text: str,
        mutate: Callable[[Any], WorkbenchCommandOutcome],
        prepared: Any,
    ) -> Dict[str, Any]:
        receipt_ref = uuid.uuid4().hex
        token = _CURRENT_COMMAND_RECEIPT_REF.set(receipt_ref)
        try:
            outcome = mutate(prepared)
        finally:
            _CURRENT_COMMAND_RECEIPT_REF.reset(token)
        return self._record(request_key, action, context_ref, input_text, outcome, receipt_ref=receipt_ref)

    def _record(
        self,
        request_key,
        action,
        context_ref,
        input_text,
        outcome: WorkbenchCommandOutcome,
        *,
        receipt_ref: str,
    ):
        public_result, committed_at_utc = self.repo.insert(
            request_key=request_key,
            receipt_ref=receipt_ref,
            action=action,
            context_ref=context_ref,
            input_json=input_text,
            outcome=outcome,
        )
        audit = _FILE_IMPORT_AUDIT.get(action)
        if audit is not None and outcome.result == "committed":
            module, audit_action, table_kind = audit
            OperationLogger(self.conn, self.logger).info(
                module=module,
                action=audit_action,
                target_type=table_kind,
                target_id=receipt_ref,
                detail=_import_audit_detail(table_kind, action, outcome.data),
                raise_on_fail=True,
            )
        if outcome.after_receipt is not None:
            outcome.after_receipt(receipt_ref, committed_at_utc)
        return public_result
