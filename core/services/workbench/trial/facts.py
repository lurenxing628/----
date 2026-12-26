"""Complete production evidence, with no trial/command bookkeeping feedback loop."""

from datetime import datetime
from typing import Any, ContextManager, Dict, FrozenSet, Mapping, NamedTuple, Sequence, Tuple

from core.services.execution.ledger_reader import AdmittedExecutionProjections, project_loaded_fact_map
from core.services.workbench.facts.calendar_inputs import CAPTURE_CALENDAR_TABLES
from core.services.workbench.facts.plan_closeout import closeout_operation_refs, closeout_scope, official_scope
from core.services.workbench.facts.production_capture import (
    CaptureScope,
    ProductionFactsCapture,
    scope_at_version,
)
from core.services.workbench.facts.source_revisions import TRIAL_SOURCE_KEYS, read_source_revisions
from core.services.workbench.run import reported_execution
from core.services.workbench.run.preflight_facts import PREFLIGHT_TABLES, LivePreflightFacts
from core.services.workbench.run.reported_execution import load_execution, reported_since, require_protection_window

from .occupancy import ReportedExecution, reported_projection

# 试调草稿读票只绑定生产输入与试调记录，不绑 run_jobs：受理新排产不让打开的试调草稿读票失效。
TRIAL_DRAFT_READ_SOURCE_KEYS = tuple(key for key in TRIAL_SOURCE_KEYS if key != "run_jobs")
#: 读事务结束后试调核对、投影与采用核对还要读的现场表，封存前预读（``materialize_trial_checks``）：当前侧交付核对的
#: 撤出批次，以及无待排工序时比对在用底盘的待料工序与冻结历史分段。停机只在某行真按计划占设备时、正式计划的文档只在真要比对时按同一写入标记补读
#: （``LivePreflightFacts.captured_tables`` / ``LivePreflightFacts.history_documents``），不在这里预读。
TRIAL_CHECK_TABLES = ("ScheduleBatchWithdrawals", "ScheduleDeferredOperations", "ScheduleFrozenSegments")
#: 内核评估帧按日历推算时读的日历表（``EvalCalendar.work``）里预检表之外的那几张：人员班次绑定
#: （``WorkbenchOperatorProfiles``）随预检表在 ``read_live_context`` 里已读。
_TRIAL_CALENDAR_TABLES = tuple(name for name in CAPTURE_CALENDAR_TABLES if name not in PREFLIGHT_TABLES)


def trial_source_state(conn) -> Dict[str, int]:
    """One read transaction's trial source revisions (``TRIAL_DRAFT_READ_SOURCE_KEYS``), read once and handed to every reader."""
    return read_source_revisions(conn, TRIAL_DRAFT_READ_SOURCE_KEYS)


class TrialExecutionFacts(NamedTuple):
    """试调执行范围在读事务里读出的原始台账事实（``read_execution_facts``）：准入范围与结案闭包一次读出（``loaded``）、
    准入范围本身（``admitted``）与其中范围外报工的道数。"""

    loaded: Dict[str, Any]
    admitted: FrozenSet[str]
    outside_reported_count: int


def read_execution_facts(
    selected_refs, plan_rows, closure_refs, *, window_start, operation_refs, preflight: LivePreflightFacts
) -> TrialExecutionFacts:
    """试调要核对的执行范围：试调来源的全部工序、当前正式计划在用底盘的工序（``plan_rows``，按工序主键），以及实际
    占用可能伸进来源窗口的范围外非外协工序（``reported_since(window_start)``）。这份范围的执行快照是草稿准入记下的比较基准。

    ``closure_refs`` 是结案判定的整批闭包（试调批次与在用底盘批次的全部现有工序，含建稿后新增的同步工序）；它和准入
    范围在读事务里一次读出原始台账事实（``LivePreflightFacts.materialize_execution``），读事务结束后投影
    （``project_execution_facts``）。试调各行挪到来源窗口之前时，那段时间里的历史实占由 ``occupancy_context`` 在核对时
    按各行最早开始补读。
    """
    base_refs = set(selected_refs)
    base_refs.update(operation_refs[op_id] for op_id in plan_rows)
    outside_refs = reported_since(preflight.ledger, window_start, exclude_refs=base_refs, scene="试调")
    admitted = base_refs | set(outside_refs)
    return TrialExecutionFacts(
        preflight.materialize_execution(admitted | closure_refs), frozenset(admitted), len(outside_refs)
    )


