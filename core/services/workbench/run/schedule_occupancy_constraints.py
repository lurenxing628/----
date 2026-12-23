"""Pure in-memory resource occupancy collection and a trial draft's occupancy."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import (
    TYPE_CHECKING,
    AbstractSet,
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
    cast,
)

from core.infrastructure.wire_codec import (
    OCC_ROLE_ACTUAL,
    OCC_ROLE_OUTSIDE_ACTUAL,
    OCC_ROLE_OUTSIDE_PLANNED,
    OCC_ROLE_TRIAL_ACTUAL,
    OCC_ROLE_TRIAL_PLANNED,
)
from core.models.schedule_arrangement import is_point_work
from core.shared.local_datetime import datetime_to_us

from .schedule_row_constraints import COMPLETED_ACTUAL, Segment, TrialIntervals, TrialRowFacts

if TYPE_CHECKING:
    from core.models.workbench_execution import ProductionReport
    from core.services.execution.projection import ParsedReportSegment, ReportTimeline

#: 草稿核对去重后的占用问题上限：超过即整次拒绝，不截断冲突（内核 ``MaxOccupancyIssues``）。
MAX_OCCUPANCY_ISSUES = 50000
#: 现场资源 ``(kind, 业务键)`` 上释放未知或实际占用时间不完整的工序。
_Holders = Dict[Tuple[str, Any], Set[str]]
_KINDS = ("machine", "operator")


class OccupiedSegment(NamedTuple):
    """一段占用：工序 ``operation_ref`` 在 ``[start_us, end_us)``（整数微秒）占它的设备与人员（业务键，缺的一侧不占）；
    试调行的段带 ``task_ref``，``role`` 是它在试调占用扫描里的角色（线上 ``OCC_ROLE_*``）。"""

    start_us: int
    end_us: int
    operation_ref: str
    task_ref: Optional[str]
    role: int
    machine_id: Optional[str]
    operator_id: Optional[str]


class ReleaseCheck(NamedTuple):
    """一条自制试调行当前侧要用、仍在现场的设备与人员（业务键，缺的一侧不核），至少一样上有释放未知或实际占用时间
    不完整的持有者，核它们的释放与实际占用时间。"""

    task_ref: str
    operation_ref: str
    machine_id: Optional[str]
    operator_id: Optional[str]


class DraftOccupancy(NamedTuple):
    """一次草稿核对的资源占用：``segments`` 按落进资源的先后排（同一段先设备后人员；试调行一段也不占时为空），
    ``release_holders`` / ``interval_holders`` 是现场资源 ``(kind, 业务键)`` 上释放未知、实际占用时间不完整的工序，
    ``checks`` 是逐行要核的资源（只发核对资源上有持有者的行），``resource_unknown`` 表示有报工的实际设备人员缺填或已
    不在现场。重叠、释放与上限的裁定都在内核（``EVAL_MODE_VALIDATE_ONLY``）。"""

    segments: List[OccupiedSegment]
    release_holders: _Holders
    interval_holders: _Holders
    checks: List[ReleaseCheck]
    resource_unknown: bool


def draft_occupancy(
    rows: Sequence[Mapping[str, Any]],
    live: Mapping[str, Any],
    *,
    active_refs: AbstractSet[str],
    trial_intervals: TrialIntervals,
    chassis_rows: Mapping[int, Mapping[str, Any]],
    chassis_facts: Mapping[int, Any],
    continuation_tails: Mapping[int, Segment],
    since: datetime,
) -> DraftOccupancy:
    """A trial draft's resource occupancy for its kernel check.

    Each of ``rows`` occupies what its current side settled (``TrialIntervals.rows``); ``active_refs`` are their
    operation refs (``TrialEvaluation.active_refs``). ``chassis_rows`` is the newest official plan's active chassis rows
    by operation (``ActiveChassis.plan_rows``): the arrangements outside ``rows`` still occupy resources only while they
    stay in the chassis, a continuation by the effective tail of the same ``continuation_tails`` the rows were settled
    on (``ExecutionAnchors.continuation_tails``), by the dispositions ``chassis_facts``
    (``ExecutionAnchors.chassis_execution_facts``). ``live`` is the check's live context whose execution covers every
    actual occupancy reaching past ``since`` (``trial.facts.occupancy_context``)."""
    internal = [
        (row, trial_intervals.rows[row["operation_ref"]])
        for row in rows
        if row["original"]["operation"]["source"] == "internal"
    ]
    reported = live["execution_reported"]
    ids = live["preflight_facts"].entity_keys_by_ref
    segments: List[OccupiedSegment] = []
    placed = _trial_occupancy(segments, internal, ids)
    # 内核只拿试调段配对：试调行一段也不占（纯外协、无历史实占的零工时点）时，范围外底盘与其余真实生产的占用无段可撞，不扫。
    if segments:
        _outside_occupancy(
            segments, placed, active_refs, live, reported, ids, chassis_rows, chassis_facts, continuation_tails
        )
    release, unproven, resource_unknown = _execution_occupancy(
        segments, live["execution_operations"], reported, ids, since, placed, chassis_facts
    )
    # 释放核对只在行要用的现场资源上有持有者时才报得出问题，其余行不发（没有持有者时一行也不发）。
    held = release.keys() | unproven.keys()
    checks: List[ReleaseCheck] = []
    if held:
        for row, facts in internal:
            machine_id, operator_id = (
                ids.get((kind, ref)) for kind, ref in zip(_KINDS, facts.current.checked_resources)
            )
            if ("machine", machine_id) in held or ("operator", operator_id) in held:
                checks.append(ReleaseCheck(row["task_ref"], row["operation_ref"], machine_id, operator_id))
    return DraftOccupancy(segments, release, unproven, checks, resource_unknown)


def _report_resources(report: ProductionReport) -> Tuple[Optional[str], Optional[str]]:
    return report.actual_machine_ref, report.actual_operator_ref


def _hold_resources(
    ref: str,
    segments: Sequence[ParsedReportSegment],
    held: Iterable[Tuple[Optional[str], Optional[str]]],
    ids: Mapping[Tuple[str, Any], Any],
    holders: _Holders,
) -> bool:
    """``held`` 各 ``(machine_ref, operator_ref)`` 里仍在现场（``ids``）的资源记 ``ref`` 为持有者；``segments`` 里有报工的
    实际设备人员缺填或已不在现场时返回真（资源未知）。"""
    for resources in held:
        for key in zip(_KINDS, resources):
            if key in ids:
                holders[key[0], ids[key]].add(ref)
    return any(key not in ids for seg in segments for key in zip(_KINDS, _report_resources(seg.report)))


def _record_completed(
    ref: str,
    point: bool,
    timeline: ReportTimeline,
    since: datetime,
    ids: Mapping[Tuple[str, Any], Any],
    unproven: _Holders,
) -> bool:
    """整道完工：止于 ``since`` 后、不是合法零工时点的报工核现场资源，零时长报工所在记实际占用时间不完整。"""
    # 整道完工的每条报工都填了实际起止（``REQUIRED_FIELDS``）且完工不早于开工，零时长段就是点。
    checked = [
        seg
        for seg in timeline.segments
        if cast(datetime, seg.end) > since
        and not (point and seg.is_point and seg.report.effective_processing_hours == 0)
    ]
    return _hold_resources(
        ref, checked, [_report_resources(seg.report) for seg in checked if seg.is_point], ids, unproven
    )


def _record_unreleased(
    ref: str,
    timeline: ReportTimeline,
    ids: Mapping[Tuple[str, Any], Any],
    release: _Holders,
) -> bool:
    """未整道完工、也没有已知释放处置：全部报工核现场资源，释放未知只记仍持有它的资源，即未填完工的各报工所在，都已
    填完工时为末段所在（``ReportTimeline.actual_resources``）；已闭合换走的设备人员只留历史实占段。"""
    unclosed = [_report_resources(seg.report) for seg in timeline.segments if seg.end is None]
    return _hold_resources(ref, timeline.segments, unclosed if unclosed else [timeline.actual_resources], ids, release)


def _execution_occupancy(
    segments: List[OccupiedSegment],
    operations: Mapping[str, Mapping[str, Any]],
    reported: Mapping[str, Any],
    ids: Mapping[Tuple[str, Any], Any],
    since: datetime,
    placed: AbstractSet[str],
    chassis_facts: Mapping[int, Any],
) -> Tuple[_Holders, _Holders, bool]:
    """现场自制报工扫一遍：试调行有占用段（``segments`` 非空）时，未入 ``placed`` 的工序补入历史正时长实占段；底盘处置
    已知释放（续占/暂停）的不再核，其余整道完工的核实际占用时间（``_record_completed``），未完工的按仍持有的资源阻断
    释放未知（``_record_unreleased``）。返回两类持有者与是否有资源未知的报工。"""
    release: _Holders = defaultdict(set)
    unproven: _Holders = defaultdict(set)
    resource_unknown = False
    disposed_refs = {
        cast(str, fact.ledger_operation_ref)
        for fact in chassis_facts.values()
        if fact.disposition_kind in ("continuation", "paused")
    }
    for ref, parsed in reported.items():
        execution = parsed.execution
        if execution["execution_state"] == "unreported":
            continue
        op = operations[ref]
        if op["source"] == "external":
            continue
        if segments and ref not in placed and parsed.segments:
            _occupy_segments(segments, parsed.segments, ids, ref, None, OCC_ROLE_ACTUAL)
        if ref in disposed_refs:
            continue
        if execution["execution_state"] == "complete":
            point = is_point_work(op["source"], op["setup_us"], op["unit_us"], execution["target_quantity"])
            unknown = _record_completed(ref, point, parsed.timeline, since, ids, unproven)
        else:
            unknown = _record_unreleased(ref, parsed.timeline, ids, release)
        resource_unknown = resource_unknown or unknown
    return release, unproven, resource_unknown


def _occupy_segments(
    segments: List[OccupiedSegment],
    occupied: Iterable[Tuple[datetime, datetime, Any, Any]],
    ids: Mapping[Tuple[str, Any], Any],
    operation: str,
    task: Optional[str],
    role: int,
) -> None:
    """占用段逐段落桶：每段按自己的永久资源编号分别认现场设备、人员（``ids``）；编号已不在现场的资源不占，
    同段仍在现场的另一种资源照常占用。"""
    for start, end, machine_ref, operator_ref in occupied:
        _occupy(
            segments,
            datetime_to_us(start),
            datetime_to_us(end),
            ids.get(("machine", machine_ref)),
            ids.get(("operator", operator_ref)),
            operation,
            task,
            role,
        )


def _occupy_outside_wip(
    segments: List[OccupiedSegment],
    placed: Set[str],
    ref: str,
    row: Mapping[str, Any],
    parsed: Any,
    ids: Mapping[Tuple[str, Any], Any],
    fact: Any,
    tail: Optional[Segment],
    *,
    release_planned: bool,
) -> None:
    if tail is not None:
        for seg_start, seg_end, m_id, o_id in fact.execution_resource_segments:
            _occupy(
                segments,
                datetime_to_us(seg_start),
                datetime_to_us(seg_end),
                m_id,
                o_id,
                ref,
                None,
                OCC_ROLE_OUTSIDE_ACTUAL,
            )
        _occupy_segments(segments, (tail,), ids, ref, None, OCC_ROLE_OUTSIDE_PLANNED)
        placed.add(ref)
        return
    if fact is not None and fact.disposition_kind == "paused":
        for seg_start, seg_end, m_id, o_id in fact.execution_resource_segments:
            _occupy(
                segments,
                datetime_to_us(seg_start),
                datetime_to_us(seg_end),
                m_id,
                o_id,
                ref,
                None,
                OCC_ROLE_OUTSIDE_ACTUAL,
            )
        placed.add(ref)
        if (
            not row["is_point_event"]
            and not release_planned
            and row["start_us"] >= datetime_to_us(fact.pause_release_at)
            and row["pause_ref"] == fact.open_pause_ref
        ):
            _occupy(
                segments,
                row["start_us"],
                row["end_us"],
                row["machine_id"],
                row["operator_id"],
                ref,
                None,
                OCC_ROLE_OUTSIDE_PLANNED,
            )
        return
    if parsed.segments:
        _occupy_segments(segments, parsed.segments, ids, ref, None, OCC_ROLE_OUTSIDE_ACTUAL)
        placed.add(ref)


def _outside_occupancy(
    segments: List[OccupiedSegment],
    placed: Set[str],
    active_refs: AbstractSet[str],
    live: Mapping[str, Any],
    reported: Mapping[str, Any],
    ids: Mapping[Tuple[str, Any], Any],
    chassis_rows: Mapping[int, Mapping[str, Any]],
    chassis_facts: Mapping[int, Any],
    tails: Mapping[int, Segment],
) -> None:
    """在用底盘非试调自制工序的占用：完工认实绩，续占认历史+有效尾段（``tails``，与试调行同一份），暂停认历史与同一次
    暂停的正式余段，未开工留原预约；参与本次试调、无试调行且本次明确待料的工序（``TrialOrigin.released_deferred_refs``）
    释放旧正式计划预约、保留已报实绩。"""
    refs = live["preflight_facts"].operation_refs
    operations = live["execution_operations"]
    released = live["origin"].released_deferred_refs
    for op_id, row in chassis_rows.items():
        ref = refs[op_id]
        if ref in active_refs or operations[ref]["source"] == "external":
            continue
        parsed = reported[ref]
        state = parsed.execution["execution_state"]
        if state == "complete":
            _occupy_segments(segments, parsed.segments, ids, ref, None, OCC_ROLE_OUTSIDE_ACTUAL)
            placed.add(ref)
        elif state in ("started", "partial"):
            _occupy_outside_wip(
                segments,
                placed,
                ref,
                row,
                parsed,
                ids,
                chassis_facts.get(op_id),
                tails.get(op_id),
                release_planned=ref in released,
            )
        elif not row["is_point_event"] and ref not in released:
            _occupy(
                segments,
                row["start_us"],
                row["end_us"],
                row["machine_id"],
                row["operator_id"],
                ref,
                None,
                OCC_ROLE_OUTSIDE_PLANNED,
            )


def _occupy(
    segments: List[OccupiedSegment],
    start_us: int,
    end_us: int,
    machine_id: Any,
    operator_id: Any,
    operation: str,
    task: Optional[str],
    role: int,
) -> None:
    """一段占用落进它的设备、人员；没有现场编号的资源不占，两样都没有的段不占任何资源。"""
    if machine_id is not None or operator_id is not None:
        segments.append(OccupiedSegment(start_us, end_us, operation, task, role, machine_id, operator_id))


def _trial_occupancy(
    segments: List[OccupiedSegment],
    internal: Sequence[Tuple[Mapping[str, Any], TrialRowFacts]],
    ids: Mapping[Tuple[str, Any], Any],
) -> Set[str]:
    """自制试调行按当前侧定型的占用（``TrialSide.segments``：普通预约是安排跨度，在制续占是有效尾段），每段按段上的
    永久资源编号落桶；返回已放过实际段的工序（``placed``）。"""
    placed: Set[str] = set()
    for row, facts in internal:
        ref, current = row["operation_ref"], facts.current
        if current.role == COMPLETED_ACTUAL:
            placed.add(ref)
            _occupy_segments(segments, current.segments, ids, ref, row["task_ref"], OCC_ROLE_TRIAL_ACTUAL)
        else:
            if current.history_segments:
                placed.add(ref)
                _occupy_segments(segments, current.history_segments, ids, ref, row["task_ref"], OCC_ROLE_TRIAL_ACTUAL)
            _occupy_segments(segments, current.segments, ids, ref, row["task_ref"], OCC_ROLE_TRIAL_PLANNED)
    return placed
