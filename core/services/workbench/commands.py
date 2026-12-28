"""Atomic SQLite command execution with optional two-attempt prefetched commits."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, Optional, Tuple, TypeVar

from core.errors import BusinessError, ValidationError
from core.infrastructure.operation_logging import OperationLogger
from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.services.workbench.command_prefetch import DomainRevisionStamp, FactsChanged

_NOT_SAVED_MESSAGE = "这次保存结果尚未确认，请重新核对页面状态后再操作；仍不行请联系维护人员。"
_PreparedT = TypeVar("_PreparedT")

#: 全 7 类文件导入确认动作 -> (操作日志模块, 操作日志动作, 表种)；仅 committed 同事务写 1 条 OperationLogs。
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
        self.tx = TransactionManager(conn)

    def execute(
        self,
        *,
        action: str,
        guard: Callable[[], _PreparedT],
        mutate: Callable[[_PreparedT], WorkbenchCommandOutcome],
        receipt_ref: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Own the outer ``BEGIN IMMEDIATE`` transaction, running ``guard()`` and ``mutate(prepared)`` inside it."""
        if self.conn.in_transaction:
            raise RuntimeError("工作台命令必须拥有最外层事务，不能在调用方未提交的事务中声称已保存。")
        with _command_storage_boundary():
            with self.tx.transaction(begin_immediate=True):
                prepared = guard()
                return self._run_mutate_and_record(action, mutate, prepared, receipt_ref=receipt_ref)

    def execute_prefetched(
        self,
        *,
        action: str,
        prefetch: Callable[[], Tuple[_PreparedT, DomainRevisionStamp]],
        confirm_in_lock: Callable[[_PreparedT], None],
        mutate: Callable[[_PreparedT], WorkbenchCommandOutcome],
        receipt_ref: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run up to two unlocked ``prefetch()`` attempts and commit under ``BEGIN IMMEDIATE`` while ``stamp`` holds."""
        if self.conn.in_transaction:
            raise RuntimeError("工作台命令必须拥有最外层事务，不能在调用方未提交的事务中声称已保存。")
        with _command_storage_boundary():
            for _attempt in range(2):
                try:
                    prepared, stamp = prefetch()
                except FactsChanged:
                    continue
                with self.tx.transaction(begin_immediate=True):
                    confirm_in_lock(prepared)
                    if stamp.unchanged(self.conn):
                        return self._run_mutate_and_record(action, mutate, prepared, receipt_ref=receipt_ref)
            raise FactsChanged()

    def _run_mutate_and_record(
        self,
        action: str,
        mutate: Callable[[_PreparedT], WorkbenchCommandOutcome],
        prepared: _PreparedT,
        *,
        receipt_ref: Optional[str],
    ) -> Dict[str, Any]:
        resolved_receipt_ref = uuid.uuid4().hex if receipt_ref is None else receipt_ref
        outcome = mutate(prepared)
        audit = _FILE_IMPORT_AUDIT.get(action)
        if audit is not None and outcome.result == "committed":
            module, audit_action, table_kind = audit
            OperationLogger(self.conn, self.logger).info(
                module=module,
                action=audit_action,
                target_type=table_kind,
                target_id=resolved_receipt_ref,
                detail=_import_audit_detail(table_kind, action, outcome.data),
                raise_on_fail=True,
            )
        return {"ok": True, **outcome.payload(), "receipt_ref": resolved_receipt_ref}
