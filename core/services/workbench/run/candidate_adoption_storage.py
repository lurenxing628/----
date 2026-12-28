"""Prove at adoption time that the archived admission still matches the live facts: the adoption's read transaction
(``read_admission_facts``) settles what its proof can settle on what it read and reads only what the rest of the proof
goes on to need; the rest of the proof runs with no transaction open (``check_admission_current``)."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, NamedTuple, Optional, Tuple, Union

from core.models.enums import RetentionReason
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_adoption import CandidateAdoptionBlocked
from core.services.execution.ledger_reader import project_loaded_fact_map
from core.services.workbench.facts.archived_calendar import planned_machine_span
from core.services.workbench.facts.calendar_inputs import CAPTURE_CALENDAR_TABLES
from core.services.workbench.facts.plan_closeout import (
    MERGED_CYCLE_SPLIT_CODE,
    OfficialScopeResult,
    closeout_exited_and_splits,
    closeout_operation_refs,
    closeout_scope,
    format_split_merged_cycle_message,
    merged_group_batch_ids,
    multi_external_batch_ids,
    official_scope,
)
from core.services.workbench.facts.run_input_codec import restore_execution_projections
from core.services.workbench.facts.work_freshness import same_work_scope

from .input import select_scope
from .jobs_facts import materialize_closure
from .reported_execution import load_execution, reported_since

#: 新鲜的两条路：现场修订与受理时全等（快路，恢复受理时的执行投影）、修订已变而工作范围未变（慢路，读整批结案闭包与
#: 范围外报工）。
MATCHED, CHANGED = "matched", "changed"

#: 同版且 plan_ref 相等时，这五张不可变版本表直接复用受理归档的行，仅活查 ``ScheduleBatchWithdrawals`` 核撤批。
_IMMUTABLE_VERSION_TABLES = (
    "ScheduleHistory",
    "Schedule",
    "ScheduleVersionBatches",
    "ScheduleDeferredOperations",
    "ScheduleFrozenSegments",
)

_BASELINE_CHANGED = "排产时的正式计划已经变了，这次没有采用，正式计划没有改动。请重新做排产检查。"
_STALE_FACTS_MESSAGE = (
    "排产之后，排产范围、报工记录、设备人员或班表有变化，这次没有采用，正式计划没有改动。请重新排产后再试。"
)


@dataclass(frozen=True)
class StaleAdmission:
    """A candidate adoption its read transaction already found stale (``read_admission_facts``): the official plan
    changed (the live official version is not the admitted one, or the same version compares unequal) or, with the
    revisions changed, its scheduling work did (``same_work_scope``). ``message`` is the refusal; ``live_version`` the
    live official version (``CaptureScope.latest_version`` of the closure the adoption's capture is bound to, 0 when
    none was adopted) and ``chassis_batch_ids`` its active chassis batches (``active_chassis_batch_ids``).
    ``closeout_by_batch`` is the whole-batch closeout closure of those still-live selected and chassis batches a merged
    external cycle can split in (``merged_group_batch_ids``) and ``closure`` its raw ledger facts the split diagnosis
    reads; no batch and None when production still matches the admission, whose checks already stopped any split, or
    when no such batch exists."""

    message: str
    live_version: int
    chassis_batch_ids: FrozenSet[str]
    closeout_by_batch: Mapping[str, List[int]]
    closure: Optional[Dict[str, Any]]


@dataclass(frozen=True)
class AdmissionReads:
    """What one fresh candidate adoption's read transaction read for the rest of its freshness proof
    (``read_admission_facts``).

    ``path`` is ``MATCHED`` or ``CHANGED``; ``baseline`` the live official plan, equal to the admitted one.
    ``closeout_by_batch`` is the closeout closure of the still-live selected batches and the current chassis;
    on ``CHANGED`` ``closure`` holds its raw ledger facts, and ``outside`` those of the operations reported outside it
    since the candidate's earliest occupancy, or ``outside_refused`` the 413 that read met (``reported_since``'s
    protection limit, or a ledger read past its row cap), honoured only after the checks that rank before it."""

    path: str
    baseline: Dict[str, Any]
    closeout_by_batch: Mapping[str, Any]
    closure: Optional[Dict[str, Any]]
    outside: Optional[Dict[str, Any]]
    outside_refused: Optional[WorkbenchCommandRejected]


class _TaskNeeds(NamedTuple):
    """What a fresh candidate's tasks need read beyond the preflight and version tables (``_task_needs``)."""

    work_calendar: bool
    downtimes: bool
    occupancy_since: datetime


