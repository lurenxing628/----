"""Ordinary report commands: one outer transaction and one immutable receipt.

A report form is prepared inside its write transaction; a report file is read inside a short read transaction and
prepared after it (``read_file_batch`` then ``prepare_file_batch``), its write transaction only writing it."""

import getpass
import re
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import AbstractSet, Any, Callable, ContextManager, Dict, FrozenSet, List, Mapping, Optional, Sequence

from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_execution import ExecutionProjection
from core.models.workbench_execution_input import reject
from core.services.execution.ledger_reader import ExecutionLedgerReadScope
from core.services.workbench.command_prefetch import read_at_stamp
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.execution_projection import ExecutionContextFactory

from .ledger import ExecutionLedgerService
from .production_report_commit import commit_prepared_reports
from .production_report_dependencies import ReportDependencies
from .production_report_prepare import (
    PreparedReportBatch,
    ReportBatchReads,
    normalize_items,
    prepare_admitted_report,
    prepare_report_batch,
    read_report_batch,
)
from .production_report_resources import ReportResourceValidator
from .production_report_validation import admit_report_target, read_now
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
    preloaded_by_number: Dict[str, Any]
    supplement_targets: Sequence[Optional[str]]
    generated_report_nos: AbstractSet[str]
    parsed_times: Dict[str, datetime]
    before_projections: Mapping[str, ExecutionProjection]
    evaluated_at: datetime


