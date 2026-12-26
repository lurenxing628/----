"""Explicit report withdrawal through the same preview, receipt and ledger lock."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, AbstractSet, Any, Callable, Dict, Optional

from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_execution import OperationOpenPause
from core.models.workbench_execution_input import closed_write_context, normalize_report_void_input, reject
from core.services.execution.ledger_reader import ExecutionLedgerReadScope, project_loaded_operation
from core.services.execution.projection import actual_period, history_view
from core.services.workbench.commands import current_command_receipt_ref
from core.services.workbench.facts.execution_projection import ExecutionContextFactory
from core.shared.refs import new_ref
from data.repositories.workbench_execution_report_repo import WorkbenchExecutionReportRepository

from .pause_settlement import (
    EMPTY_PAUSE_SETTLEMENT,
    PauseSettlement,
    apply_pause_settlement,
    apply_settlement_to_projection,
    raise_pinned_reopen,
    settle_operation_pause,
)
from .production_report_dependencies import ReportDependencies
from .production_report_validation import (
    adopted_before_projection,
    adopted_merged_cycle,
    execution_conflict_details,
    execution_conflicts,
    execution_facts_changed,
    merged_cycle_parted,
    periods_conflict,
    project_adopted_rows,
    require_current_plan_task,
    require_target_admissible,
    validate_projection_change,
)
from .production_report_void_dependencies import adopted_quota_impacts

if TYPE_CHECKING:
    from .ledger import ExecutionLedgerService


def _downstream_impacts(
    ledger,
    ledger_scope: ExecutionLedgerReadScope,
    facts,
    before,
    after,
    report,
    dependencies,
    *,
    closed_out: AbstractSet[str],
):
    op_ref = before.operation_ref
    plan_ref = facts["current_tasks"][op_ref]["plan_ref"]
    if report["recorded_against_plan_ref"] != plan_ref:
        adopted = (
            adopted_before_projection(facts, before, op_ref, plan_ref),
            project_adopted_rows(facts, op_ref, plan_ref, voided_ref=report["report_ref"]),
        )
    else:
        adopted = None
    impacts = execution_conflicts(
        facts,
        before,
        after,
        dependencies=dependencies,
        adopted=adopted,
    )
    frozen_cycle = adopted_merged_cycle(facts, dependencies, facts["operations"][op_ref], closed_out=closed_out)
    if (
        frozen_cycle is not None
        and periods_conflict(actual_period(after), frozen_cycle)
        and not any(
            item["code"] == "adopted_actual_period_changed" and item["operation_ref"] == op_ref for item in impacts
        )
    ):
        impacts.append({"code": "adopted_actual_period_changed", "operation_ref": op_ref})
    return execution_conflict_details(ledger, ledger_scope, impacts) if impacts else []


def _pause_snapshot(pause: Optional[OperationOpenPause]) -> Optional[Dict[str, str]]:
    return None if pause is None else pause.to_dict()


def _cycle_warnings(dependencies, operation, before, after):
    """撤销后合并外协组各道的实际周期对不上时只提醒、不拦，排产检查会按 external_cycle_actuals_differ 拦下。"""
    parted = merged_cycle_parted(dependencies, operation, before, after)
    if not parted:
        return []
    numbers = "、".join(str(dependencies.sequences[ref]) for ref, _ in parted)
    return [
        {
            "code": "external_cycle_actuals_differ",
            "message": "撤销后，同一外协合并组第 "
            + numbers
            + " 道工序的实际开工、完工时间会和这道对不上，排产检查会拦下。"
            "可以照常撤销；之后请把同组其它工序的报工一并更正或撤销。",
        }
    ]


class WorkbenchReportVoidService:
    def __init__(self, ledger: ExecutionLedgerService, commands, actor_provider, clock: Callable[[], datetime]):
        self.ledger, self.commands, self.actor_provider, self.clock = ledger, commands, actor_provider, clock
        self.conn = ledger.conn

    def _prepare(self, ledger_scope: ExecutionLedgerReadScope, payload, now: datetime, *, ticket=None):
        # payload 已由 normalize_report_void_input 校验过报工编号。
        header = self.ledger.repo.report_header(report_ref=payload["report_ref"])
        if header is None:
            reject("原报工记录不存在，请刷新后重新选择。", "entity_not_found", 404)
        operation_ref = header["operation_ref"]
        facts = self.ledger.load(ledger_scope, [operation_ref])
        # 投影先核对这道工序每条报工都有完整的更正链（缺链按存储损坏拒绝），之后原报工的更正链必在。
        before = project_loaded_operation(facts, operation_ref)
        closed_out = self.ledger.closed_out_operation_refs(ledger_scope, facts)
        require_target_admissible(facts, operation_ref, "report_void", closed_out=closed_out)
        if ticket is None:
            require_current_plan_task(facts, operation_ref)
        original = facts["reports"][operation_ref][payload["report_ref"]][-1]
        if original["revision_ref"] != payload["original_revision_ref"]:
            reject("这条报工已更正，请刷新后重新核对撤销内容。", "context_stale", 409)
        existing = facts["voids"].get(payload["report_ref"])
        latest_pause = facts["latest_pauses"].get(operation_ref)
        progress_snapshot: Dict[str, Any] = {
            "before_open_pause": _pause_snapshot(before.open_pause),
            "before_finish_estimate": before.finish_estimate,
        }
        snapshot: Dict[str, Any] = {
            "input": payload,
            "execution": self.ledger.fact_snapshot(facts, operation_ref),
            "original_revision_ref": original["revision_ref"],
            "progress": progress_snapshot,
        }
        if existing:
            if ticket is not None:
                ticket.confirm(snapshot)
                require_current_plan_task(facts, operation_ref)
            return {
                "target": original,
                "fact": existing,
                "before": before,
                "after": before,
                "facts": facts,
                "changed_facts": facts,
                "settlement": EMPTY_PAUSE_SETTLEMENT,
                "impacts": [],
                "warnings": [],
                "snapshot": snapshot,
                "unchanged": True,
            }
        actor = self.actor_provider()
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError("Local application operator must be supplied by the server.")
        fact = dict(
            payload,
            void_fact_ref=new_ref(),
            local_operator=actor,
            recorded_at=now.isoformat(timespec="seconds"),
            receipt_ref=None,
        )
        changed = dict(facts, voids=dict(facts["voids"]))
        changed["voids"][payload["report_ref"]] = fact
        raw_after = project_loaded_operation(changed, operation_ref)
        op_settlement = settle_operation_pause(raw_after, latest_pause)
        progress_snapshot.update(
            {
                "after_open_pause": _pause_snapshot(op_settlement.after_open_pause),
                "after_finish_estimate": op_settlement.after_finish_estimate,
                "after_has_effective_pause": op_settlement.after_has_effective_pause,
                "close_pause_ref": op_settlement.close_pause_ref,
                "close_kind": op_settlement.close_kind,
                "reopen_pause_ref": op_settlement.reopen_pause_ref,
                "cancel_all_pauses": op_settlement.cancel_all_pauses,
                "clear_finish_estimate": op_settlement.clear_finish_estimate,
            }
        )
        if op_settlement.reopen_pause_ref is not None:
            pinned = self.ledger.progress_repo.batch_pinned(facts["operations"][operation_ref]["batch_id"])
            if ticket is None and pinned:
                raise_pinned_reopen()
            progress_snapshot["pinned"] = pinned
        # 执行事实没变且不属于跨版已采用原单时，不牵动前后道，也不会让合并外协组对不上。
        impacts, warnings = [], []
        dependencies = None
        current_task = facts["current_tasks"].get(operation_ref)
        check_adopted = current_task is not None and original["recorded_against_plan_ref"] != current_task["plan_ref"]
        if (
            (execution_facts_changed(before, raw_after) or check_adopted)
            and facts["plan"] is not None
            and current_task is not None
        ):
            dependencies = ReportDependencies(ledger_scope, {operation_ref: raw_after})
            dependencies.prepare([facts["operations"][operation_ref]])
            impacts = _downstream_impacts(
                self.ledger,
                ledger_scope,
                facts,
                before,
                raw_after,
                original,
                dependencies,
                closed_out=closed_out,
            )
        impacts += adopted_quota_impacts(self.conn, payload["report_ref"], operation_ref)
        if not impacts and dependencies is not None:
            warnings = _cycle_warnings(dependencies, facts["operations"][operation_ref], before, raw_after)
        # 确认时按预检看到的提醒核对：同组别的工序在这期间改了报工、提醒变了，就要重新查看撤销影响。
        snapshot["dependencies"], snapshot["warnings"] = impacts, warnings
        if ticket is not None:
            ticket.confirm(snapshot)
            require_current_plan_task(facts, operation_ref)
        after = apply_settlement_to_projection(raw_after, op_settlement)
        validate_projection_change(after)
        settlement = (
            PauseSettlement({operation_ref: op_settlement}) if op_settlement.has_writes else EMPTY_PAUSE_SETTLEMENT
        )
        return {
            "target": original,
            "fact": fact,
            "before": before,
            "after": after,
            "facts": facts,
            "changed_facts": changed,
            "settlement": settlement,
            "impacts": impacts,
            "warnings": warnings,
            "snapshot": snapshot,
            "unchanged": False,
        }

    def preview(self, report_ref, payload, *, now: datetime, context_factory: ExecutionContextFactory):
        """``context_factory`` signs the withdrawal's write context when nothing downstream blocks it."""
        normalized = normalize_report_void_input(report_ref, payload)
        with self.ledger.read_snapshot() as ledger_scope:
            prepared = self._prepare(ledger_scope, normalized, now)
            context = (
                closed_write_context()
                if prepared["impacts"]
                else context_factory(report_ref, ["report_void"], prepared["snapshot"])
            )
            target = prepared["target"]
            op_ref = prepared["before"].operation_ref
            histories = prepared["facts"]["reports"][op_ref]
            before_full = history_view(prepared["before"], histories, prepared["facts"]["voids"])
            after_full = (
                before_full
                if prepared["unchanged"]
                else history_view(prepared["after"], histories, prepared["changed_facts"]["voids"])
            )
            return {
                "target_report": {
                    "report_ref": report_ref,
                    "report_no": target["report_no"],
                    "original_revision_ref": target["revision_ref"],
                    "values": target["values"],
                },
                "before": before_full,
                "after": after_full,
                "downstream_impacts": prepared["impacts"],
                "can_confirm": not prepared["impacts"],
                "warnings": prepared["warnings"],
                "state": "voided" if prepared["unchanged"] else "active",
                "write_context": context,
            }

    def execute(self, report_ref, payload, *, request_key, admit_context):
        normalized = normalize_report_void_input(report_ref, payload)

        def guard(ticket):
            with self.ledger.read_snapshot() as ledger_scope:
                prepared = self._prepare(ledger_scope, normalized, self.clock(), ticket=ticket)
            if prepared["impacts"]:
                raise WorkbenchCommandRejected(
                    "constraint_conflict",
                    "这次撤销会影响已有的后道执行或正式计划，请先处理列出的关联记录。",
                    conflicts=prepared["impacts"],
                )
            return prepared

        def mutate(prepared):
            fact = prepared["fact"]
            if not prepared["unchanged"]:
                op_ref = prepared["before"].operation_ref
                WorkbenchExecutionReportRepository(self.conn).append_void(
                    fact,
                    operation_ref=op_ref,
                    request_key=request_key,
                    receipt_ref=current_command_receipt_ref(),
                )
                apply_pause_settlement(self.conn, prepared["settlement"], now=self.clock())
            return WorkbenchCommandOutcome(
                "unchanged" if prepared["unchanged"] else "committed",
                {
                    "report_ref": report_ref,
                    "void_fact_ref": fact["void_fact_ref"],
                    "state": "voided",
                    "refresh_required": True,
                    "operation_refs": [prepared["before"].operation_ref],
                },
            )

        return self.commands.execute(
            request_key=request_key,
            action="execution.report_void",
            context_ref=report_ref,
            normalized_input=normalized,
            admit_ticket=lambda: admit_context(report_ref, "report_void"),
            guard=guard,
            mutate=mutate,
        )
