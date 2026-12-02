"""Ordinary report commands: one outer transaction and one immutable receipt."""

import getpass
import re
from datetime import datetime
from typing import AbstractSet, Any, Callable, Dict, Mapping, Optional, Sequence

from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_execution_input import reject
from core.services.execution.ledger_reader import ExecutionLedgerReadScope
from core.services.workbench.command_prefetch import write_stamp
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.execution_projection import ExecutionContextFactory
from data.repositories.workbench_execution_report_repo import WorkbenchExecutionReportRepository

from .ledger import ExecutionLedgerService
from .production_report_prepare import (
    PreparedReportBatch,
    normalize_items,
    prepare_admitted_report,
    prepare_report_batch,
)
from .production_report_validation import admit_report_target
from .production_report_void import WorkbenchReportVoidService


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

    def prepare_batch_in_scope(
        self,
        ledger_scope: ExecutionLedgerReadScope,
        items,
        *,
        task_operation_refs: Mapping[str, str],
        preloaded_by_number: Dict[str, Any],
        supplement_targets: Sequence[Optional[str]],
        generated_report_nos: AbstractSet[str],
        parsed_times: Dict[str, datetime],
    ) -> PreparedReportBatch:
        normalized = normalize_items(items, parsed_times=parsed_times)
        operation_refs = [task_operation_refs[item["ref"]] for item in normalized]
        before_facts = self.ledger.load(ledger_scope, list(dict.fromkeys(operation_refs)))
        closed_out = self.ledger.closed_out_operation_refs(before_facts)
        return prepare_report_batch(
            self.ledger,
            ledger_scope,
            normalized,
            self._actor(),
            operation_refs=operation_refs,
            before=before_facts,
            closed_out=closed_out,
            parsed_times=parsed_times,
            clock=self.clock,
            preloaded_by_number=preloaded_by_number,
            supplement_targets=supplement_targets,
            generated_report_nos=generated_report_nos,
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
                closed_out = self.ledger.closed_out_operation_refs(before_facts)
                report_no = item["payload"].get("report_no") if action == "create" else None
                by_number = self.ledger.repo.report_headers({report_no}) if report_no else {}
                # ① 404 与 ② 不可逆永久禁令（结案批次禁止新增、已撤销报工禁止补齐/更正/原单号导入）先于事实核票；
                # 重号与随正式计划换版变化的安排检查留在核票之后的 _BatchRows.add，保住旧票复提先返 409 stale_write。
                target = admit_report_target(
                    item, operation_ref, before_facts, by_number, closed_out, supplement_target=None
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
                    clock=self.clock,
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

    def execute_import(self, preview_ref, *, request_key, admit_preview, load_items, admission, read_snapshot):
        """Replay before admitting the retained preview, with the same intent hash.

        ``admit_preview()`` resolves and validates the preview ticket once in Step 0 before prefetch or write lock;
        ``load_items(scope, value)`` consumes that admitted value directly without re-resolving the token registry.
        Facts are reused only while the write stamp is unchanged; permanent refs are assigned during preparation,
        while recording times are stamped at commit.
        """
        self._batch_context(preview_ref)
        intent = {"preview_ref": preview_ref}

        def prefetch(ticket):
            with admission():
                with read_snapshot() as scope:
                    return load_items(scope, ticket.value), write_stamp(self.conn)

        def reload_items(value):
            with read_snapshot() as scope:
                return load_items(scope, value)

        def guard(prefetched, ticket):
            value = ticket.confirm_live()
            return prefetched.current(lambda: reload_items(value))

        return self.commands.execute_prefetched(
            request_key=request_key,
            action="execution.import_confirm",
            context_ref=preview_ref,
            normalized_input=intent,
            admit_ticket=admit_preview,
            prefetch=prefetch,
            guard=guard,
            mutate=self._mutate(request_key),
        )

    def _append(self, prepared: PreparedReportBatch, request_key):
        prepared.materialize(self.clock())
        repo = WorkbenchExecutionReportRepository(self.conn)
        # 没填单号的新报工（首条修订）到提交时才分配单号；同一批里它后续的修订沿用同一个单号。
        pending_refs = [row["report_ref"] for row in prepared.appended if row["sequence"] == 1 and row["allocate_number"]]
        allocated = dict(zip(pending_refs, repo.allocate_numbers(len(pending_refs))))
        for row in prepared.appended:
            if row["report_ref"] in allocated:
                row["report_no"] = allocated[row["report_ref"]]
        repo.append_many(prepared.appended, request_key=request_key)
        for row in prepared.rows:
            if row["report_ref"] in allocated:
                row["report_no"] = allocated[row["report_ref"]]

    def _mutate(self, request_key):
        def mutate(prepared: PreparedReportBatch):
            # 全部行都与已存报工相同（如导出原表重传）时不分配单号、不写报工，也不归约执行状态。
            if prepared.appended:
                self._append(prepared, request_key)
            # 每行恰有一条结果：没变的记 unchanged，其余各对应一条要写入的修订。
            return WorkbenchCommandOutcome("committed" if prepared.appended else "unchanged",
                {"rows": prepared.rows, "summary": {"total": len(prepared.rows), "changed": len(prepared.appended),
                 "unchanged": len(prepared.rows) - len(prepared.appended)},
                 "operation_refs": prepared.operation_refs})

        return mutate
