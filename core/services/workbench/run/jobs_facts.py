"""The execution projections a run admits: its closeout closure and the operations reported outside it."""

from datetime import datetime
from typing import Any, Iterable, Iterator, Mapping

from core.services.execution.ledger_reader import AdmittedExecutionProjections
from core.services.workbench.facts.plan_closeout import closeout_operation_refs

from .reported_execution import reported_since


def occupancy_since(run_start: datetime, reservation_starts: Iterable[datetime]) -> datetime:
    """范围外实占唯一读取下界：取排产起日与全部待复核本厂正时长预约起点的最小值。"""
    earliest = run_start
    for start in reservation_starts:
        if start < earliest:
            earliest = start
    return earliest


def internal_reservation_starts(
    *,
    held_seeds: Iterable[Mapping[str, Any]],
    continuation_starts: Iterable[datetime],
) -> Iterator[datetime]:
    """受理、排产检查与业务准备共用的本厂正时长预约起点：保留安排与在制续占尾段。"""
    for seed in held_seeds:
        if seed["source"] == "internal" and seed["start_time"] < seed["end_time"]:
            yield seed["start_time"]
    yield from continuation_starts


def closure_projections(facts, closeout_by_batch) -> AdmittedExecutionProjections:
    """The closeout closure's execution projections in ref order, projected by their owner (``PreflightFacts.project_execution``).

    ``closeout_by_batch`` 是调用方按 ``closeout_scope`` 读出的整批结案闭包（所选批次与上一版正式计划在用底盘批次的全部工序）。"""
    return facts.project_execution(closeout_operation_refs(closeout_by_batch, facts.operation_refs))


def run_execution_projections(
    since: datetime, closure: AdmittedExecutionProjections, *, facts
) -> AdmittedExecutionProjections:
    """The execution scope a run admits, in ref order: ``closure`` (``closure_projections``) and the non-external
    operations reported outside it whose actual occupancy may still reach past ``since``."""
    scope_refs = closure.by_ref.keys()
    outside = reported_since(facts.ledger, since.isoformat(), exclude_refs=scope_refs, scene="排产")
    if not outside:
        return closure
    return facts.project_execution(set(scope_refs).union(outside))