def _task_needs(capture, tasks) -> _TaskNeeds:
    """One pass over the candidate's tasks: the work calendar is read when a task is internal work that is neither
    a completed actual seed nor a WIP continuation, downtime when a task plans machine time
    (``planned_machine_span``), and the earliest moment its occupancy can reach is its run start or the earliest start
    of an uncompleted internal task of positive length (the rule of ``jobs_facts.occupancy_since``)."""
    work_calendar = downtimes = False
    earliest = capture["input"].dates.start
    for task in tasks:
        reason = task["retention_reason"]
        completed = reason == RetentionReason.REPORT_PROTECTED.value
        continuation = reason == RetentionReason.WIP_CONTINUATION.value
        if task["source"] == "internal" and not completed:
            if not continuation:
                work_calendar = True
            start = task["start_time"]
            if start < task["end_time"] and start < earliest:
                earliest = start
        downtimes = (
            downtimes
            or planned_machine_span(
                task["source"], task["machine_id"], task["start_time"], task["end_time"], completed=completed
            )
            is not None
        )
    return _TaskNeeds(work_calendar, downtimes, earliest)


def _read_outside(facts, since, closure):
    """The raw ledger facts of the non-external operations reported outside ``closure`` whose actual occupancy may
    reach past ``since`` (``reported_since``), or the 413 their read met. ``(None, None)`` when there are none."""
    try:
        refs = reported_since(facts.ledger, since.isoformat(), exclude_refs=closure["operations"], scene="排产")
        return (facts.materialize_execution(refs) if refs else None), None
    except WorkbenchCommandRejected as exc:
        if exc.code != "query_too_large":
            raise
        return None, exc


def _stale_admission(
    message,
    facts,
    *,
    live_version: int,
    selected: FrozenSet[str],
    chassis_batch_ids: FrozenSet[str],
    matched: bool,
) -> StaleAdmission:
    """A stale verdict with what its split diagnosis reads. A merged external cycle splits only in a batch with a merged
    external group of at least two members (``merged_group_batch_ids``): of the still-live ``selected`` batches and the
    live chassis, only those batches' whole closeout closure and its raw ledger facts are read, the batch rows and
    frozen external records only when a batch has two external operations (``multi_external_batch_ids``). None of it
    when production still matches the admission."""
    if matched:
        return StaleAdmission(message, live_version, chassis_batch_ids, {}, None)
    operations = facts.capture.table("BatchOperations")
    external_batch_ids = multi_external_batch_ids(operations, batch_ids=selected | chassis_batch_ids)
    if not external_batch_ids:
        return StaleAdmission(message, live_version, chassis_batch_ids, {}, None)
    merged_batch_ids = merged_group_batch_ids(
        operations, facts.context_verdicts, facts.capture.index("Batches", "batch_id"), batch_ids=external_batch_ids
    )
    if not merged_batch_ids:
        return StaleAdmission(message, live_version, chassis_batch_ids, {}, None)
    merged_closeout = closeout_scope(operations, merged_batch_ids, frozenset())
    closure = load_execution(facts.ledger, closeout_operation_refs(merged_closeout, facts.operation_refs))
    return StaleAdmission(message, live_version, chassis_batch_ids, merged_closeout, closure)


