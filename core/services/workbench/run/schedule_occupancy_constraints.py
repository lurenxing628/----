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
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from core.algorithm_contracts.schedule_point_evidence import is_point_work
from core.models.content import content_text
from core.models.workbench_trial import issue, reject
from core.shared.local_datetime import row_interval

if TYPE_CHECKING:
    from core.services.scheduler.run.schedule_input_contracts import ExecutionGuardState

MAX_OCCUPANCY_ISSUES = 50000
#: 历史实占的角色：已完工的试调行、当前正式计划里已完工的范围外工序、其余已完工的真实生产。它们彼此重叠
#: （例如一人看几台设备）是现场真实发生过的，报工侧也不拦，试调核对不在它们之间配对。
_ACTUAL_ROLES = frozenset({"trial_actual", "outside_actual", "actual"})


@dataclass(frozen=True)
class ResourceOverlapConflict:
    op_id: int
    resource_kind: str
    resource_id: str
    other_start: datetime
    other_end: datetime


def _record_prefix_best(
    primary: Optional[Tuple[datetime, datetime, int]],
    secondary: Optional[Tuple[datetime, datetime, int]],
    candidate: Tuple[datetime, datetime, int],
) -> Tuple[Optional[Tuple[datetime, datetime, int]], Optional[Tuple[datetime, datetime, int]]]:
    """维护前缀中结束时间最晚的两个不同工序实占 ``(end, start, op_id)``。"""
    end, _, op_id = candidate
    if primary is None:
        return candidate, None
    if primary[2] == op_id:
        return (candidate if end > primary[0] else primary), secondary
    if end > primary[0]:
        return candidate, primary
    if secondary is None or end > secondary[0]:
        return primary, candidate
    return primary, secondary


def find_held_occupancy_conflicts(
    held_seeds: Sequence[Mapping[str, Any]],
    actual_timelines: Mapping[Tuple[str, str], Sequence[Tuple[datetime, datetime, int]]],
) -> Dict[int, ResourceOverlapConflict]:
    """按资源单遍线性扫描不重排保留安排与已知历史实占的重叠，返回每道冲突保留工序的首个冲突。

    规则与 ``resource_overlap_issue`` 严格一致：仅检查自制正时长保留安排（``start_time < end_time``）；
    端点相接（``end == start``）合法、零工时点事件不占资源、历史实占彼此并行合法。
    """
    if not held_seeds or not actual_timelines:
        return {}
    by_resource: Dict[Tuple[str, str], List[Tuple[datetime, datetime, int]]] = defaultdict(list)
    for seed in held_seeds:
        if seed["source"] != "internal" or seed["start_time"] >= seed["end_time"]:
            continue
        op_id = seed["op_id"]
        start, end = seed["start_time"], seed["end_time"]
        machine_id, operator_id = seed["machine_id"], seed["operator_id"]
        if machine_id is not None and ("machine_id", machine_id) in actual_timelines:
            by_resource["machine_id", machine_id].append((start, end, op_id))
        if operator_id is not None and ("operator_id", operator_id) in actual_timelines:
            by_resource["operator_id", operator_id].append((start, end, op_id))
    conflicts: Dict[int, ResourceOverlapConflict] = {}
    for kind, resource_id in sorted(by_resource):
        actuals = actual_timelines[kind, resource_id]
        ordered_seeds = sorted(by_resource[kind, resource_id])
        primary: Optional[Tuple[datetime, datetime, int]] = None
        secondary: Optional[Tuple[datetime, datetime, int]] = None
        idx = 0
        total_actuals = len(actuals)
        for s_start, s_end, op_id in ordered_seeds:
            while idx < total_actuals and actuals[idx][0] <= s_start:
                a_start, a_end, a_op_id = actuals[idx]
                primary, secondary = _record_prefix_best(primary, secondary, (a_end, a_start, a_op_id))
                idx += 1
            if op_id in conflicts:
                continue
            hit: Optional[Tuple[datetime, datetime]] = None
            for candidate in (primary, secondary):
                if candidate is not None and candidate[2] != op_id and candidate[0] > s_start:
                    hit = (candidate[1], candidate[0])
                    break
            if hit is None:
                probe = idx
                while probe < total_actuals and actuals[probe][0] < s_end:
                    a_start, a_end, a_op_id = actuals[probe]
                    if a_op_id != op_id and a_end > s_start:
                        hit = (a_start, a_end)
                        break
                    probe += 1
            if hit is not None:
                conflicts[op_id] = ResourceOverlapConflict(
                    op_id=op_id,
                    resource_kind=kind,
                    resource_id=resource_id,
                    other_start=hit[0],
                    other_end=hit[1],
                )
    return conflicts


