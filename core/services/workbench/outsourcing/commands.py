"""Preview and confirm exact shipment intent using the shared command transaction and preview digest.

An arrival that reports its pieces as completed prepares one completion report per member in the same ledger read and
writes them in the same transaction, under the same request key, through the shared report commit. Members share one
period, so this is open to one operation or the members of one merged outsourcing cycle only."""

import getpass
import hashlib
import uuid
from datetime import datetime
from typing import Any, Callable, Mapping

from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_execution_input import require_local_operator
from core.models.workbench_outsourcing import reject
from core.models.workbench_outsourcing_input import normalize_input, receipt_record, receipt_times
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.execution.production_report import WorkbenchProductionReportService
from core.services.workbench.execution.production_report_commit import commit_prepared_reports
from core.services.workbench.execution.production_report_dependencies import ReportDependencies
from core.shared.strict_json import canonical_json

from .projection import values
from .service import WorkbenchOutsourcingService

OUTSOURCING_PREVIEW_SCOPE = "outsourcing.confirm"
_PREVIEW_STALE = "预检结果已过期，这次登记没有保存。请重新预检。"
_FACTS_CHANGED = "预检之后外协或现场记录已变化，这次登记没有保存。请重新预检。"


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


def _outsourcing_target_identity(prepared: Mapping[str, Any]):
    previous = prepared["previous"]
    return ("outsourcing", prepared["subject"], None if previous is None else previous["fact_ref"])


