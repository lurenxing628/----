"""The execution projections a run admits: its closeout closure and the operations reported outside it."""

from datetime import datetime
from typing import Any, Dict, Iterable, Iterator, Mapping

from core.services.execution.ledger_reader import AdmittedExecutionProjections, project_loaded_fact_map
from core.services.workbench.facts.plan_closeout import closeout_operation_refs

from .reported_execution import load_execution, reported_since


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


def materialize_closure(facts, closeout_by_batch) -> Dict[str, Any]:
    """第一阶段：在 ``facts`` 的读事务里读出整批结案闭包的原始台账事实与在它上面计算要读的台账事实
    （``LivePreflightFacts.materialize_execution``）；读事务结束后投影（``project_loaded_fact_map``）。

    ``closeout_by_batch`` 是调用方按 ``closeout_scope`` 读出的整批结案闭包（所选批次与上一版正式计划在用底盘批次的全部工序）。"""
    return facts.materialize_execution(closeout_operation_refs(closeout_by_batch, facts.operation_refs))


def run_execution_projections(
    since: datetime, closure: AdmittedExecutionProjections, *, facts
) -> AdmittedExecutionProjections:
    """The execution scope a run admits, in ref order: ``closure`` (the projected ``materialize_closure``) and the
    non-external operations reported outside it whose actual occupancy may still reach past ``since``.

    ``since`` is computed from the facts (``occupancy_since``), so the reported operations' ledger facts are read at the
    facts' own stamp (``LivePreflightFacts.read_at_stamp``) and projected after that read."""

    def read_reported():
        outside = reported_since(facts.ledger, since.isoformat(), exclude_refs=closure.by_ref.keys(), scene="排产")
        return load_execution(facts.ledger, outside) if outside else None

    loaded = facts.read_at_stamp(read_reported)
    return closure if loaded is None else closure.merged(project_loaded_fact_map(loaded))
