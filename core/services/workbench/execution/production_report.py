"""Ordinary report commands: one outer transaction and explicit receipt refs.

A report form is prepared inside its write transaction; a report file is read inside a short read transaction and
prepared after it (``read_file_batch`` then ``prepare_file_batch``), its write transaction only writing it."""

import getpass
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any, Callable, ContextManager, Dict, FrozenSet, List, Mapping, Optional, Sequence

from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_execution_input import admit_create_command_input, reject, require_local_operator
from core.services.execution.ledger_reader import ExecutionLedgerReadScope, project_loaded_operation
from core.services.workbench.command_prefetch import read_at_stamp
from core.services.workbench.commands import WorkbenchCommandService

from .ledger import ExecutionLedgerService
from .production_report_commit import commit_prepared_reports
from .production_report_dependencies import ReportDependencies
from .production_report_prepare import (
    PreparedReportBatch,
    ReportBatchReads,
    normalize_items,
    prepare_admitted_report,
    prepare_outsourcing_batch,
    prepare_report_batch,
    read_report_batch,
)
from .production_report_validation import admit_report_target
from .production_report_void import WorkbenchReportVoidService


@dataclass(frozen=True)
class ReadReportFileBatch:
    """Report-file rows with every fact preparing them reads, read inside one ledger read snapshot
    (``WorkbenchProductionReportService.read_file_batch``); ``prepare_file_batch`` prepares them after it closes.
    ``evaluated_at`` is the clock reading taken inside that snapshot, after its first read: the rows are checked at
    it, while their recording time is stamped at commit."""

    ledger_scope: ExecutionLedgerReadScope
    items: List[Dict[str, Any]]
    operation_refs: List[str]
    before: Dict[str, Any]
    closed_out: FrozenSet[str]
    reads: ReportBatchReads
    supplement_targets: Sequence[Optional[str]]
    parsed_times: Dict[str, datetime]
    evaluated_at: datetime