def _outsourcing_preview_digest(prepared: Mapping[str, Any]) -> str:
    """确定性外协预检摘要：严格排除随机 ``fact_ref``/``report_ref``/``revision_ref`` 与墙钟 ``recorded_at``。"""
    reports = prepared["reports"]
    sync_reports = (
        []
        if reports is None
        else [
            {
                "operation_ref": row["operation_ref"],
                "recorded_against_task_ref": row["recorded_against_task_ref"],
                "recorded_against_plan_ref": row["recorded_against_plan_ref"],
                "values": row["values"],
                "declared_operator": row["declared_operator"],
            }
            for row in reports.appended
        ]
    )
    target_quantity = prepared["source"]["target_quantity"]
    returned = prepared["record"].values["returned_quantity"]
    payload = {
        "outsourcing_ref": prepared["ref"],
        "target": prepared["origin"],
        "before": prepared["before"],
        "after": prepared["record"].values,
        "quantities": {
            "target_quantity": target_quantity,
            "remaining_quantity": target_quantity - returned,
        },
        "reason": prepared["record"].reason,
        "sync_reports": sync_reports,
        "can_confirm": True,
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


class WorkbenchOutsourcingCommandService:
    def __init__(
        self,
        conn,
        *,
        clock: Callable[[], datetime],
        actor_provider=None,
        preview_retainer,
        preview_admitter,
    ):
        self.conn = conn
        self.reader = WorkbenchOutsourcingService(conn)
        self.clock = clock
        self.commands = WorkbenchCommandService(conn)
        self.actor_provider = actor_provider or getpass.getuser
        self.preview_retainer = preview_retainer
        self.preview_admitter = preview_admitter
        self.reports = WorkbenchProductionReportService(conn, clock=clock, actor_provider=self.actor_provider)

    def now(self):
        return self.clock().replace(microsecond=0)

    def _prepare(
        self,
        payload,
        *,
        parsed_times,
        now: datetime,
        actor: str = "",
        times=None,
        expected_target_identity=None,
    ):
        """Load the receipt's facts (and, for a synced arrival, its members' ledger facts in the same read), check the
        rules and prepare the record and its reports."""
        creating = "target" in payload
        if creating:
            header, previous, target = None, None, payload["target"]
        else:
            header, previous = self.reader.admitted_receipt(payload["outsourcing_ref"])
            if (
                expected_target_identity is not None
                and ("outsourcing", payload["outsourcing_ref"], previous["fact_ref"]) != expected_target_identity
            ):
                raise WorkbenchCommandRejected("stale_write", _FACTS_CHANGED)
            target = header["target"]
        sources = self.reader.sources.capture([target], include_routes=creating, include_memberships=creating)
        source = sources.load_facts(target, include_public=creating)
        memberships = sources.memberships(target["operation_refs"]) if creating else None
        synced = "arrival_quantity" in payload and payload["sync_production_report"]
        with self.reports.ledger.read_snapshot() as ledger_scope:
            execution = self.reports.ledger.load(ledger_scope, target["operation_refs"]) if synced else None
            sources.validate_target_rules(target, source["supplier"], source["operations"], new_registration=creating)
            if creating and memberships:
                if expected_target_identity is not None:
                    raise WorkbenchCommandRejected("stale_write", _FACTS_CHANGED)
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
                    ledger_scope,
                    execution,
                    target,
                    record,
                    payload,
                    parsed_times,
                    dependencies=dependencies,
                    actor=actor,
                    now=now,
                )
        return {
            "ref": None if creating else payload["outsourcing_ref"],
            "target": target,
            "origin": source["public"] if header is None else header["origin"],
            "source": source,
            "previous": previous,
            "before": before,
            "record": record,
            "times": times,
            "reports": reports,
            "input": payload,
            "subject": target["batch_ref"] if creating else payload["outsourcing_ref"],
        }

    def _prepare_reports(
        self, ledger_scope, execution, target, record, payload, parsed_times, *, dependencies, actor: str, now: datetime
    ):
        """One completion report per member for this arrival: from the report start to the arrival, the arrived
        pieces, under the receipt's declared operator, checked at ``now``, the arrival's own judgment time. A rejection
        keeps the shared report preparation's code and message and points at the sync choice, so the form can offer
        recording the logistics only."""
        members = target["operation_refs"]
        try:
            return self.reports.prepare_outsourcing_arrival_reports(
                ledger_scope,
                operation_refs=members,
                actual_start=record.report_start,
                actual_end=record.arrival_at,
                completed_quantity=record.arrival_quantity,
                declared_operator=payload["declared_operator"],
                actor=actor,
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
            preview_ref = self.preview_retainer(
                OUTSOURCING_PREVIEW_SCOPE,
                target_identity=_outsourcing_target_identity(prepared),
                normalized_input=normalized,
                preview_output_digest=_outsourcing_preview_digest(prepared),
            )
            return {
                "outsourcing_ref": prepared["ref"],
                "target": prepared["origin"],
                "before": prepared["before"],
                "after": prepared["record"].values,
                **self._quantities(prepared),
                "reason": prepared["record"].reason,
                "production_reports": [] if prepared["reports"] is None else prepared["reports"].rows,
                "input": normalized,
                "can_confirm": True,
                "preview_ref": preview_ref,
                "capabilities": {"confirm": True},
                "blocked_reasons": [],
            }

    def execute(self, preview_ref: str, *, request_key: str):
        record = self.preview_admitter(OUTSOURCING_PREVIEW_SCOPE, preview_ref, stale_message=_PREVIEW_STALE)
        normalized = record.normalized_input
        receipt_ref = uuid.uuid4().hex

        def guard():
            self.preview_admitter(OUTSOURCING_PREVIEW_SCOPE, preview_ref, stale_message=_PREVIEW_STALE)
            now = self.now()
            actor = require_local_operator(self.actor_provider)
            prepared = self._prepare(
                normalized,
                parsed_times={},
                now=now,
                actor=actor,
                expected_target_identity=record.target_identity,
            )
            if (
                _outsourcing_target_identity(prepared) != record.target_identity
                or _outsourcing_preview_digest(prepared) != record.preview_output_digest
            ):
                raise WorkbenchCommandRejected("stale_write", _FACTS_CHANGED)
            prepared["actor"] = actor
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
                    receipt_ref=receipt_ref,
                    now=now,
                )["rows"]
            )
            record_obj = prepared["record"]
            return WorkbenchCommandOutcome(
                "committed",
                {
                    **refs,
                    **record_obj.values,
                    **self._quantities(prepared),
                    "target": prepared["origin"],
                    "declared_operator": normalized["declared_operator"],
                    "local_operator": prepared["actor"],
                    "reason": record_obj.reason,
                    "confirmed_at": now_text,
                    "production_reports": report_rows,
                    "refresh_required": True,
                },
            )

        return self.commands.execute(
            action="outsourcing.confirm",
            guard=guard,
            mutate=mutate,
            receipt_ref=receipt_ref,
        )
