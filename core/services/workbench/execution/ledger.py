"""Public SELECT-only ledger queries, usable inside an existing plan read snapshot."""

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional

from core.services.common.plan_catalog import PlanCatalog
from core.services.execution.ledger_reader import (
    ExecutionLedgerReader,
    ExecutionLedgerReadScope,
    ReportEventLimit,
    project_loaded_operation,
)
from core.services.execution.plan_identity import current_execution_plan
from core.services.execution.projection import correction_view


def resource_collections(rows):
    """Resource rows of ``ExecutionLedgerReader.resources`` split into the machines and operators readers list."""
    return {
        "machines": [row for row in rows if row["kind"] == "machine"],
        "operators": [row for row in rows if row["kind"] == "operator"],
    }


def _effective_resource_refs(facts, *, include_history: bool):
    """Every machine and operator the loaded effective reports record.

    When ``include_history`` is False, reads each effective report's latest values (fully read latest revision or active
    row). When True, also includes every revision in each effective report's correction history so exports can resolve
    historical machine/operator business codes in the same read snapshot without N+1 queries."""
    voids = facts["voids"]
    if include_history:
        values = [
            entry["values"]
            for group in facts["reports"].values()
            for report_ref, history in group.items()
            if report_ref not in voids
            for entry in history
        ]
    else:
        values = [
            history[-1]["values"]
            for group in facts["reports"].values()
            for report_ref, history in group.items()
            if report_ref not in voids
        ]
    values.extend(row for rows in facts["active_reports"].values() for row in rows)
    return {value[key] for value in values for key in ("actual_machine_ref", "actual_operator_ref") if value[key]}


@dataclass(frozen=True)
class LedgerWindow:
    """A plan window's bounded stored facts and the identities of the resources its effective reports record,
    both read inside one ledger snapshot. A resource-filtered window holds only its candidate operations' facts
    but still the resources of the whole window. Projecting it reads nothing more, so it may run after the
    snapshot."""

    facts: Dict[str, Any]
    include_history: bool
    resources: List[Dict[str, Any]]

    def project(self):
        """Each loaded operation's effective reports as a plain dict keyed by its operation ref, with the window's
        resources; never voided reports or write contexts. A window read with history gives each report its full
        correction history."""
        facts = self.facts
        if self.include_history:
            reports = facts["reports"]
            projections = {
                ref: correction_view(project_loaded_operation(facts, ref), reports.get(ref, {}))
                for ref in facts["operations"]
            }
        else:
            projections = {ref: project_loaded_operation(facts, ref).to_dict() for ref in facts["operations"]}
        return {"projections": projections, "resources": resource_collections(self.resources)}


class ExecutionLedgerService(ExecutionLedgerReader):
    def __init__(
        self,
        conn,
        *,
        current_plan_provider: Optional[Callable[[PlanCatalog], Optional[dict]]] = current_execution_plan,
    ):
        super().__init__(conn, current_plan_provider=current_plan_provider)

    @staticmethod
    def fact_snapshot(facts, operation_ref):
        reports = facts["reports"].get(operation_ref, {})
        return {
            "operation": facts["operations"][operation_ref],
            "current_task": facts["current_tasks"].get(operation_ref),
            "plan": facts["plan"],
            "reports": reports,
            "voids": {ref: facts["voids"][ref] for ref in reports if ref in facts["voids"]},
            "latest_pause": facts["latest_pauses"].get(operation_ref),
            "finish_estimate": facts["finish_estimates"].get(operation_ref),
        }

    def workspace_window(
        self,
        scope: ExecutionLedgerReadScope,
        operation_refs,
        *,
        comparison_task_refs: Optional[Mapping[str, str]] = None,
        include_history: bool,
        event_limit: Optional[ReportEventLimit],
    ) -> LedgerWindow:
        """Inside the ledger snapshot: the window's stored facts, charged to ``event_limit`` while they load and
        before any resource read, and the resources their effective reports record. Nothing is projected."""
        facts = self.load(
            scope,
            operation_refs,
            comparison_task_refs=comparison_task_refs,
            include_history=include_history,
            event_limit=event_limit,
        )
        refs = _effective_resource_refs(facts, include_history=include_history)
        return LedgerWindow(facts, include_history, self.resources(scope, refs))