def project_execution_facts(
    facts: TrialExecutionFacts,
) -> Tuple[
    AdmittedExecutionProjections, Dict[str, Dict[str, Any]], Dict[str, ReportedExecution], Dict[str, Dict[str, Any]]
]:
    """``facts`` 的投影：(准入范围与结案闭包的全部执行投影, 准入范围的执行快照, 准入范围的已报工投影, 准入范围的台账工序行)。
    全部投影交给结案判定；快照、已报工投影与工序行只留准入范围，比较基准不变。"""
    projections = project_loaded_fact_map(facts.loaded)
    snapshots: Dict[str, Dict[str, Any]] = {}
    reported: Dict[str, ReportedExecution] = {}
    for ref, row in projections.by_ref.items():
        if ref in facts.admitted:
            snap = row.to_dict()
            snapshots[ref] = snap
            reported[ref] = reported_projection(row, snap)
    operations = {ref: row for ref, row in facts.loaded["operations"].items() if ref in facts.admitted}
    return projections, snapshots, reported, operations


def occupancy_context(live, since: datetime):
    """核对占用用的现场上下文：执行占用覆盖实际占用伸进 ``since`` 之后的全部非外协工序。

    ``since`` 是来源窗口起日零点、各有效试调行（按完工实绩固定的除外）选定安排的开始与它更早开工的有效续占尾段起点中
    最早的边界（工厂本地时间，``draft_check._occupancy_since``），由核对算出。未早于来源窗口起点时零额外查询；更早时只补读
    新增的范围外非外协历史报工：补读依赖核对的结果，在读事实那次的写入标记上另开短读事务（``LivePreflightFacts.read_at_stamp``），
    先按保护上限把关（超限当场拒绝，不读任何台账明细），再读进同一份台账的原始事实，读事务结束后投影；准入比较基准
    （``live["execution"]``）不变。
    """
    if since >= live["window_start"]:
        return live
    reported = live["execution_reported"]
    outside_count = live["outside_reported_count"]
    preflight = live["preflight_facts"]

    def read_outside():
        ledger = preflight.ledger
        extra = ledger.reader.repo.internal_operations_reported_since(
            since.isoformat(),
            exclude_refs=reported,
            limit=reported_execution.MAX_WINDOW_OPERATIONS - outside_count + 1,
        )
        require_protection_window(outside_count + len(extra), "试调")
        return load_execution(ledger, extra) if extra else None

    loaded = preflight.read_at_stamp(read_outside)
    if loaded is None:
        return live
    projections = project_loaded_fact_map(loaded)
    return {
        **live,
        "execution_reported": {
            **reported,
            **{ref: reported_projection(row, row.to_dict()) for ref, row in projections.by_ref.items()},
        },
        "execution_operations": {**live["execution_operations"], **loaded["operations"]},
    }


def materialize_trial_checks(capture: ProductionFactsCapture, rows: Sequence[Mapping[str, Any]]) -> None:
    """Phase 1's last read for the trial ``rows``, in the managed live read (``LivePreflightFacts.open``) that read
    their live context (``read_live_context``, and the draft base built on it): read now the live tables its
    projection and check go on reading (``TRIAL_CHECK_TABLES``), and the calendar tables when a row is internal work
    (only internal work is estimated on the calendar or proves a shift; external work never becomes internal in a
    trial) unless the capture already holds them (read already, or served from the admitted archive production still
    matches). It only reads; ``open`` seals these facts and records their write stamp as that read ends, so the check,
    computed with no transaction open, reads nothing more from a newer database state."""
    capture.materialize(TRIAL_CHECK_TABLES)
    if any(row["original"]["operation"]["source"] == "internal" for row in rows) and not all(
        capture.holds(name) for name in _TRIAL_CALENDAR_TABLES
    ):
        capture.materialize(_TRIAL_CALENDAR_TABLES)


def open_new_draft_facts(conn) -> ContextManager[LivePreflightFacts]:
    """This read transaction's managed live read for a new draft's base (creation and refresh), under the trial source
    revisions read here once (``trial_source_state``): the production capture keeps pure ``PREFLIGHT_SOURCE_KEYS`` for
    its run archive while the domain revision stamp covers ``TRIAL_DRAFT_READ_SOURCE_KEYS``."""
    source_state = trial_source_state(conn)
    return LivePreflightFacts.open(
        conn,
        capture=ProductionFactsCapture.under_revisions(conn, source_state),
        stamp_keys=TRIAL_DRAFT_READ_SOURCE_KEYS,
        stamp_revisions=source_state,
    )