def read_admission_facts(
    capture, archived, *, facts, load_tasks: Callable[[], List[Dict[str, Any]]]
) -> Tuple[Union[StaleAdmission, AdmissionReads], List[Dict[str, Any]]]:
    """第一阶段，在 ``facts`` 的读事务里按序判出新鲜度，只读之后的复核还要用的事实，交出结论与候选保存的安排。
    ``facts`` 已按现场活跃闭包绑定（``LivePreflightFacts.bind_scope``），现场最新正式版本号就是这份闭包的
    （``CaptureScope.latest_version``）；``archived`` 是受理存档（``GenerationFacts``），``load_tasks`` 读候选保存的安排。

    所选批次取仍有效的（删建过的批次在这里不报 404，交给工作范围核对），在用底盘批次只按这一版批次头、撤出登记与身份判
    （``active_chassis_batch_ids``，不读本版排程行）。按序判：现场正式版本号已不是受理时的，正式计划已变，不读本版
    正式计划表；同版整份比对（``official_baseline``）不同，正式计划也已变；修订已变时（只有这时）再核一次
    ``same_work_scope``，不通过即排产工作已变。安排只在同版且正式计划全等后读一次，过期在此之前的不读。过期只读分裂
    诊断要读的（``_stale_admission``），不读预检表、日历、停机与范围外报工。新鲜时整批结案闭包取所选批次与在用底盘批次，
    读完预检表，候选有要按日历推算的安排才读日历表、有占机安排才读停机（``_task_needs``）；修订全等时只读受理时执行投影
    计算要读的台账事实，修订已变时读这份闭包与范围外报工（按候选最早占用的下界，与闭包分开读，超限按序留到复核时再拒绝）
    的台账原始事实。台账的当前正式计划就是绑定闭包时注入的这次读快照的正式头（``LivePreflightFacts.bind_scope``），
    哪条路都不再另查。"""
    live_head = facts.capture.scope.official_head
    live_version = live_head["version"]
    live_plan_ref = live_head["plan_ref"]
    batch_refs = capture["input"].settings["batch_refs"]
    wanted = set(batch_refs)
    selected = frozenset(batch_id for ref, batch_id in facts.capture.batch_ids_by_ref.items() if ref in wanted)
    if (live_version, live_plan_ref) != (archived.baseline["version"], archived.baseline["plan_ref"]):
        chassis_batch_ids = facts.capture.active_chassis_batch_ids(live_version or 0)
        return _stale_admission(
            _BASELINE_CHANGED,
            facts,
            live_version=live_version or 0,
            selected=selected,
            chassis_batch_ids=chassis_batch_ids,
            matched=False,
        ), []
    matched = facts.capture.matches_admitted(archived.archived_capture)
    if matched:
        facts.capture.use_admitted_tables(archived.archived_capture)
    for name in _IMMUTABLE_VERSION_TABLES:
        if name not in facts.capture.tables:
            facts.capture.tables[name] = archived.table(name)
    chassis_batch_ids = facts.capture.active_chassis_batch_ids(live_version or 0)
    if live_version is not None:
        live_withdrawn = frozenset(
            row["batch_ref"]
            for row in facts.capture.table("ScheduleBatchWithdrawals")
            if row["version"] == live_version
        )
        archived_withdrawn = frozenset(
            row["batch_ref"] for row in archived.table("ScheduleBatchWithdrawals") if row["version"] == live_version
        )
        if live_withdrawn != archived_withdrawn:
            return _stale_admission(
                _STALE_FACTS_MESSAGE,
                facts,
                live_version=live_version,
                selected=selected,
                chassis_batch_ids=chassis_batch_ids,
                matched=False,
            ), []
    baseline = archived.baseline
    tasks = load_tasks()
    if not matched and not same_work_scope(
        archived.archived_capture,
        facts.capture,
        baseline_version=live_version,
        batch_refs=batch_refs,
        assigned_resources=[
            (kind, task[kind + "_id"])
            for task in tasks
            for kind in ("machine", "operator")
            if task[kind + "_id"] is not None
        ],
        ready_check=capture["input"].settings["ready_check"],
    ):
        return _stale_admission(
            _STALE_FACTS_MESSAGE,
            facts,
            live_version=live_version or 0,
            selected=selected,
            chassis_batch_ids=chassis_batch_ids,
            matched=False,
        ), []
    closeout_by_batch = closeout_scope(facts.capture.table("BatchOperations"), selected, chassis_batch_ids)
    facts.materialize_preflight()
    needs = _task_needs(capture, tasks)
    facts.capture.materialize(
        (
            *(CAPTURE_CALENDAR_TABLES if needs.work_calendar else ()),
            *(("MachineDowntimes",) if needs.downtimes else ()),
        )
    )
    if matched:
        execution = archived.execution_archive
        facts.materialize_ledger_facts(operation_refs=execution.by_ref, resource_refs=execution.resource_refs())
        return AdmissionReads(MATCHED, baseline, closeout_by_batch, None, None, None), tasks
    closure = materialize_closure(facts, closeout_by_batch)
    outside, refused = _read_outside(facts, needs.occupancy_since, closure)
    return AdmissionReads(CHANGED, baseline, closeout_by_batch, closure, outside, refused), tasks


def _split_conflicts(facts, splits):
    """合并外协周期分裂按冲突明细交出，每组点名它的首道成员。"""
    operation_refs = facts.operation_refs
    return [
        {
            "code": MERGED_CYCLE_SPLIT_CODE,
            "message": format_split_merged_cycle_message(split),
            "severity": "blocker",
            "batch_id": split.batch_id,
            "operation_ref": operation_refs[split.members[0][0]],
        }
        for split in splits
    ]


