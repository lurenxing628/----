"""Preview and confirm exact shipment intent using the shared receipt transaction.

An arrival that reports its pieces as completed prepares one completion report per member in the same ledger read and
writes them in the same transaction, under the same request key, through the shared report commit. Members share one
period, so this is open to one operation or the members of one merged outsourcing cycle only."""

import getpass
from datetime import datetime
from typing import Callable, cast

from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_outsourcing import reject
from core.models.workbench_outsourcing_input import normalize_input, receipt_record, receipt_times
from core.services.workbench.commands import WorkbenchCommandService, current_command_receipt_ref
from core.services.workbench.execution.production_report import WorkbenchProductionReportService
from core.services.workbench.execution.production_report_commit import commit_prepared_reports
from core.services.workbench.execution.production_report_dependencies import ReportDependencies
from core.services.workbench.execution.production_report_prepare import normalize_items

from .projection import values
from .service import WorkbenchOutsourcingService


def _task_ref(facts, operation_ref):
    """成员在当前正式计划里在用安排的编号；没有在用安排时交工序编号，由报工准备按未排产或已结案原样拒绝。"""
    current = facts["current_tasks"]
    return current[operation_ref]["task_ref"] if operation_ref in current else operation_ref


def _require_one_period(ledger_scope, execution, members):
    """同步报工给每个成员记同一段起止，只有一道工序或全部成员在工艺上同属一个合并外协周期时才成立；
    同周期的判定与报工核对共用同一个 ReportDependencies 实例，不重复加载同批工艺与合并段。"""
    if len(members) <= 1:
        return None
    dependencies = ReportDependencies(ledger_scope, {})
    dependencies.preload_batches(execution["operations"][op]["batch_id"] for op in members)
    if not set(members[1:]) <= set(dependencies.cycle_peers(execution["operations"][members[0]])):
        reject(
            "这几道工序在工艺上有先后，不能共用同一段时间，不能同步生成完工报工。"
            "请取消勾选只登记物流，再到「现场记录」按实际情况分别补报。",
            "constraint_conflict",
            409,
            fields=("sync_production_report",),
        )
    return dependencies