def saved_capture(conn, admission, source_state: Dict[str, int]) -> ProductionFactsCapture:
    """This transaction's capture under ``source_state``'s revisions; while they still match the admission's, each
    whole table is read from the admission's one decoded archive on its first read (``use_admitted_tables``)."""
    capture = ProductionFactsCapture.under_revisions(conn, source_state)
    capture.use_admitted_tables(admission["facts"])
    return capture


def stored_trial_scope(conn, origin, official_head: Mapping[str, Any]) -> CaptureScope:
    """The live closure a stored trial reads: the current official version's batches and the trial's own;
    ``official_head`` is that current official plan's head, point-read by the caller once in this read snapshot."""
    return scope_at_version(
        conn, official_head, extra_batch_ids=[batch["batch_id"] for batch in origin.batches.values()]
    )


def read_live_context(facts: LivePreflightFacts, origin, *, baseline, evaluated_at: datetime):
    """Read, in ``facts``' managed live read (``LivePreflightFacts.open``), live production plus the raw ledger facts of
    the trial's whole operation scope; ``project_live`` projects them into the trial's live context once that read is
    done.

    ``facts`` is bound to the trial's final live closure already (``LivePreflightFacts.bind_scope``, which bound the
    ledger scope's current plan to the newest official head that closure was read at, once); ``baseline`` is the
    trial's current official plan, taken in this transaction by the caller at that same head. Live operation
    identities are the capture's one index (``ProductionFactsCapture.operation_refs``), never a trial's
    ``refs_by_op_id`` view that may carry archived entries of members gone since. The current official plan is read
    through its active chassis (``chassis``, ``active_chassis_scope``). The trial's batches here (``trial_batch_ids``)
    are the source batches still under their permanent refs: a batch deleted since, even one rebuilt under the same
    number, is not the trial's, so the rebuilt one's work joins no closeout of it. The execution of every operation the
    closeout of the trial's and the chassis's batches covers (``closeout_by_batch``, ``plan_closeout.closeout_scope``)
    is read here once with the trial's admitted scope (``read_execution_facts``).
    """
    start = origin.source.dates.start
    chassis = facts.active_chassis_scope(baseline["version"] or 0)
    live_refs = facts.refs
    trial_batch_ids = frozenset(
        batch["batch_id"] for ref, batch in origin.batches.items() if live_refs.get(("batch", batch["batch_id"])) == ref
    )
    closeout_by_batch = closeout_scope(facts.tables["BatchOperations"], trial_batch_ids, chassis.batch_ids)
    execution_facts = read_execution_facts(
        origin.operation_refs,
        chassis.plan_rows,
        closeout_operation_refs(closeout_by_batch, facts.operation_refs),
        window_start=start.isoformat(),
        operation_refs=facts.operation_refs,
        preflight=facts,
    )
    return {
        "capture": facts.capture,
        "execution_facts": execution_facts,
        "outside_reported_count": execution_facts.outside_reported_count,
        # 结案退出判定与执行准入范围的起点：来源排产起日零点。
        "window_start": start,
        "chassis": chassis,
        "closeout_by_batch": closeout_by_batch,
        "trial_batch_ids": trial_batch_ids,
        "baseline": baseline,
        "preflight_facts": facts,
        "origin": origin,
        "evaluated_at": evaluated_at,
    }


def project_live(read) -> Dict[str, Any]:
    """The trial's live context from what ``read_live_context`` read, computed in memory: the execution projections
    of the whole scope bound to its facts (``LivePreflightFacts.bind_execution``), the admitted scope's snapshots, reported
    projections and ledger operation rows, and the closeout of the trial's and the chassis's batches judged once, at the
    source run's start, for every reader of this context (``official_scope``): the trial's batches it closed out whole
    are handed on with it (``closed_out_trial_batch_ids``)."""
    preflight = read["preflight_facts"]
    projections, snapshots, reported, operations = project_execution_facts(read["execution_facts"])
    preflight.bind_execution(projections)
    scope = official_scope(
        preflight.tables["BatchOperations"],
        preflight.operation_refs,
        read["chassis"],
        projections.by_ref,
        read["window_start"],
        context_verdicts=preflight.context_verdicts,
        batches_by_id=read["capture"].index("Batches", "batch_id"),
        closeout_by_batch=read["closeout_by_batch"],
    )
    return {
        **read,
        "execution": snapshots,
        "execution_reported": reported,
        "execution_operations": operations,
        "official_scope": scope,
        "closed_out_trial_batch_ids": scope.closed_out_batch_ids & read["trial_batch_ids"],
    }
