"""Complete production evidence, with no trial/command bookkeeping feedback loop."""

from datetime import datetime
from typing import Any, Dict, NamedTuple

from core.services.execution.ledger_reader import AdmittedExecutionProjections, ExecutionLedgerReadScope
from core.services.workbench.facts.plan_closeout import closeout_operation_refs, closeout_scope, official_scope
from core.services.workbench.facts.production_capture import (
    CaptureScope,
    ProductionFactsCapture,
    scope_at_version,
)
from core.services.workbench.facts.source_revisions import TRIAL_SOURCE_KEYS, read_source_revisions
from core.services.workbench.run import reported_execution
from core.services.workbench.run.preflight_facts import PreflightFacts
from core.services.workbench.run.reported_execution import load_execution, reported_since, require_protection_window

from .occupancy import ReportedExecution, reported_projection

# 试调草稿读票只绑定生产输入与试调记录，不绑 run_jobs：受理新排产不让打开的试调草稿读票失效。
TRIAL_DRAFT_READ_SOURCE_KEYS = tuple(key for key in TRIAL_SOURCE_KEYS if key != "run_jobs")


def trial_source_state(conn) -> Dict[str, int]:
    """One read transaction's trial source revisions (``TRIAL_DRAFT_READ_SOURCE_KEYS``), read once and handed to every reader."""
    return read_source_revisions(conn, TRIAL_DRAFT_READ_SOURCE_KEYS)


class TrialExecutionFacts(NamedTuple):
    projections: AdmittedExecutionProjections
    snapshots: Dict[str, Dict[str, Any]]
    reported: Dict[str, ReportedExecution]
    operations: Dict[str, Dict[str, Any]]
    outside_reported_count: int


class LiveTables:
    """Read and cache only the live tables required by trial validation and projection; the capture's repository
    rejects a name that is not a live table."""

    def __init__(self, capture):
        self._capture = capture

    def __getitem__(self, name):
        return self._capture.table(name)


def execution_facts(
    selected_refs, plan_rows, closure_refs, *, window_start, operation_refs, ledger: ExecutionLedgerReadScope
) -> TrialExecutionFacts:
    """试调要核对的执行范围：试调来源的全部工序、当前正式计划在用底盘的工序（``plan_rows``，按工序主键），以及实际
    占用可能伸进来源窗口的范围外非外协工序（``reported_since(window_start)``）。这份范围的执行快照是草稿准入记下的比较基准。

    ``closure_refs`` 是结案判定的整批闭包（试调批次与在用底盘批次的全部现有工序，含建稿后新增的同步工序）；
    它和准入范围一次读出，全部投影交给结案判定，``snapshots``/``reported``/``operations`` 只留准入范围，比较基准不变。
    试调各行挪到来源窗口之前时，那段时间里的历史实占由 ``occupancy_live`` 在核对时按各行最早开始补读。
    """
    base_refs = set(selected_refs)
    base_refs.update(operation_refs[op_id] for op_id in plan_rows)
    outside_refs = reported_since(ledger, window_start, exclude_refs=base_refs, scene="试调")
    admitted = base_refs | set(outside_refs)
    projections, operations = load_execution(ledger, admitted | closure_refs)
    snapshots: Dict[str, Dict[str, Any]] = {}
    reported: Dict[str, ReportedExecution] = {}
    for ref, row in projections.by_ref.items():
        if ref in admitted:
            snap = row.to_dict()
            snapshots[ref] = snap
            reported[ref] = reported_projection(row, snap)
    admitted_operations = {ref: row for ref, row in operations.items() if ref in admitted}
    return TrialExecutionFacts(projections, snapshots, reported, admitted_operations, len(outside_refs))


def occupancy_live(live, since: datetime):
    """核对占用用的现场上下文：执行占用覆盖实际占用伸进 ``since`` 之后的全部非外协工序。

    ``since`` 是来源窗口起日零点、各有效试调行（按完工实绩固定的除外）选定安排的开始与它更早开工的有效续占尾段起点中
    最早的边界（工厂本地时间，``TrialValidator._context``）。
    未早于来源窗口起点时零额外查询；更早时只补读新增的范围外非外协历史报工，准入比较基准（``live["execution"]``）不变。
    """
    if since >= live["window_start"]:
        return live
    reported = live["execution_reported"]
    outside_count = live["outside_reported_count"]
    ledger = live["preflight_facts"].ledger
    extra = ledger.reader.repo.internal_operations_reported_since(
        since.isoformat(),
        exclude_refs=reported,
        limit=reported_execution.MAX_WINDOW_OPERATIONS - outside_count + 1,
    )
    require_protection_window(outside_count + len(extra), "试调")
    if not extra:
        return live
    projections, operations = load_execution(ledger, extra)
    return {
        **live,
        "execution_reported": {
            **reported,
            **{ref: reported_projection(row, row.to_dict()) for ref, row in projections.by_ref.items()},
        },
        "execution_operations": {**live["execution_operations"], **operations},
    }


