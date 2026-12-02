"""The execution projections a run admits: its closeout closure and the operations reported outside it."""

from core.services.execution.ledger_reader import AdmittedExecutionProjections
from core.services.workbench.facts.plan_closeout import closeout_operation_refs

from .reported_execution import reported_since


def closure_projections(facts, closeout_by_batch) -> AdmittedExecutionProjections:
    """The closeout closure's execution projections in ref order, projected by their owner (``PreflightFacts.project_execution``).

    ``closeout_by_batch`` 是调用方按 ``closeout_scope`` 读出的整批结案闭包（所选批次与上一版正式计划所涉批次的全部工序）。"""
    return facts.project_execution(closeout_operation_refs(closeout_by_batch, facts.operation_refs))


def run_execution_projections(
    start, closure: AdmittedExecutionProjections, *, facts
) -> AdmittedExecutionProjections:
    """The execution scope a run admits, in ref order: ``closure`` (``closure_projections``) and the non-external
    operations reported outside it whose actual occupancy may still reach past ``start``."""
    scope_refs = closure.by_ref.keys()
    outside = reported_since(facts.ledger, start.isoformat(), exclude_refs=scope_refs, scene="排产")
    if not outside:
        return closure
    return facts.project_execution(set(scope_refs).union(outside))