class WorkbenchProductionReportService:
    def __init__(self, conn, *, clock: Callable[[], datetime], actor_provider=None):
        self.conn = conn
        self.clock = clock
        self.ledger = ExecutionLedgerService(conn)
        self.actor_provider = actor_provider or getpass.getuser
        self.commands = WorkbenchCommandService(conn)

    def _actor(self) -> str:
        return require_local_operator(self.actor_provider)

    def preview_void(self, ref, payload, *, now, preview_retainer):
        """Read-only withdrawal preview at ``now``, the request's one clock reading."""
        return self._void_service().preview(ref, payload, now=now, preview_retainer=preview_retainer)

    def _void_service(self):
        return WorkbenchReportVoidService(self.ledger, self.commands, self.actor_provider, self.clock)

    def read_file_batch(
        self,
        ledger_scope: ExecutionLedgerReadScope,
        items: List[Dict[str, Any]],
        *,
        task_operation_refs: Mapping[str, str],
        supplement_targets: Sequence[Optional[str]],
        parsed_times: Dict[str, datetime],
    ) -> ReadReportFileBatch:
        """Inside ``ledger_scope``'s read snapshot: normalize report-file ``items`` (whose refs are tasks of
        ``task_operation_refs``) and read their operations' facts, which of them closed out, and everything checking
        them reads (``read_report_batch``); the clock is read there too, once the snapshot is pinned."""
        normalized = normalize_items(items, parsed_times=parsed_times, from_file=True)
        operation_refs = [task_operation_refs[item["ref"]] for item in normalized]
        before = self.ledger.load(ledger_scope, list(dict.fromkeys(operation_refs)))
        evaluated_at = self.clock()
        closed_out = self.ledger.closed_out_operation_refs(ledger_scope, before)
        reads = read_report_batch(
            ledger_scope,
            normalized,
            operation_refs=operation_refs,
            before=before,
            closed_out=closed_out,
            supplement_targets=supplement_targets,
        )
        return ReadReportFileBatch(
            ledger_scope,
            normalized,
            operation_refs,
            before,
            closed_out,
            reads,
            supplement_targets,
            parsed_times,
            evaluated_at,
        )

    def prepare_file_batch(
        self, read: ReadReportFileBatch, *, collect_preview_deltas: bool = False
    ) -> PreparedReportBatch:
        """Prepare report-file rows ``read_file_batch`` read, after its read snapshot closed, at its ``evaluated_at``."""
        return prepare_report_batch(
            self.ledger,
            read.ledger_scope,
            read.items,
            "" if collect_preview_deltas else self._actor(),
            operation_refs=read.operation_refs,
            before=read.before,
            closed_out=read.closed_out,
            parsed_times=read.parsed_times,
            now=read.evaluated_at,
            supplement_targets=read.supplement_targets,
            resources=read.reads.resources,
            dependencies=read.reads.dependencies,
            read_later=partial(read_at_stamp, read.ledger_scope.conn, read.reads.stamp),
            collect_preview_deltas=collect_preview_deltas,
        )

    def prepare_outsourcing_arrival_reports(
        self,
        ledger_scope: ExecutionLedgerReadScope,
        *,
        operation_refs: Sequence[str],
        actual_start: str,
        actual_end: str,
        completed_quantity: int,
        declared_operator: str,
        actor: str,
        before: Dict[str, Any],
        parsed_times: Dict[str, datetime],
        dependencies: Optional[ReportDependencies],
        now: datetime,
    ) -> PreparedReportBatch:
        """Prepare an outsourcing arrival's completion reports directly from typed scalars inside ``ledger_scope``'s
        read snapshot on facts the caller already loaded, without re-normalizing sparse items or synthesizing task
        refs. ``actor`` is ``""`` for read-only preview and the validated local operator for confirmation."""
        return prepare_outsourcing_batch(
            self.ledger,
            ledger_scope,
            operation_refs=operation_refs,
            actual_start=actual_start,
            actual_end=actual_end,
            completed_quantity=completed_quantity,
            declared_operator=declared_operator,
            actor=actor,
            before=before,
            closed_out=self.ledger.closed_out_operation_refs(ledger_scope, before),
            parsed_times=parsed_times,
            dependencies=dependencies,
            now=now,
        )

    def execute(self, action, ref, payload, *, request_key, preview_admitter=None):
        if action == "report_void":
            if (
                preview_admitter is None
                or type(payload) is not dict
                or set(payload) != {"preview_ref"}
                or type(payload["preview_ref"]) is not str
            ):
                reject("只能确认刚才查看过影响的那次撤销，请重新查看撤销影响。", status=400)
            return self._void_service().execute(
                ref,
                payload["preview_ref"],
                request_key=request_key,
                preview_admitter=preview_admitter,
            )
        baseline = None
        report_payload = payload
        if action == "create":
            baseline, report_payload = admit_create_command_input(ref, payload)
        parsed_times = {}
        items = normalize_items([{"action": action, "ref": ref, "payload": report_payload}], parsed_times=parsed_times)
        receipt_ref = uuid.uuid4().hex

        def guard():
            item = items[0]
            with self.ledger.read_snapshot() as ledger_scope:
                if action == "create":
                    task_headers = self.ledger.repo.task_headers({item["ref"]})
                    task_row = task_headers.get(item["ref"])
                    operation_ref = None if task_row is None else task_row["operation_ref"]
                else:
                    report_row = self.ledger.repo.report_header(report_ref=item["ref"])
                    operation_ref = None if report_row is None else report_row["operation_ref"]
                if operation_ref is None:
                    raise WorkbenchCommandRejected(
                        "entity_not_found",
                        "这道工序的安排或原报工记录不存在。请刷新后重新选择。",
                        404,
                        row_number=1,
                    )
                before_facts = self.ledger.load(ledger_scope, [operation_ref])
                closed_out = self.ledger.closed_out_operation_refs(ledger_scope, before_facts)
                # ① 404 与 ② 不可逆永久禁令（结案批次禁止新增、已撤销报工禁止补齐/更正）先于 5 标量实绩摘要核对。
                target = admit_report_target(
                    item, operation_ref, before_facts, closed_out, supplement_target=None, from_file=False
                )
                if baseline is not None:
                    if (
                        baseline.report_ref is not None
                        and self.ledger.repo.report_header(report_ref=baseline.report_ref) is not None
                    ):
                        raise WorkbenchCommandRejected(
                            "request_key_conflict",
                            "这条报工已经提交，请刷新页面核对最新记录。",
                            409,
                            row_number=1,
                        )
                    before_proj = project_loaded_operation(before_facts, operation_ref)
                    actual_pause_ref = None if before_proj.open_pause is None else before_proj.open_pause.pause_ref
                    if (
                        before_proj.current_task_ref != baseline.task_ref
                        or before_proj.execution_state != baseline.execution_state
                        or len(before_proj.reports) != baseline.active_report_count
                        or before_proj.known_completed_quantity != baseline.known_completed_quantity
                        or before_proj.unknown_record_count != baseline.unknown_quantity_count
                        or actual_pause_ref != baseline.open_pause_ref
                    ):
                        raise WorkbenchCommandRejected(
                            "stale_write",
                            "这道工序的报工实绩或暂停状态已变化，请刷新页面核对后再报工。",
                            409,
                            row_number=1,
                        )
                prepared = prepare_admitted_report(
                    self.ledger,
                    ledger_scope,
                    item,
                    self._actor(),
                    operation_ref=operation_ref,
                    target=target,
                    before=before_facts,
                    closed_out=closed_out,
                    parsed_times=parsed_times,
                    now=self.clock(),
                )
                if baseline is not None and baseline.report_ref is not None and prepared.appended:
                    prepared.appended[0]["report_ref"] = baseline.report_ref
                    prepared.rows[0]["report_ref"] = baseline.report_ref
                return prepared

        return self.commands.execute(
            action="execution." + action,
            guard=guard,
            mutate=self._mutate(request_key, receipt_ref),
            receipt_ref=receipt_ref,
        )

    @staticmethod
    def _batch_context(ref):
        if not isinstance(ref, str) or re.fullmatch(r"[A-Za-z0-9_-]{32,48}", ref) is None:
            reject("本页数据已过期，请刷新后重试。", status=400)

    def execute_import(
        self,
        preview_ref,
        *,
        request_key,
        retained,
        confirm_live: Callable[[], Any],
        read_items: Callable[[Any, Any], ReadReportFileBatch],
        prepare_items: Callable[[ReadReportFileBatch], PreparedReportBatch],
        admission: Callable[[], ContextManager],
        read_snapshot: Callable[[], ContextManager],
    ):
        """Confirm a retained file import preview under ``execute_prefetched``.

        Inside the read slot ``admission()``, ``read_items(scope, retained)`` reads the file's rows in one read
        snapshot (``read_snapshot()``), and ``prepare_items(read)`` prepares them after it; the write lock re-checks
        ``confirm_live()`` and commits while the database is unchanged since the read."""
        self._batch_context(preview_ref)
        receipt_ref = uuid.uuid4().hex

        def prefetch():
            with admission():
                with read_snapshot() as scope:
                    read = read_items(scope, retained)
                return prepare_items(read), read.reads.stamp

        def confirm_in_lock(_prepared):
            confirm_live()

        return self.commands.execute_prefetched(
            action="execution.import_confirm",
            prefetch=prefetch,
            confirm_in_lock=confirm_in_lock,
            mutate=self._mutate(request_key, receipt_ref),
            receipt_ref=receipt_ref,
        )

    def _mutate(self, request_key, receipt_ref):
        def mutate(prepared: PreparedReportBatch):
            # 全部行都与已存报工相同（如导出原表重传）时不分配单号、不写报工，也不归约执行状态。
            result = commit_prepared_reports(
                self.conn,
                prepared,
                request_key=request_key,
                receipt_ref=receipt_ref,
                now=self.clock(),
            )
            return WorkbenchCommandOutcome("committed" if prepared.appended else "unchanged", result)

        return mutate
