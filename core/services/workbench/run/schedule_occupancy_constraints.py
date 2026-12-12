"""Pure in-memory resource occupancy collection and sweep-line overlap checks."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from heapq import heappop, heappush
from typing import (
    TYPE_CHECKING,
    AbstractSet,
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    cast,
)

from core.algorithm_contracts.schedule_point_evidence import is_point_work
from core.models.workbench_trial import issue, reject
from core.shared.local_datetime import row_interval

from .schedule_row_constraints import COMPLETED_ACTUAL, Segment, TrialIntervals, TrialRowFacts

if TYPE_CHECKING:
    from core.models.workbench_execution import ProductionReport
    from core.services.execution.projection import ParsedReportSegment, ReportTimeline
    from core.services.scheduler.run.schedule_input_contracts import ExecutionGuardState

MAX_OCCUPANCY_ISSUES = 50000
#: 历史实占的角色：已完工的试调行、当前正式计划里已完工的范围外工序、其余已完工的真实生产。它们彼此重叠
#: （例如一人看几台设备）是现场真实发生过的，报工侧也不拦，试调核对不在它们之间配对。
_ACTUAL_ROLES = frozenset({"trial_actual", "outside_actual", "actual"})
_OccupiedEntry = Tuple[datetime, datetime, Any, Optional[str], Optional[str]]
_OccupiedMap = Dict[Tuple[str, Any], List[_OccupiedEntry]]
#: 资源 ``(kind, ref)`` 上释放未知或实际占用时间不完整的工序。
_Holders = Dict[Tuple[str, Any], Set[str]]
_KINDS = ("machine", "operator")


@dataclass(frozen=True)
class ResourceOverlapConflict:
    op_id: int
    resource_kind: str
    resource_id: str
    other_start: datetime
    other_end: datetime
    other_op_id: int
    other_is_history: bool


def find_held_occupancy_conflicts(
    held_seeds: Sequence[Mapping[str, Any]],
    actual_timelines: Mapping[Tuple[str, str], Sequence[Tuple[datetime, datetime, int]]],
) -> Dict[int, ResourceOverlapConflict]:
    """扫描自制正时长保留安排与已知历史实占的重叠，返回每道冲突保留工序的首个冲突（跳过计划互撞）。"""
    if not held_seeds or not actual_timelines:
        return {}
    planned_by_key: Dict[Tuple[str, str], List[Tuple[datetime, datetime, int]]] = defaultdict(list)
    for seed in held_seeds:
        if seed["source"] != "internal" or seed["start_time"] >= seed["end_time"]:
            continue
        op_id, start, end = seed["op_id"], seed["start_time"], seed["end_time"]
        for kind in ("machine_id", "operator_id"):
            res_id = seed[kind]
            if res_id is not None and (kind, res_id) in actual_timelines:
                planned_by_key[kind, res_id].append((start, end, op_id))
    if not planned_by_key:
        return {}
    conflicts: Dict[int, ResourceOverlapConflict] = {}
    for (kind, resource_id), planned in sorted(planned_by_key.items()):
        events = sorted(
            (*((s, e, oid, False) for s, e, oid in planned),
             *((s, e, oid, True) for s, e, oid in actual_timelines[kind, resource_id]))
        )
        history_latest: Optional[Tuple[datetime, datetime, int]] = None
        active: Dict[int, int] = {}
        expiry: List[Tuple[datetime, int]] = []
        for idx, (start, end, op_id, is_history) in enumerate(events):
            while expiry and expiry[0][0] <= start:
                active.pop(heappop(expiry)[1], None)
            if is_history:
                for p_idx, p_op_id in list(active.items()):
                    if p_op_id != op_id:
                        conflicts[p_op_id] = ResourceOverlapConflict(p_op_id, kind, resource_id, start, end, op_id, True)
                        active.pop(p_idx, None)
                if history_latest is None or end > history_latest[0]:
                    history_latest = (end, start, op_id)
            elif op_id not in conflicts:
                if history_latest is not None and history_latest[0] > start and history_latest[2] != op_id:
                    conflicts[op_id] = ResourceOverlapConflict(
                        op_id, kind, resource_id, history_latest[1], history_latest[0], history_latest[2], True,
                    )
                else:
                    active[idx] = op_id
                    heappush(expiry, (end, idx))
    return conflicts


def collect_resource_segments(
    rows: Sequence[Any],
    execution_guard: ExecutionGuardState,
) -> Dict[Tuple[str, str], Tuple[Tuple[datetime, datetime, int, bool], ...]]:
    """候选各行与历史实占按资源排好的正时段 ``(开始, 结束, 工序, 是否历史实占)``。

    全部历史实占（完工、续占与暂停的历史段及自统一 ``occupancy_since`` 读入的范围外实占）已收录在
    ``execution_guard.execution_resource_segments``；非 ``execution_completed_op_ids`` 的候选行
    （含续占尾段与暂停余段，开放段只属于尾段）进入计划时间轴。
    """
    completed = execution_guard.execution_completed_op_ids
    timelines: Dict[Tuple[str, str], List[Tuple[datetime, datetime, int, bool]]] = defaultdict(
        list,
        {
            key: [(start, end, op_id, True) for start, end, op_id in segments]
            for key, segments in execution_guard.execution_resource_segments.items()
        },
    )
    for row in rows:
        if row.source == "internal" and row.start_time < row.end_time and row.op_id not in completed:
            span = (row.start_time, row.end_time, row.op_id, False)
            timelines["machine_id", row.machine_id].append(span)
            timelines["operator_id", row.operator_id].append(span)
    return {key: tuple(sorted(intervals)) for key, intervals in timelines.items()}


def resource_overlap_issue(
    resource_segments: Mapping[Tuple[str, str], Sequence[Tuple[datetime, datetime, int, bool]]]
) -> Optional[Dict[str, Any]]:
    """候选新安排与历史实占重叠、或新安排彼此重叠时拦下；历史实占彼此重叠（如一人看两台设备）与端点相接合法，
    与试调核对同一口径。

    每个资源的正时段已按开始排好，依次记住此前计划段与历史段各自的最晚结束：任一段开始早于此前计划段的最晚结束，
    或计划段开始早于此前历史段的最晚结束，就是一处涉及计划的严格重叠。
    """
    for segments in resource_segments.values():
        planned_end = history_end = datetime.min
        for start, end, _op_id, is_history in segments:
            if planned_end > start or (not is_history and history_end > start):
                return {
                    "code": "candidate_resource_overlap",
                    "message": "候选内设备或人员安排重叠，不能正式采用。",
                }
            if is_history:
                history_end = max(history_end, end)
            else:
                planned_end = max(planned_end, end)
    return None


def _scan_single_resource(
    kind: str, raw_intervals: Sequence[_OccupiedEntry], add_issue: Callable[[Dict[str, Any]], None],
) -> None:
    intervals = sorted(raw_intervals, key=lambda value: (value[0], value[1]))
    active: Dict[int, Tuple[Any, Optional[str], Optional[str]]] = {}
    planned: Dict[int, Tuple[Any, Optional[str], Optional[str]]] = {}
    trial: Dict[int, Tuple[Any, str, Optional[str]]] = {}
    trial_planned: Dict[int, Tuple[Any, str, Optional[str]]] = {}
    expiry: List[Tuple[datetime, int]] = []
    for index, (start, end, operation, task, role) in enumerate(intervals):
        while expiry and expiry[0][0] <= start:
            _, expired = heappop(expiry)
            active.pop(expired)
            planned.pop(expired, None)
            trial.pop(expired, None)
            trial_planned.pop(expired, None)
        is_actual = role in _ACTUAL_ROLES
        # 按到达段性质精确择桶：试调预约查全量、试调实绩只查预约、范围外预约只查试调、范围外实绩只查试调预约。
        if task is not None:
            for other_operation, other_task, other_role in (planned if is_actual else active).values():
                if operation != other_operation:
                    _pair_issues(kind, task, role, other_task, other_role, add_issue)
            trial_entry = (operation, task, role)
            active[index] = trial[index] = trial_entry
            if not is_actual:
                planned[index] = trial_planned[index] = trial_entry
        else:
            for other_operation, other_task, other_role in (trial_planned if is_actual else trial).values():
                if operation != other_operation:
                    _pair_issues(kind, other_task, other_role, None, role, add_issue)
            entry = (operation, None, role)
            active[index] = entry
            if not is_actual:
                planned[index] = entry
        heappush(expiry, (end, index))


def _pair_issues(
    kind: str,
    task: str,
    role: Optional[str],
    other_task: Optional[str],
    other_role: Optional[str],
    add_issue: Callable[[Dict[str, Any]], None],
) -> None:
    """试调行 ``task`` 与另一段占用重叠（二者不都是历史实占）。``other_task`` 为空时另一段是范围外占用或真实生产。

    可调试调行撞上历史实占，同时是安排重叠与真实生产资源占用重叠（只撞其余真实生产的，只算后者）；
    已完工的试调行撞上未完工的范围外预留，照常是安排重叠。
    """
    if other_task is None:
        held = other_role
        if held != "actual":
            add_issue(issue(kind + "_overlap", "设备安排重叠。" if kind == "machine" else "人员安排重叠。", task, None))
        if held in ("outside_actual", "actual"):
            add_issue(issue("execution_resource_overlap", "安排与真实生产资源占用重叠。", task))
        return
    add_issue(issue(kind + "_overlap", "设备安排重叠。" if kind == "machine" else "人员安排重叠。", task, other_task))
    if "trial_actual" in (role, other_role):
        add_issue(issue("execution_resource_overlap", "安排与真实生产资源占用重叠。",
                        task if role is None else other_task))


def scan_resource_overlaps(
    occupied: Mapping[Tuple[str, Any], Sequence[_OccupiedEntry]], add_issue: Callable[[Dict[str, Any]], None],
) -> None:
    for (kind, _), raw_intervals in occupied.items():
        if (
            len(raw_intervals) > 1
            and any(task is not None for _, _, _, task, _ in raw_intervals)
            and any(role not in _ACTUAL_ROLES for _, _, _, _, role in raw_intervals)
        ):
            _scan_single_resource(kind, raw_intervals, add_issue)


def collect_occupancy_issues(
    rows: Sequence[Mapping[str, Any]],
    live: Mapping[str, Any],
    *,
    active_refs: AbstractSet[str],
    trial_intervals: TrialIntervals,
    chassis_rows: Mapping[int, Mapping[str, Any]],
    since: datetime,
) -> List[Dict[str, Any]]:
    """Collect resource occupancy, overlap and unproven-release blockers, each once: every one of them is an ``issue``
    whose code fixes its message and severity, so its code and the tasks it names identify it.

    Each of ``rows`` occupies what its current side settled (``TrialIntervals.rows``); ``active_refs`` are their
    operation refs (``TrialEvaluation.active_refs``). ``chassis_rows`` is the newest official plan's active chassis rows
    by operation (``ActiveChassis.plan_rows``): the arrangements outside ``rows`` still occupy resources only while they
    stay in the chassis, a continuation by the effective tail of the same ``live["continuation_tails"]`` the rows were
    settled on (``ExecutionAnchors.continuation_tails``)."""
    found: Dict[Tuple[str, Any], Dict[str, Any]] = {}

    def add(item: Dict[str, Any]) -> None:
        task_ref = item.get("task_ref")
        related_ref = item.get("related_task_ref")
        pair_key: Any = (
            frozenset((task_ref, related_ref))
            if task_ref is not None and related_ref is not None
            else (task_ref, related_ref)
        )
        key = (item["code"], pair_key)
        if key not in found:
            found[key] = item
            if len(found) > MAX_OCCUPANCY_ISSUES:
                reject("validation_too_large", "真实冲突数量超过50000条，本次没有截断冲突或提交调整。", 413)

    internal = [
        (row, trial_intervals.rows[row["operation_ref"]])
        for row in rows
        if row["original"]["operation"]["source"] == "internal"
    ]
    reported = live["execution_reported"]
    chassis_facts = live["chassis_execution_facts"]
    ids = live["preflight_facts"].entity_keys_by_ref
    occupied, placed = _trial_intervals(internal, ids)
    _outside_intervals(occupied, placed, active_refs, live, reported, ids, chassis_rows, chassis_facts)
    release, unproven = _execution_occupancy(
        occupied, live["execution_operations"], reported, ids, since, placed, chassis_facts, add
    )
    scan_resource_overlaps(occupied, add)
    _unproven_issues(internal, release, unproven, add)
    return list(found.values())


def _report_resources(report: ProductionReport) -> Tuple[Optional[str], Optional[str]]:
    return report.actual_machine_ref, report.actual_operator_ref


def _hold_resources(
    ref: str, segments: Sequence[ParsedReportSegment], held: Iterable[Tuple[Optional[str], Optional[str]]],
    ids: Mapping[Tuple[str, Any], Any], holders: _Holders, add_issue: Callable[[Dict[str, Any]], None],
) -> None:
    """``segments`` 里有报工的实际设备人员缺填或已不在现场（``ids``）时报资源未知；``held`` 各 ``(machine_ref,
    operator_ref)`` 里仍在现场的资源记 ``ref`` 为持有者。"""
    if any(key not in ids for seg in segments for key in zip(_KINDS, _report_resources(seg.report))):
        add_issue(_resource_unknown())
    for resources in held:
        for key in zip(_KINDS, resources):
            if key in ids:
                holders[key].add(ref)


def _record_completed(
    ref: str, point: bool, timeline: ReportTimeline, since: datetime, ids: Mapping[Tuple[str, Any], Any],
    unproven: _Holders, add_issue: Callable[[Dict[str, Any]], None],
) -> None:
    """整道完工：止于 ``since`` 后、不是合法零工时点的报工核现场资源，零时长报工所在记实际占用时间不完整。"""
    # 整道完工的每条报工都填了实际起止（``REQUIRED_FIELDS``）且完工不早于开工，零时长段就是点。
    checked = [seg for seg in timeline.segments if cast(datetime, seg.end) > since
               and not (point and seg.is_point and seg.report.effective_processing_hours == 0)]
    _hold_resources(ref, checked, [_report_resources(seg.report) for seg in checked if seg.is_point], ids, unproven,
                    add_issue)


def _record_unreleased(
    ref: str, timeline: ReportTimeline, ids: Mapping[Tuple[str, Any], Any], release: _Holders,
    add_issue: Callable[[Dict[str, Any]], None],
) -> None:
    """未整道完工、也没有已知释放处置：全部报工核现场资源，释放未知只记仍持有它的资源，即未填完工的各报工所在，都已
    填完工时为末段所在（``ReportTimeline.actual_resources``）；已闭合换走的设备人员只留历史实占段。"""
    unclosed = [_report_resources(seg.report) for seg in timeline.segments if seg.end is None]
    _hold_resources(ref, timeline.segments, unclosed if unclosed else [timeline.actual_resources], ids, release,
                    add_issue)


def _execution_occupancy(
    occupied: _OccupiedMap, operations: Mapping[str, Mapping[str, Any]], reported: Mapping[str, Any],
    ids: Mapping[Tuple[str, Any], Any], since: datetime, placed: AbstractSet[str],
    chassis_facts: Mapping[int, Any], add_issue: Callable[[Dict[str, Any]], None],
) -> Tuple[_Holders, _Holders]:
    """现场自制报工扫一遍：未入 ``placed`` 的工序补入历史正时长实占段；底盘处置已知释放（续占/暂停）的不再核，其余
    整道完工的核实际占用时间（``_record_completed``），未完工的按仍持有的资源阻断释放未知（``_record_unreleased``）。"""
    release: _Holders = defaultdict(set)
    unproven: _Holders = defaultdict(set)
    disposed_refs = {
        fact.ledger_operation_ref
        for fact in chassis_facts.values()
        if fact.disposition_kind in ("continuation", "paused") and fact.ledger_operation_ref is not None
    }
    for ref, parsed in reported.items():
        execution = parsed.execution
        if execution["execution_state"] == "unreported":
            continue
        op = operations[ref]
        if op["source"] == "external":
            continue
        if ref not in placed and parsed.segments:
            _occupy_segments(occupied, parsed.segments, ids, ref, None, "actual")
        if ref in disposed_refs:
            continue
        if execution["execution_state"] == "complete":
            point = is_point_work(op["source"], op["setup_hours"], op["unit_hours"], execution["target_quantity"])
            _record_completed(ref, point, parsed.timeline, since, ids, unproven, add_issue)
        else:
            _record_unreleased(ref, parsed.timeline, ids, release, add_issue)
    return release, unproven


def _occupy_segments(
    occupied: _OccupiedMap, segments: Iterable[Tuple[datetime, datetime, Any, Any]],
    ids: Mapping[Tuple[str, Any], Any], operation: str, task: Optional[str], role: Optional[str],
) -> None:
    """占用段逐段落桶：每段按自己的永久资源编号分别认现场设备、人员（``ids``）；编号已不在现场的资源不占，
    同段仍在现场的另一种资源照常占用。"""
    for start, end, machine_ref, operator_ref in segments:
        _occupy(occupied, start, end, ids.get(("machine", machine_ref)), ids.get(("operator", operator_ref)),
                operation, task, role)


def _baseline_frozen_pause_refs(live: Mapping[str, Any]) -> Mapping[str, str]:
    capture = live["preflight_facts"].capture
    history = capture.index("ScheduleHistory", "version")[live["baseline"]["version"]]
    return capture.history_documents(history).frozen_pause_refs


def _occupy_outside_wip(
    occupied: _OccupiedMap, placed: Set[str], ref: str, row: Mapping[str, Any], parsed: Any,
    ids: Mapping[Tuple[str, Any], Any], fact: Any, tail: Optional[Segment],
    get_frozen_pause_refs: Callable[[], Mapping[str, str]], *, release_planned: bool,
) -> None:
    if tail is not None:
        for seg_start, seg_end, m_id, o_id in fact.execution_resource_segments:
            _occupy(occupied, seg_start, seg_end, m_id, o_id, ref, None, "outside_actual")
        _occupy_segments(occupied, (tail,), ids, ref, None, "outside")
        placed.add(ref)
        return
    if fact is not None and fact.disposition_kind == "paused":
        for seg_start, seg_end, m_id, o_id in fact.execution_resource_segments:
            _occupy(occupied, seg_start, seg_end, m_id, o_id, ref, None, "outside_actual")
        placed.add(ref)
        if not row["is_point_event"] and not release_planned:
            start, end = row_interval(row)
            if start >= fact.pause_release_at and get_frozen_pause_refs().get(ref) == fact.open_pause_ref:
                _occupy(occupied, start, end, row["machine_id"], row["operator_id"], ref, None, "outside")
        return
    if parsed.segments:
        _occupy_segments(occupied, parsed.segments, ids, ref, None, "outside_actual")
        placed.add(ref)


def _outside_intervals(
    occupied: _OccupiedMap, placed: Set[str], active_refs: AbstractSet[str], live: Mapping[str, Any],
    reported: Mapping[str, Any], ids: Mapping[Tuple[str, Any], Any],
    chassis_rows: Mapping[int, Mapping[str, Any]], chassis_facts: Mapping[int, Any],
) -> None:
    """在用底盘非试调自制工序的占用：完工认实绩，续占认历史+有效尾段（``live["continuation_tails"]``，与试调行同一份），
    暂停认历史与同一次暂停的正式余段，未开工留原预约；参与本次试调、无试调行且本次明确待料的工序
    （``TrialOrigin.released_deferred_refs``）释放旧正式计划预约、保留已报实绩。"""
    refs = live["preflight_facts"].operation_refs
    tails = live["continuation_tails"]
    operations = live["execution_operations"]
    released = live["origin"].released_deferred_refs
    frozen_pause_refs: Optional[Mapping[str, str]] = None

    def get_frozen_pause_refs() -> Mapping[str, str]:
        nonlocal frozen_pause_refs
        if frozen_pause_refs is None:
            frozen_pause_refs = _baseline_frozen_pause_refs(live)
        return frozen_pause_refs

    for op_id, row in chassis_rows.items():
        ref = refs[op_id]
        if ref in active_refs or operations[ref]["source"] == "external":
            continue
        parsed = reported[ref]
        state = parsed.execution["execution_state"]
        if state == "complete":
            _occupy_segments(occupied, parsed.segments, ids, ref, None, "outside_actual")
            placed.add(ref)
        elif state in ("started", "partial"):
            _occupy_outside_wip(
                occupied, placed, ref, row, parsed, ids, chassis_facts.get(op_id), tails.get(op_id),
                get_frozen_pause_refs, release_planned=ref in released,
            )
        elif not row["is_point_event"] and ref not in released:
            start, end = row_interval(row)
            _occupy(occupied, start, end, row["machine_id"], row["operator_id"], ref, None, "outside")


def _occupy(
    occupied: _OccupiedMap, start: datetime, end: datetime, machine_id: Any, operator_id: Any,
    operation: str, task: Optional[str], role: Optional[str],
) -> None:
    """一段占用落进它的设备、人员两个桶；没有现场编号的资源不占。"""
    entry = start, end, operation, task, role
    if machine_id is not None:
        occupied["machine", machine_id].append(entry)
    if operator_id is not None:
        occupied["operator", operator_id].append(entry)


def _trial_intervals(
    internal: Sequence[Tuple[Mapping[str, Any], TrialRowFacts]], ids: Mapping[Tuple[str, Any], Any],
) -> Tuple[_OccupiedMap, Set[str]]:
    """自制试调行按当前侧定型的占用（``TrialSide.segments``：普通预约是安排跨度，在制续占是有效尾段），每段按段上的
    永久资源编号落桶，和已放过实际段的工序（``placed``）。"""
    occupied: _OccupiedMap = defaultdict(list)
    placed: Set[str] = set()
    for row, facts in internal:
        ref, current = row["operation_ref"], facts.current
        if current.role == COMPLETED_ACTUAL:
            placed.add(ref)
            _occupy_segments(occupied, current.segments, ids, ref, row["task_ref"], "trial_actual")
        else:
            if current.history_segments:
                placed.add(ref)
                _occupy_segments(occupied, current.history_segments, ids, ref, row["task_ref"], "trial_actual")
            _occupy_segments(occupied, current.segments, ids, ref, row["task_ref"], None)
    return occupied, placed


def _unproven_issues(
    internal: Sequence[Tuple[Mapping[str, Any], TrialRowFacts]], release: _Holders, unproven: _Holders,
    add_issue: Callable[[Dict[str, Any]], None],
) -> None:
    """自制试调行（零工时点也算）当前侧要用的设备人员（``TrialSide.checked_resources``：普通预约是它的安排，在制续占
    是有效尾段，未证在制是实际所在，缺填的一侧不核；按完工实绩固定的历史不核，结算为空）上释放时间未知、实际占用时间
    不完整的阻断，不论它的工序此后报了多少；资源上唯一的持有者是这道工序自己时不算。"""
    checks = (
        (release, "execution_resource_release_unknown", "同一资源仍有未确认整道完工的实际生产，不能推测释放时间。"),
        (unproven, "execution_resource_interval_unknown", "已有实际生产占用时间不完整，无法证明资源可用。"),
    )
    for row, facts in internal:
        for kind, ref in zip(_KINDS, facts.current.checked_resources):
            if ref is None:
                continue
            for holders_by_resource, code, message in checks:
                holders = holders_by_resource.get((kind, ref))
                if holders and (len(holders) > 1 or row["operation_ref"] not in holders):
                    add_issue(issue(code, message, row["task_ref"]))


def _resource_unknown() -> Dict[str, Any]:
    return issue("execution_resource_unknown", "现场数据里没有设备人员编号，范围外的占用情况无法判断。")