class WorkbenchOutsourcingCommandService:
    def __init__(self, conn, *, clock: Callable[[], datetime], actor_provider=None, context_factory):
        self.conn = conn
        self.reader = WorkbenchOutsourcingService(conn)
        self.clock = clock
        self.commands = WorkbenchCommandService(conn)
        self.actor_provider = actor_provider or getpass.getuser
        self.context_factory = context_factory
        self.reports = WorkbenchProductionReportService(conn, clock=clock, actor_provider=self.actor_provider)

    def now(self):
        return self.clock().replace(microsecond=0)

    def _prepare(self, payload, *, parsed_times, now: datetime, ticket=None, times=None):
        """Load the receipt's facts (and, for a synced arrival, its members' ledger facts in the same read), confirm
        them with ``ticket``, then check the rules and prepare the record and its reports. ``times`` are a new
        registration's time checks, already done before the lock."""
        creating = "target" in payload
        if creating:
            header, previous, target = None, None, payload["target"]
        else:
            header, previous = self.reader.admitted_receipt(payload["outsourcing_ref"])
            target = header["target"]
        sources = self.reader.sources.capture([target], include_routes=creating, include_memberships=creating)
        source = sources.load_facts(target)
        memberships = sources.memberships(target["operation_refs"]) if creating else None
        synced = "arrival_quantity" in payload and payload["sync_production_report"]
        with self.reports.ledger.read_snapshot() as ledger_scope:
            execution = self.reports.ledger.load(ledger_scope, target["operation_refs"]) if synced else None
            snapshot = {
                "input": payload,
                "source": source["scoped"],
                "memberships": memberships,
                "header": header,
                "latest_fact_ref": None if previous is None else previous["fact_ref"],
            }
            if synced:
                snapshot["execution"] = {
                    op: self.reports.ledger.fact_snapshot(execution, op) for op in target["operation_refs"]
                }
            if ticket is not None:
                ticket.confirm(snapshot)
            sources.validate_target_rules(target, source["supplier"], source["operations"], new_registration=creating)
            if creating and memberships:
                reject(
                    "这些工序已经有外协登记了；请打开原来的登记修改，不要重复登记或换组。",
                    "constraint_conflict",
                    409,
                )
            before = None if previous is None else values(previous)
            if times is None:
                earliest_arrival = (
                    self.reader.repo.earliest_arrival_at(payload["outsourcing_ref"])
                    if before is not None
                    and "sent" in payload
                    and payload["sent"] != before["sent"]
                    and before["returned_quantity"] > 0
                    and payload.get("returned_quantity") != 0
                    else None
                )
                times = receipt_times(
                    before,
                    payload,
                    now,
                    parsed_times=parsed_times,
                    earliest_arrival_at=earliest_arrival,
                )
            record = receipt_record(before, payload, target_quantity=source["target_quantity"])
            reports = None
            if synced:
                dependencies = _require_one_period(ledger_scope, execution, target["operation_refs"])
                reports = self._prepare_reports(
                    ledger_scope, execution, target, record, payload, parsed_times, dependencies=dependencies, now=now
                )
        return {
            "ref": None if creating else payload["outsourcing_ref"],
            "target": target,
            "source": source,
            "previous": previous,
            "before": before,
            "record": record,
            "times": times,
            "reports": reports,
            "input": payload,
            "snapshot": snapshot,
            "subject": target["batch_ref"] if creating else payload["outsourcing_ref"],
        }

    def _prepare_reports(self, ledger_scope, execution, target, record, payload, parsed_times, *, dependencies, now):
        """One completion report per member for this arrival: from the report start to the arrival, the arrived
        pieces, under the receipt's declared operator, checked at ``now``, the arrival's own judgment time. A rejection
        keeps the shared report preparation's code and message and points at the sync choice, so the form can offer
        recording the logistics only."""
        members = target["operation_refs"]
        report = {
            "actual_start": record.report_start,
            "actual_end": record.arrival_at,
            "completed_quantity": record.arrival_quantity,
            "declared_operator": payload["declared_operator"],
        }
        items = normalize_items(
            [{"action": "create", "ref": _task_ref(execution, op), "payload": report} for op in members],
            parsed_times=parsed_times,
        )
        try:
            return self.reports.prepare_loaded_batch(
                ledger_scope,
                items,
                operation_refs=members,
                before=execution,
                parsed_times=parsed_times,
                dependencies=dependencies,
                now=now,
            )
        except WorkbenchCommandRejected as exc:
            # 报工准备记的行号是成员在这批里的顺序，外协登记没有报工行可指。
            exc.fields, exc.row_number = ("sync_production_report",), None
            raise

    @staticmethod
    def _quantities(prepared):
        target_quantity = prepared["source"]["target_quantity"]
        returned = prepared["record"].values["returned_quantity"]
        return {"target_quantity": target_quantity, "remaining_quantity": target_quantity - returned}

    def preview(self, payload, *, now: datetime):
        """Read-only preview at ``now``, the request's one clock reading."""
        parsed_times = {}
        normalized = normalize_input(payload, parsed_times=parsed_times)
        with self.reader.read_snapshot():
            prepared = self._prepare(normalized, parsed_times=parsed_times, now=now)
            return {
                "outsourcing_ref": prepared["ref"],
                "target": prepared["source"]["public"],
                "before": prepared["before"],
                "after": prepared["record"].values,
                **self._quantities(prepared),
                "reason": prepared["record"].reason,
                "production_reports": [] if prepared["reports"] is None else prepared["reports"].rows,
                "input": normalized,
                "can_confirm": True,
                "write_context": self.context_factory(prepared["subject"], ["confirm"], prepared["snapshot"]),
            }

    def execute(self, payload, *, request_key, admit_context):
        parsed_times = {}
        normalized = normalize_input(payload, parsed_times=parsed_times)
        subject = cast(
            str,
            normalized["outsourcing_ref"]
            if "outsourcing_ref" in normalized
            else cast(dict, normalized["target"])["batch_ref"],
        )

        def admit_ticket():
            now = self.now()
            # 新增登记的时间先后（422 字段定位）不依赖库状态，先于验票拒绝无效输入；
            # 涉及库事实的 memberships、来源规则、应回件数与报工准备均留在锁内事实核票之后。
            times = (
                receipt_times(None, normalized, now, parsed_times=parsed_times, earliest_arrival_at=None)
                if "target" in normalized
                else None
            )
            ticket = admit_context(subject, "confirm")
            return ticket, times, now

        def guard(admitted):
            ticket, times, now = admitted
            prepared = self._prepare(normalized, parsed_times=parsed_times, now=now, ticket=ticket, times=times)
            actor = self.actor_provider()
            if type(actor) is not str or not actor.strip() or "\x00" in actor or len(actor) > 200:
                raise RuntimeError("Actual local application operator is required")
            prepared["actor"] = actor.strip()
            return prepared

        def mutate(prepared):
            now = self.now()
            # Revalidate at the actual recording time; never store preview's clock.
            prepared["times"].check_recording_time(now)
            now_text = now.isoformat(timespec="seconds")
            refs = self.reader.repo.append(
                prepared,
                request_key=request_key,
                local_operator=prepared["actor"],
                now=now_text,
            )
            reports = prepared["reports"]
            report_rows = (
                []
                if reports is None
                else commit_prepared_reports(
                    self.conn,
                    reports,
                    request_key=request_key,
                    receipt_ref=current_command_receipt_ref(),
                    now=now,
                )["rows"]
            )
            record = prepared["record"]
            return WorkbenchCommandOutcome(
                "committed",
                {
                    **refs,
                    **record.values,
                    **self._quantities(prepared),
                    "target": prepared["source"]["public"],
                    "declared_operator": normalized["declared_operator"],
                    "local_operator": prepared["actor"],
                    "reason": record.reason,
                    "confirmed_at": now_text,
                    "production_reports": report_rows,
                    "refresh_required": True,
                },
            )

        return self.commands.execute(
            request_key=request_key,
            action="outsourcing.confirm",
            context_ref=subject,
            normalized_input=normalized,
            admit_ticket=admit_ticket,
            guard=guard,
            mutate=mutate,
        )
