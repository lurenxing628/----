"""Explicit report withdrawal through the same preview, receipt and ledger lock."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Callable

from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_execution_input import closed_write_context, normalize_report_void_input, reject
from core.services.execution.ledger_reader import ExecutionLedgerReadScope, project_loaded_operation
from core.services.execution.projection import history_view
from core.services.workbench.facts.execution_projection import ExecutionContextFactory
from core.shared.refs import new_ref
from data.repositories.workbench_execution_report_repo import WorkbenchExecutionReportRepository

from .production_report_dependencies import ReportDependencies
from .production_report_validation import (
    execution_conflict_details,
    execution_conflicts,
    execution_facts_changed,
    merged_cycle_parted,
    require_current_plan_task,
    require_target_admissible,
    validate_projection_change,
)
from .production_report_void_dependencies import adopted_quota_impacts

if TYPE_CHECKING:
    from .ledger import ExecutionLedgerService


def _downstream_impacts(ledger, ledger_scope: ExecutionLedgerReadScope, facts, before, after, report, dependencies):
    refs = dependencies.relatives(facts["operations"][before.operation_ref])
    plans = ledger.task_map(ledger_scope, refs, facts["plan"]["plan_ref"])
    impacts = execution_conflicts(
        facts,
        before,
        after,
        dependencies=dependencies,
        plans=plans,
        existing_after=after,
        check_adopted=report["recorded_against_plan_ref"] != facts["current_tasks"][before.operation_ref]["plan_ref"],
        include_downstream_active=True,
    )
    return execution_conflict_details(ledger, ledger_scope, facts, impacts) if impacts else []


def _cycle_warnings(dependencies, operation, before, after):
    """撤销后合并外协组各道的实际周期对不上时只提醒、不拦，排产检查会按 external_cycle_actuals_differ 拦下。"""
    parted = merged_cycle_parted(dependencies, operation, before, after)
    if not parted:
        return []
    numbers = "、".join(str(dependencies.sequences[ref]) for ref, _ in parted)
    return [{"code": "external_cycle_actuals_differ",
             "message": "撤销后，同一外协合并组第 " + numbers + " 道工序的实际开工、完工时间会和这道对不上，排产检查会拦下。"
                        "可以照常撤销；之后请把同组其它工序的报工一并更正或撤销。"}]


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
        closed_out = self.ledger.closed_out_operation_refs(facts)
        require_target_admissible(facts, operation_ref, "report_void", closed_out=closed_out)
        if ticket is None:
            require_current_plan_task(facts, operation_ref)
        original = facts["reports"][operation_ref][payload["report_ref"]][-1]
        if original["revision_ref"] != payload["original_revision_ref"]:
            reject("这条报工已更正，请刷新后重新核对撤销内容。", "context_stale", 409)
        existing = facts["voids"].get(payload["report_ref"])
        snapshot = {"input": payload,
                    "execution": self.ledger.fact_snapshot(facts, operation_ref),
                    "original_revision_ref": original["revision_ref"]}
        if existing:
            if ticket is not None:
                ticket.confirm(snapshot)
                require_current_plan_task(facts, operation_ref)
            return {"target": original, "fact": existing, "before": before, "after": before,
                    "facts": facts, "changed_facts": facts,
                    "impacts": [], "warnings": [], "snapshot": snapshot, "unchanged": True}
        actor = self.actor_provider()
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError("Local application operator must be supplied by the server.")
        fact = dict(payload, void_fact_ref=new_ref(), local_operator=actor,
                    recorded_at=now.isoformat(timespec="seconds"), receipt_ref=None)
        changed = dict(facts, voids=dict(facts["voids"]))
        changed["voids"][payload["report_ref"]] = fact
        after = project_loaded_operation(changed, operation_ref)
        # 执行事实没变（如只去掉了已被其它报工证明的工时）就不牵动前后道，也不会让合并外协组对不上。
        impacts, warnings = [], []
        if execution_facts_changed(before, after) and facts["plan"] is not None and operation_ref in facts["current_tasks"]:
            dependencies = ReportDependencies(ledger_scope, {operation_ref: after})
            dependencies.prepare([facts["operations"][operation_ref]])
            impacts = _downstream_impacts(
                self.ledger, ledger_scope, facts, before, after, original, dependencies
            )
            warnings = _cycle_warnings(dependencies, facts["operations"][operation_ref], before, after)
        impacts += adopted_quota_impacts(self.conn, payload["report_ref"], operation_ref)
        # 确认时按预检看到的提醒核对：同组别的工序在这期间改了报工、提醒变了，就要重新查看撤销影响。
        snapshot["dependencies"], snapshot["warnings"] = impacts, warnings
        if ticket is not None:
            ticket.confirm(snapshot)
            require_current_plan_task(facts, operation_ref)
        validate_projection_change(after)
        return {"target": original, "fact": fact, "before": before, "after": after,
                "facts": facts, "changed_facts": changed,
                "impacts": impacts, "warnings": warnings, "snapshot": snapshot, "unchanged": False}

    def preview(self, report_ref, payload, *, now: datetime, context_factory: ExecutionContextFactory):
        """``context_factory`` signs the withdrawal's write context when nothing downstream blocks it."""
        normalized = normalize_report_void_input(report_ref, payload)
        with self.ledger.read_snapshot() as ledger_scope:
            prepared = self._prepare(ledger_scope, normalized, now)
            context = (closed_write_context() if prepared["impacts"] else
                       context_factory(report_ref, ["report_void"], prepared["snapshot"]))
            target = prepared["target"]
            op_ref = prepared["before"].operation_ref
            histories = prepared["facts"]["reports"][op_ref]
            before_full = history_view(prepared["before"], histories, prepared["facts"]["voids"])
            after_full = (
                before_full
                if prepared["unchanged"]
                else history_view(prepared["after"], histories, prepared["changed_facts"]["voids"])
            )
            return {"target_report": {"report_ref": report_ref, "report_no": target["report_no"],
                                      "original_revision_ref": target["revision_ref"], "values": target["values"]},
                    "before": before_full, "after": after_full,
                    "downstream_impacts": prepared["impacts"], "can_confirm": not prepared["impacts"],
                    "warnings": prepared["warnings"],
                    "state": "voided" if prepared["unchanged"] else "active", "write_context": context}

    def execute(self, report_ref, payload, *, request_key, admit_context):
        normalized = normalize_report_void_input(report_ref, payload)

        def guard(ticket):
            with self.ledger.read_snapshot() as ledger_scope:
                prepared = self._prepare(
                    ledger_scope, normalized, self.clock(), ticket=ticket
                )
            if prepared["impacts"]:
                raise WorkbenchCommandRejected("constraint_conflict", "这次撤销会影响已有的后道执行或正式计划，请先处理列出的关联记录。",
                                               conflicts=prepared["impacts"])
            return prepared

        def mutate(prepared):
            fact = prepared["fact"]
            if not prepared["unchanged"]:
                WorkbenchExecutionReportRepository(self.conn).append_void(
                    fact, operation_ref=prepared["before"].operation_ref, request_key=request_key
                )
            return WorkbenchCommandOutcome("unchanged" if prepared["unchanged"] else "committed",
                {"report_ref": report_ref, "void_fact_ref": fact["void_fact_ref"], "state": "voided",
                 "refresh_required": True, "operation_refs": [prepared["before"].operation_ref]})

        return self.commands.execute(
            request_key=request_key,
            action="execution.report_void",
            context_ref=report_ref,
            normalized_input=normalized,
            admit_ticket=lambda: admit_context(report_ref, "report_void"),
            guard=guard,
            mutate=mutate,
        )