def collect_resource_segments(
    rows: Sequence[Any], execution_guard: ExecutionGuardState
) -> Dict[Tuple[str, str], Tuple[Tuple[datetime, datetime, int, bool], ...]]:
    """候选各行与历史实占按资源排好的正时段 ``(开始, 结束, 工序, 是否历史实占)``。

    全部历史实占（单段与多段执行种子及范围外实占）已完整收录在 ``execution_guard.execution_resource_segments``；
    这里只需追加非 ``execution_completed_op_ids`` 的候选新安排行。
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
    """候选新安排与历史实占重叠、或新安排彼此重叠时拦下；历史实占彼此重叠（例如一人看两台设备）是现场真实发生的，
    报工侧也不拦，这里不查——与试调核对（``scan_resource_overlaps``）同一口径。

    各资源的时段已按开始排好：一段与前面某段重叠，当且仅当它开始早于前面各段的最晚结束。新安排对前面所有段查，
    历史实占只对前面的新安排查。
    """
    for intervals in resource_segments.values():
        history_end = planned_end = datetime.min
        for start, end, _, history in intervals:
            if start < planned_end or (not history and start < history_end):
                return {
                    "code": "candidate_resource_overlap",
                    "message": "候选内设备或人员安排重叠，不能正式采用。",
                }
            if history:
                history_end = max(history_end, end)
            else:
                planned_end = max(planned_end, end)
    return None


def _scan_single_resource(
    kind: str,
    raw_intervals: Sequence[Tuple[datetime, datetime, Any, Optional[str], Optional[str]]],
    add_issue: Callable[[Dict[str, Any]], None],
) -> None:
    intervals = sorted(raw_intervals, key=lambda value: (value[0], value[1]))
    active: Dict[int, Tuple[Any, Optional[str], Optional[str]]] = {}
    trial: Dict[int, Tuple[Any, str, Optional[str]]] = {}
    expiry: List[Tuple[datetime, int]] = []
    for index, (start, end, operation, task, role) in enumerate(intervals):
        while expiry and expiry[0][0] <= start:
            _, expired = heappop(expiry)
            active.pop(expired)
            trial.pop(expired, None)
        # Preserve chronological issue order, pairing outside work and real production only with
        # trial work. Overlaps among them, and among actual occupancies, do not belong to this check.
        if task is not None:
            for other_operation, other_task, other_role in active.values():
                if _paired(operation, role, other_operation, other_role):
                    _pair_issues(kind, task, role, other_task, other_role, add_issue)
        else:
            for other_operation, other_task, other_role in trial.values():
                if _paired(operation, role, other_operation, other_role):
                    _pair_issues(kind, other_task, other_role, None, role, add_issue)
        active[index] = (operation, task, role)
        if task is not None:
            trial[index] = (operation, task, role)
        heappush(expiry, (end, index))


def _paired(operation: Any, role: Optional[str], other_operation: Any, other_role: Optional[str]) -> bool:
    """两段属于不同工序，且不都是历史实占。"""
    return operation != other_operation and not (role in _ACTUAL_ROLES and other_role in _ACTUAL_ROLES)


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
    occupied: Mapping[Tuple[str, Any], Sequence[Tuple[datetime, datetime, Any, Optional[str], Optional[str]]]],
    add_issue: Callable[[Dict[str, Any]], None],
) -> None:
    for (kind, _), raw_intervals in occupied.items():
        if any(task is not None for _, _, _, task, _ in raw_intervals):
            _scan_single_resource(kind, raw_intervals, add_issue)


def collect_occupancy_issues(
    rows: Sequence[Mapping[str, Any]],
    live: Mapping[str, Any],
    *,
    trial_intervals: Mapping[str, Any],
    latest_schedule: Mapping[int, Mapping[str, Any]],
    since: datetime,
) -> List[Dict[str, Any]]:
    """Collect deduplicated resource occupancy, overlap and unproven-release blockers."""
    found: Dict[str, Dict[str, Any]] = {}

    def add(item: Dict[str, Any]) -> None:
        key = content_text(item)
        if key not in found:
            found[key] = item
            if len(found) > MAX_OCCUPANCY_ISSUES:
                reject("validation_too_large", "真实冲突数量超过50000条，本次没有截断冲突或提交调整。", 413)

    occupancy = trial_intervals["current_occupancy_by_row"]
    reported = live["execution_reported"]
    ids = {(kind, ref): key for (kind, key), ref in live["preflight_facts"].refs.items()}
    actual, release, unproven = _execution_occupancy(live["execution_operations"], reported, ids, since, add)
    occupied, anchored = _trial_intervals(rows, occupancy, reported, actual, ids)
    placed = _outside_intervals(occupied, rows, live, reported, ids, latest_schedule)
    _actual_intervals(occupied, reported, actual, placed | anchored, ids)
    scan_resource_overlaps(occupied, add)
    _unproven_issues(rows, occupancy, actual, release, unproven, add)
    return list(found.values())


def _record_report_span(
    ref: str,
    complete: bool,
    point: bool,
    report: Mapping[str, Any],
    span: Tuple[Any, Any],
    ids: Mapping[Tuple[str, Any], Any],
    release: Dict[Tuple[str, Any], Set[str]],
    unproven: Dict[Tuple[str, Any], Set[str]],
    add_issue: Callable[[Dict[str, Any]], None],
) -> None:
    if complete and point and report["effective_processing_hours"] == 0 and span[0] == span[1]:
        return
    for kind in ("machine", "operator"):
        resource = report["actual_" + kind + "_ref"]
        if resource is None or (kind, resource) not in ids:
            add_issue(_resource_unknown())
        elif not complete:
            release[kind, resource].add(ref)
        elif span[1] <= span[0]:
            unproven[kind, resource].add(ref)


def _execution_occupancy(
    operations: Mapping[str, Mapping[str, Any]],
    reported: Mapping[str, Any],
    ids: Mapping[Tuple[str, Any], Any],
    since: datetime,
    add_issue: Callable[[Dict[str, Any]], None],
) -> Tuple[Set[str], Dict[Tuple[str, Any], Set[str]], Dict[Tuple[str, Any], Set[str]]]:
    actual: Set[str] = set()
    release: Dict[Tuple[str, Any], Set[str]] = defaultdict(set)
    unproven: Dict[Tuple[str, Any], Set[str]] = defaultdict(set)
    for ref, parsed in reported.items():
        execution = parsed.execution
        if execution["execution_state"] == "unreported":
            continue
        op = operations[ref]
        source = op["source"]
        if source == "external":
            continue
        point = is_point_work(source, op["setup_hours"], op["unit_hours"], execution["target_quantity"])
        complete = execution["execution_state"] == "complete"
        if complete:
            actual.add(ref)
        for report, span in parsed.spans:
            if complete and span[1] <= since:
                continue
            _record_report_span(ref, complete, point, report, span, ids, release, unproven, add_issue)
    return actual, release, unproven


def _identified(
    segments: Sequence[Any],
    arrangement: Optional[Mapping[str, Any]],
    ids: Mapping[Tuple[str, Any], Any],
) -> List[Tuple[datetime, datetime, Any, Any]]:
    result: List[Tuple[datetime, datetime, Any, Any]] = []
    for start, end, *refs in segments:
        keys = [
            arrangement[kind + "_id"]
            if arrangement is not None and ref == arrangement[kind + "_ref"]
            else ids.get((kind, ref))
            for kind, ref in zip(("machine", "operator"), refs)
        ]
        result.append((start, end, keys[0], keys[1]))
    return result


def _outside_intervals(
    occupied: Dict[Tuple[str, Any], List[Tuple[datetime, datetime, Any, Optional[str], Optional[str]]]],
    rows: Sequence[Mapping[str, Any]],
    live: Mapping[str, Any],
    reported: Mapping[str, Any],
    ids: Mapping[Tuple[str, Any], Any],
    latest_schedule: Mapping[int, Mapping[str, Any]],
) -> Set[str]:
    placed: Set[str] = set()
    selected = {row["operation_ref"] for row in rows}
    refs = live["preflight_facts"].operation_refs
    operations = live["execution_operations"]
    for op_id, row in latest_schedule.items():
        ref = refs[op_id]
        if ref in selected or operations[ref]["source"] == "external":
            continue
        parsed = reported[ref]
        if parsed.execution["execution_state"] == "complete":
            segments: Sequence[Tuple[datetime, datetime, Any, Any]] = _identified(parsed.segments, None, ids)
            role = "outside_actual"
            placed.add(ref)
        else:
            if row["is_point_event"]:
                continue
            segments = (
                (*row_interval(row), row["machine_id"], row["operator_id"]),
            )
            role = "outside"
        _occupy(occupied, segments, ref, None, role)
    return placed


def _actual_intervals(
    occupied: Dict[Tuple[str, Any], List[Tuple[datetime, datetime, Any, Optional[str], Optional[str]]]],
    reported: Mapping[str, Any],
    actual: AbstractSet[str],
    placed: AbstractSet[str],
    ids: Mapping[Tuple[str, Any], Any],
) -> None:
    """其余已完工真实生产的实际段；``placed`` 是已作为试调行或范围外工序放过实际段的工序，同一工序只放一份。"""
    for ref, parsed in reported.items():
        if ref in actual and ref not in placed:
            _occupy(occupied, _identified(parsed.segments, None, ids), ref, None, "actual")


def _occupy(
    occupied: Dict[Tuple[str, Any], List[Tuple[datetime, datetime, Any, Optional[str], Optional[str]]]],
    segments: Sequence[Tuple[datetime, datetime, Any, Any]],
    operation: str,
    task: Optional[str],
    role: Optional[str],
) -> None:
    for start, end, machine_id, operator_id in segments:
        for kind, key in (("machine", machine_id), ("operator", operator_id)):
            if key is not None:
                occupied[kind, key].append((start, end, operation, task, role))


def _trial_intervals(
    rows: Sequence[Mapping[str, Any]],
    occupancy: Mapping[str, Sequence[Any]],
    reported: Mapping[str, Any],
    actual: AbstractSet[str],
    ids: Mapping[Tuple[str, Any], Any],
) -> Tuple[Dict[Tuple[str, Any], List[Tuple[datetime, datetime, Any, Optional[str], Optional[str]]]], Set[str]]:
    """自制试调行的占用，和其中已完工、按实绩锚定的工序。

    台账已完工（``actual``）且建草稿时按实际固定（执行锚 ``completed_actuals``）的行是历史实占：按台账实际段
    占用，角色 ``trial_actual``。其余行（含锚定前就挪开、之后才完工的行，它的实际段另按真实生产占用）按当前安排占用。
    """
    occupied: Dict[Tuple[str, Any], List[Tuple[datetime, datetime, Any, Optional[str], Optional[str]]]] = defaultdict(list)
    anchored: Set[str] = set()
    for row in rows:
        if row["original"]["operation"]["source"] == "internal":
            ref = row["operation_ref"]
            anchor = row["original"].get("execution_anchor")
            if ref in actual and anchor is not None and anchor["basis"] == "completed_actuals":
                anchored.add(ref)
                _occupy(occupied, _identified(reported[ref].segments, None, ids), ref, row["task_ref"], "trial_actual")
            else:
                arrangement = None if ref in actual else row["current"]
                segments = _identified(occupancy[row["row_ref"]], arrangement, ids)
                _occupy(occupied, segments, ref, row["task_ref"], None)
    return occupied, anchored


def _check_unproven_resources(
    row: Mapping[str, Any],
    resource_pairs: Sequence[Tuple[Any, Any]],
    checks: Sequence[Tuple[Mapping[Tuple[str, Any], Set[str]], str, str]],
    add_issue: Callable[[Dict[str, Any]], None],
) -> None:
    for machine_ref, operator_ref in resource_pairs:
        for kind, resource in (("machine", machine_ref), ("operator", operator_ref)):
            for holders_by_resource, code, message in checks:
                holders = holders_by_resource.get((kind, resource))
                if holders and (len(holders) > 1 or row["operation_ref"] not in holders):
                    add_issue(issue(code, message, row["task_ref"]))


def _unproven_issues(
    rows: Sequence[Mapping[str, Any]],
    occupancy: Mapping[str, Sequence[Any]],
    actual: AbstractSet[str],
    release: Mapping[Tuple[str, Any], Set[str]],
    unproven: Mapping[Tuple[str, Any], Set[str]],
    add_issue: Callable[[Dict[str, Any]], None],
) -> None:
    checks = (
        (release, "execution_resource_release_unknown", "同一资源仍有未确认整道完工的实际生产，不能推测释放时间。"),
        (unproven, "execution_resource_interval_unknown", "已有实际生产占用时间不完整，无法证明资源可用。"),
    )
    for row in rows:
        if row["original"]["operation"]["source"] == "internal":
            anchor = row["original"].get("execution_anchor")
            if anchor is not None and anchor["basis"] == "completed_actuals":
                continue
            row_segments = occupancy[row["row_ref"]]
            if row_segments:
                resource_pairs = [(machine_ref, operator_ref) for _, _, machine_ref, operator_ref in row_segments]
            elif row["operation_ref"] not in actual:
                resource_pairs = [(row["current"]["machine_ref"], row["current"]["operator_ref"])]
            else:
                continue
            _check_unproven_resources(row, resource_pairs, checks, add_issue)


def _resource_unknown() -> Dict[str, Any]:
    return issue("execution_resource_unknown", "现场数据里没有设备人员编号，范围外的占用情况无法判断。")