def saved_capture(conn, admission, source_state: Dict[str, int]) -> ProductionFactsCapture:
    """This transaction's capture under ``source_state``'s revisions; while they still match the admission's, each
    whole table is read from the admission's archive on its first read (``use_admitted_tables``)."""
    capture = ProductionFactsCapture.under_revisions(conn, source_state)
    capture.use_admitted_tables(admission["facts"])
    return capture


def stored_trial_scope(conn, origin, latest_version) -> CaptureScope:
    """The live closure a stored trial reads: the current official version's batches and the trial's own;
    ``latest_version`` is that current official version, read by the caller in this read snapshot."""
    return scope_at_version(conn, latest_version, extra_batch_ids=[batch["batch_id"] for batch in origin.batches.values()])


def live_context(
    conn,
    origin,
    capture,
    *,
    ledger: ExecutionLedgerReadScope,
    baseline,
    evaluated_at: datetime,
):
    """Live production plus the execution of the trial's whole operation scope.

    ``capture`` is bound to the trial's live closure and ``baseline`` is its current official plan, both taken in
    this transaction by the caller, as is ``source_state``; live operation identities are the capture's one index
    (``ProductionFactsCapture.operation_refs``), never a trial's ``refs_by_op_id`` view that may carry archived
    entries of members gone since. The current official plan is read through its active chassis (``chassis``, ``active_chassis_scope``). The trial's batches here
    (``trial_batch_ids``) are the source batches still under their permanent refs: a batch deleted since, even one
    rebuilt under the same number, is not the trial's, so the rebuilt one's work joins no closeout of it. The
    execution of every operation the closeout of the trial's and the chassis's batches covers is read here once, and
    that closeout (``official_scope``) is judged here once, at the source run's start, for every reader of this
    context: its live operation ids by batch (``closeout_by_batch``, ``plan_closeout.closeout_scope``) and the trial's
    batches it closed out whole (``closed_out_trial_batch_ids``) are handed on with it.
    """
    facts = {"tables": LiveTables(capture)}
    preflight = PreflightFacts(conn, ledger=ledger, capture=capture)
    start = origin.source.dates.start
    chassis = preflight.active_chassis_scope(baseline["version"] or 0)
    live_refs = preflight.refs
    trial_batch_ids = frozenset(
        batch["batch_id"] for ref, batch in origin.batches.items() if live_refs.get(("batch", batch["batch_id"])) == ref
    )
    closeout_by_batch = closeout_scope(preflight.tables["BatchOperations"], trial_batch_ids, chassis.batch_ids)
    exec_facts = execution_facts(
        origin.operation_refs,
        chassis.plan_rows,
        closeout_operation_refs(closeout_by_batch, preflight.operation_refs),
        window_start=start.isoformat(),
        operation_refs=preflight.operation_refs,
        ledger=ledger,
    )
    preflight.bind_execution_projections(exec_facts.projections)
    scope = official_scope(
        preflight.tables["BatchOperations"],
        preflight.operation_refs,
        chassis,
        preflight.execution_projections,
        start,
        context_verdicts=preflight.context_verdicts,
        batches_by_id=capture.index("Batches", "batch_id"),
        closeout_by_batch=closeout_by_batch,
    )
    return {
        "facts": facts,
        "capture": capture,
        "execution": exec_facts.snapshots,
        "execution_reported": exec_facts.reported,
        "execution_operations": exec_facts.operations,
        "outside_reported_count": exec_facts.outside_reported_count,
        # 结案退出判定与执行准入范围的起点：来源排产起日零点。
        "window_start": start,
        "chassis": chassis,
        "official_scope": scope,
        "closeout_by_batch": closeout_by_batch,
        "closed_out_trial_batch_ids": scope.closed_out_batch_ids & trial_batch_ids,
        "baseline": baseline,
        "preflight_facts": preflight,
        "origin": origin,
        "evaluated_at": evaluated_at,
    }