def _stale(facts, stale: StaleAdmission):
    """过期拒绝，附现场闭包的合并外协周期分裂明细。修订全等时现场与受理时相同，受理时的检查已拦下分裂，没有明细可报；
    没有可能分裂的批次时也没有。过期时没有读预检表，分裂只按第一阶段已读的工序表、批次行、外协冻结周期记录与在用底盘
    批次（``StaleAdmission``）算。"""
    if stale.closure is None:
        conflicts = []
    else:
        _by_batch, _exited, _candidate_batch_ids, splits = closeout_exited_and_splits(
            facts.capture.table("BatchOperations"),
            facts.operation_refs,
            project_loaded_fact_map(stale.closure).by_ref,
            baseline_version=stale.live_version,
            chassis_batch_ids=stale.chassis_batch_ids,
            context_verdicts=facts.context_verdicts,
            batches_by_id=facts.capture.index("Batches", "batch_id"),
            closeout_by_batch=stale.closeout_by_batch,
        )
        conflicts = _split_conflicts(facts, splits)
    return WorkbenchCommandRejected("snapshot_stale", stale.message, conflicts=conflicts)


def _official_scope(capture, reads: AdmissionReads, *, facts, projections) -> OfficialScopeResult:
    """这次采用唯一一次的正式范围判定：现场正式计划的在用底盘上，按 ``projections`` 在受理起日判整批结案与合并外协
    周期分裂（``official_scope``），业务准备直接复用（``prepare_business_input`` 的 ``admitted_official_scope``）。"""
    return official_scope(
        facts.tables["BatchOperations"],
        facts.operation_refs,
        facts.active_chassis_scope(reads.baseline["version"] or 0),
        projections,
        capture["input"].dates.start,
        context_verdicts=facts.context_verdicts,
        batches_by_id=facts.capture.index("Batches", "batch_id"),
        closeout_by_batch=reads.closeout_by_batch,
    )


def check_admission_current(capture, archived, reads: Union[StaleAdmission, AdmissionReads], *, facts):
    """第二阶段，不开事务：``archived`` 是 ``capture`` 的受理存档，``reads`` 是 ``read_admission_facts`` 在采用读事务里判出的
    结论与读完的现场事实。按序复核：

    1. 第一阶段判为正式计划已变或排产工作已变的，按过期拒绝并附现场分裂明细；
    2. 修订全等（快路）直接恢复受理时的执行投影，它绑定的计划必须是这份正式计划；否则（慢路，``same_work_scope`` 已在
       第一阶段通过）投影整批结案闭包并在它上面判一次正式范围，有合并外协周期分裂即按过期拒绝并附明细，然后兑现范围外
       报工的超限拒绝或并入它的投影，让后续处置与约束复核（含范围外实占）都按现场事实算。慢路的投影读自同一读快照的
       台账，它绑定的计划就是这份正式计划的头（``LivePreflightFacts.bind_scope``）。

    交出正式计划、执行投影、所选范围与正式范围（``_official_scope``）。范围外报工都是闭包外批次的非外协工序，结案与
    分裂只看闭包批次的工序，所以慢路的正式范围按闭包投影判即与并入后的相同；快路的分裂照旧由业务准备拒绝。
    """
    if isinstance(reads, StaleAdmission):
        raise _stale(facts, reads)
    baseline = reads.baseline
    batch_refs = capture["input"].settings["batch_refs"]
    if reads.path == MATCHED:
        projections = restore_execution_projections(archived.execution_archive)
        _require_official_baseline(baseline, projections)
        official = _official_scope(capture, reads, facts=facts, projections=projections.by_ref)
        return baseline, projections, select_scope(facts, batch_refs), official

    selection = select_scope(facts, batch_refs)
    closure = project_loaded_fact_map(reads.closure)
    official = _official_scope(capture, reads, facts=facts, projections=closure.by_ref)
    if official.split_merged_cycles:
        raise WorkbenchCommandRejected(
            "snapshot_stale", _STALE_FACTS_MESSAGE, conflicts=_split_conflicts(facts, official.split_merged_cycles)
        )
    if reads.outside_refused is not None:
        raise reads.outside_refused
    projections = closure if reads.outside is None else closure.merged(project_loaded_fact_map(reads.outside))
    return baseline, projections, selection, official


def _require_official_baseline(baseline, projections):
    """恢复的受理时执行投影绑定的计划就是现场这份正式计划（跨归档的一致性）。"""
    if not projections.by_ref:
        return
    identity = projections.plan_identity
    if baseline["version"] is None:
        if identity is not None:
            raise CandidateAdoptionBlocked(
                "empty_baseline_inconsistent",
                "系统里还没有正式计划，但报工记录上挂着计划编号，对不上，不能采用。请联系维护人员核对。",
            )
        return
    if (
        not isinstance(identity, dict)
        or identity.get("plan_ref") != baseline["plan_ref"]
        or identity.get("version") != baseline["version"]
        or identity.get("kind") != "official"
        or identity.get("is_current_official") is not True
        or identity.get("completeness") != "complete"
    ):
        raise CandidateAdoptionBlocked(
            "baseline_not_current_official", "排产时对照的那份计划已经不是当前正式计划，不能采用。请重新做排产检查。"
        )