class WorkbenchProductionReportService:
    def __init__(self, conn, *, clock: Callable[[], datetime], actor_provider=None):
        self.conn = conn
        self.clock = clock
        self.ledger = ExecutionLedgerService(conn)
        self.actor_provider = actor_provider or getpass.getuser
        self.commands = WorkbenchCommandService(conn)

    def _actor(self) -> str:
        actor = self.actor_provider()
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError("Local application operator must be supplied by the server.")
        return actor

    def preview_void(self, ref, payload, *, now, context_factory: ExecutionContextFactory):
        """Read-only withdrawal preview at ``now``, the request's one clock reading; only this preview signs a write
        context, with ``context_factory``."""
        return self._void_service().preview(ref, payload, now=now, context_factory=context_factory)

    def _void_service(self):
        return WorkbenchReportVoidService(self.ledger, self.commands, self.actor_provider, self.clock)

    def read_file_batch(
        self,
        ledger_scope: ExecutionLedgerReadScope,
        items,
        *,
        task_operation_refs: Mapping[str, str],
        preloaded_by_number: Dict[str, Any],
        supplement_targets: Sequence[Optional[str]],
        generated_report_nos: AbstractSet[str],
        parsed_times: Dict[str, datetime],
        before_projections: Mapping[str, ExecutionProjection],
    ) -> ReadReportFileBatch:
        """Inside ``ledger_scope``'s read snapshot: normalize report-file ``items`` (whose refs are tasks of
        ``task_operation_refs``) and read their operations' facts, which of them closed out, and everything checking
        them reads (``read_report_batch``); the clock is read there too, once the snapshot is pinned."""
        normalized = normalize_items(items, parsed_times=parsed_times)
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
            preloaded_by_number,
            supplement_targets,
            generated_report_nos,
            parsed_times,
            before_projections,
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
            self._actor(),
            operation_refs=read.operation_refs,
            before=read.before,
            closed_out=read.closed_out,
            parsed_times=read.parsed_times,
            now=read.evaluated_at,
            preloaded_by_number=read.preloaded_by_number,
            supplement_targets=read.supplement_targets,
            generated_report_nos=read.generated_report_nos,
            from_file=True,
            resources=read.reads.resources,
            dependencies=read.reads.dependencies,
            read_later=partial(read_at_stamp, read.ledger_scope.conn, read.reads.stamp),
            before_projections=read.before_projections,
            collect_preview_deltas=collect_preview_deltas,
        )

    def prepare_loaded_batch(
        self,
        ledger_scope: ExecutionLedgerReadScope,
        items: List[Dict[str, Any]],
        *,
        operation_refs: Sequence[str],
        before: Dict[str, Any],
        parsed_times: Dict[str, datetime],
        dependencies: Optional[ReportDependencies],
        now: datetime,
    ) -> PreparedReportBatch:
        """Prepare an outsourcing arrival's new completion reports ``items`` inside ``ledger_scope``'s read snapshot
        on facts the caller already loaded, without loading them again; what the check needs besides is read on first
        use. Their operations are external: they name no machine or operator to preload and check.

        ``items`` passed ``normalize_items`` (with ``parsed_times``) and ``operation_refs`` aligns with them row by row.
        ``before`` is ``self.ledger.load`` of those operations in ``ledger_scope``, with history; a caller may snapshot
        it for its write ticket before preparing. ``dependencies`` hands over the routes the caller already read, if any.
        ``now`` is the arrival's own judgment time, the one clock reading its preview or confirmation took."""
        return prepare_report_batch(
            self.ledger,
            ledger_scope,
            items,
            self._actor(),
            operation_refs=operation_refs,
            before=before,
            closed_out=self.ledger.closed_out_operation_refs(ledger_scope, before),
            parsed_times=parsed_times,
            now=now,
            preloaded_by_number={},
            supplement_targets=[None] * len(items),
            generated_report_nos=frozenset(),
            from_file=False,
            resources=ReportResourceValidator(self.conn),
            dependencies=dependencies,
            read_later=read_now,
        )

    def execute(self, action, ref, payload, *, request_key, admit_context):
        if action == "report_void":
            return self._void_service().execute(ref, payload, request_key=request_key, admit_context=admit_context)
        parsed_times = {}
        items = normalize_items([{"action": action, "ref": ref, "payload": payload}], parsed_times=parsed_times)

        def guard(ticket):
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
                report_no = item["payload"].get("report_no") if action == "create" else None
                by_number = self.ledger.repo.report_headers({report_no}) if report_no else {}
                # ① 404 与 ② 不可逆永久禁令（结案批次禁止新增、已撤销报工禁止补齐/更正/原单号导入）先于事实核票；
                # 重号与随正式计划换版变化的安排检查留在核票之后的 _BatchRows.add，保住旧票复提先返 409 stale_write。
                target = admit_report_target(
                    item, operation_ref, before_facts, by_number, closed_out, supplement_target=None, from_file=False
                )
                ticket.confirm(self.ledger.fact_snapshot(before_facts, operation_ref))
                return prepare_admitted_report(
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

        return self.commands.execute(
            request_key=request_key,
            action="execution." + action,
            context_ref=ref,
            normalized_input=items,
            admit_ticket=lambda: admit_context(ref, action),
            guard=guard,
            mutate=self._mutate(request_key),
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
        admit_preview,
        read_items: Callable[[Any, Any], ReadReportFileBatch],
        prepare_items: Callable[[ReadReportFileBatch], PreparedReportBatch],
        admission: Callable[[], ContextManager],
        read_snapshot: Callable[[], ContextManager],
    ):
        """Replay before admitting the retained preview, with the same intent hash.

        ``admit_preview()`` resolves and validates the preview ticket once in Step 0 before prefetch or write lock.
        Inside the read slot ``admission()``, ``read_items(scope, value)`` reads the file's rows in one read snapshot
        (``read_snapshot()``) from that admitted value without re-resolving the token registry, and
        ``prepare_items(read)`` prepares them after it; the write lock re-checks only that the ticket is live and
        commits while the database is unchanged since the read. Permanent refs are assigned during preparation, while
        recording times are stamped at commit.
        """
        self._batch_context(preview_ref)
        intent = {"preview_ref": preview_ref}

        def prefetch(ticket):
            with admission():
                with read_snapshot() as scope:
                    read = read_items(scope, ticket.value)
                return prepare_items(read), read.reads.stamp

        return self.commands.execute_prefetched(
            request_key=request_key,
            action="execution.import_confirm",
            context_ref=preview_ref,
            normalized_input=intent,
            admit_ticket=admit_preview,
            prefetch=prefetch,
            confirm_in_lock=lambda ticket, _facts_changed: ticket.confirm_live(),
            mutate=self._mutate(request_key),
        )

    def _mutate(self, request_key):
        def mutate(prepared: PreparedReportBatch):
            # 全部行都与已存报工相同（如导出原表重传）时不分配单号、不写报工，也不归约执行状态。
            result = commit_prepared_reports(self.conn, prepared, request_key=request_key, now=self.clock())
            return WorkbenchCommandOutcome("committed" if prepared.appended else "unchanged", result)

        return mutate
