"""Selected-plan-only resource occupancy, not plant-wide or execution reservations.

As in gantt_resource_load, only the caller-selected plan rows are input. No other
version, current formal schedule or external supplier cycle is added. Unlike its
summed daily numerator/noon denominator, fragments of one operation are unioned,
concurrent operations are swept into segments, and available occupancy is the
intersection with actual calendar windows. Utilization is occupied available
wall-clock hours / available wall-clock hours (0..1); overbooking, out-of-calendar
hours and capacity shortfall are separate, not a normal utilization above 100%.
Efficiency-weighted normal/urgent capacities remain separate calendar facts.

Machine capacity uses global_calendar_machine_availability and does not promise
personnel coverage. Missing capacity stays null; known arrangement and overlap
hours remain visible. DB/schema errors propagate. Caller owns the read snapshot.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from core.models.workbench_load_limits import MAX_WINDOW_REPORTS
from core.services.capacity.plan_calendar_intervals import hours, union, wire
from core.services.capacity.plan_calendar_io import ProjectionLimit
from core.services.capacity.plan_calendar_issues import issue
from core.services.capacity.plan_calendar_windows import available_intervals
from core.services.capacity.resource_utilization_metrics import ResourceUtilizationMetrics
from core.services.execution.projection import ordered_positive_segments
from core.services.workbench.facts.resource_projection import RESOURCE_METRIC_VERSION
from core.shared.local_datetime import row_interval
from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository

from .calendar_context import public_resource
from .occupancy_constraints import TaskConstraints


@dataclass(frozen=True)
class ExecutionSeedSegments:
    """同读快照内已完工执行种子（内部工序）按真实有效报工展开的占用分段及新增资源身份。

    ``by_operation`` 每道工序的分段是 ``(开始, 结束, 设备业务键, 人员业务键)``，取法与排序是
    ``execution.projection.ordered_positive_segments``（正时长报工段，按开始、结束、报工次序）。"""

    by_operation: Dict[str, Tuple[Tuple[datetime, datetime, str, str], ...]]
    identities: Dict[str, Dict[str, Any]]
    labels: Dict[Tuple[str, str], str]

    def task_segments(self, operation_ref: str) -> List[Dict[str, Any]]:
        identities, labels = self.identities, self.labels
        return [
            {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "machine": {"ref": identities["machine"][machine_key].ref, "label": labels["machine", machine_key]},
                "operator": {"ref": identities["operator"][operator_key].ref, "label": labels["operator", operator_key]},
            }
            for start, end, machine_key, operator_key in self.by_operation[operation_ref]
        ]


EMPTY_SEED_SEGMENTS = ExecutionSeedSegments({}, {"machine": {}, "operator": {}}, {})


def load_execution_seed_segments(
    conn,
    rows: Sequence[Mapping[str, Any]],
    *,
    active_reports_by_op: Optional[Mapping[str, Sequence[Mapping[str, Any]]]] = None,
) -> ExecutionSeedSegments:
    """当所选计划行含内部 ``execution_seed`` 工序时，从同事务有效非作废报工读取真实占用分段与资源身份。

    报工超预算时抛 ``ProjectionLimit("execution_report_limit")``，种子报工缺失/残缺或实际设备人员缺失、失效无法证实时抛
    ``ProjectionLimit("execution_seed_unavailable")``，绝不静默回退到首段物理包络；
    合法零时长完工报工（``actual_end == actual_start``）记为空分段 ``()``（占 0 小时）。"""
    seed_refs = list(dict.fromkeys(
        row["operation_ref"]
        for row in rows
        if row["source"] == "internal" and row["basis_kind"] == "execution_seed"
    ))
    if not seed_refs:
        return EMPTY_SEED_SEGMENTS
    exec_repo = WorkbenchExecutionRepository(conn)
    if active_reports_by_op is not None:
        active_by_op = active_reports_by_op
        if sum(len(active_by_op.get(op_ref, ())) for op_ref in seed_refs) > MAX_WINDOW_REPORTS:
            raise ProjectionLimit("execution_report_limit")
    else:
        active_by_op, count = exec_repo.active_reports(seed_refs, MAX_WINDOW_REPORTS)
        if count > MAX_WINDOW_REPORTS:
            raise ProjectionLimit("execution_report_limit")
    occupied_by_op = {}
    resource_refs = set()
    for op_ref in seed_refs:
        op_reports = active_by_op.get(op_ref)
        if not op_reports:
            raise ProjectionLimit("execution_seed_unavailable")
        reported = []
        for report in op_reports:
            raw_start, raw_end = report["actual_start"], report["actual_end"]
            if raw_start is None or raw_end is None:
                raise ProjectionLimit("execution_seed_unavailable")
            seg_start, seg_end = datetime.fromisoformat(raw_start), datetime.fromisoformat(raw_end)
            if seg_end < seg_start:
                raise ProjectionLimit("execution_seed_unavailable")
            reported.append((seg_start, seg_end, report))
        occupied = ordered_positive_segments(reported)
        for _, _, report in occupied:
            machine_ref, operator_ref = report["actual_machine_ref"], report["actual_operator_ref"]
            if machine_ref is None or operator_ref is None:
                raise ProjectionLimit("execution_seed_unavailable")
            resource_refs.add(machine_ref)
            resource_refs.add(operator_ref)
        occupied_by_op[op_ref] = occupied
    resolved_resources = (
        exec_repo.resource_identities_with_labels(resource_refs)
        if resource_refs
        else {}
    )
    by_operation: Dict[str, Tuple[Tuple[datetime, datetime, str, str], ...]] = {}
    extra_identities: Dict[str, Dict[str, Any]] = {"machine": {}, "operator": {}}
    labels: Dict[Tuple[str, str], str] = {}
    for op_ref in seed_refs:
        segments: List[Tuple[datetime, datetime, str, str]] = []
        for seg_start, seg_end, report in occupied_by_op[op_ref]:
            resolved_keys: List[str] = []
            for kind in ("machine", "operator"):
                found = resolved_resources.get(report["actual_" + kind + "_ref"])
                if found is None or not found[0].active or found[0].kind != kind:
                    raise ProjectionLimit("execution_seed_unavailable")
                ident, label = found
                key = ident.entity_key
                extra_identities[kind][key] = ident
                labels[kind, key] = label
                resolved_keys.append(key)
            segments.append((seg_start, seg_end, resolved_keys[0], resolved_keys[1]))
        by_operation[op_ref] = tuple(segments)
    return ExecutionSeedSegments(by_operation, extra_identities, labels)


@dataclass(frozen=True)
class SeedSegmentsRead:
    """One plan read's execution-seed segments, or the ``ProjectionLimit`` code they could not be read under.

    Without segments (``segments`` None) the read's calendars and occupancy are unavailable under ``reason`` and every
    task occupies its own arranged row (``occupied_segments`` ``[]``)."""

    segments: Optional[ExecutionSeedSegments]
    reason: Optional[str]


def read_execution_seed_segments(
    conn,
    rows: Sequence[Mapping[str, Any]],
    *,
    active_reports_by_op: Optional[Mapping[str, Sequence[Mapping[str, Any]]]] = None,
) -> SeedSegmentsRead:
    """The rows' execution-seed segments for one plan read: the one place a read decides they are unavailable."""
    try:
        return SeedSegmentsRead(load_execution_seed_segments(conn, rows, active_reports_by_op=active_reports_by_op), None)
    except ProjectionLimit as exc:
        return SeedSegmentsRead(None, str(exc))


def merge_seed_resources(resources, seed_segments: ExecutionSeedSegments):
    if not seed_segments.identities["machine"] and not seed_segments.identities["operator"]:
        return resources
    return {
        **resources,
        **{
            kind: {**resources[kind], **seed_segments.identities[kind]}
            for kind in ("machine", "operator")
        },
    }


def occupancy_resource_ids(
    rows: Sequence[Mapping[str, Any]],
    start: datetime,
    end: datetime,
    seed_segments: ExecutionSeedSegments,
) -> Dict[str, List[str]]:
    """按实际占用（含多段完工实绩展开后的窗口内分段）收集所涉设备与人员业务键。"""
    machines, operators = set(), set()
    by_operation = seed_segments.by_operation
    for row in rows:
        if row["source"] != "internal":
            continue
        if row["basis_kind"] == "execution_seed":
            for seg_start, seg_end, machine_id, operator_id in by_operation[row["operation_ref"]]:
                if max(start, seg_start) < min(end, seg_end):
                    machines.add(machine_id)
                    operators.add(operator_id)
        else:
            if row["machine_id"] is not None:
                machines.add(row["machine_id"])
            if row["operator_id"] is not None:
                operators.add(row["operator_id"])
    return {"machine": sorted(machines), "operator": sorted(operators)}


def _occupancy_groups(rows, start, end, constraints, seed_segments: ExecutionSeedSegments):
    planned_groups = defaultdict(lambda: defaultdict(list))
    actual_groups = defaultdict(lambda: defaultdict(list))
    task_ref_order: Dict[Tuple[str, str], Dict[str, Tuple[datetime, int]]] = defaultdict(dict)
    op_task_refs: Dict[int, str] = {}
    op_order: Dict[int, int] = {}
    keys = set()
    for index, row in enumerate(rows):
        if row["source"] == "external":
            continue
        row_start, row_end = row_interval(row)
        low, high = max(start, row_start), min(end, row_end)
        constraints.check(row, low, high, row_start=row_start, row_end=row_end)
        op_id = row["op_id"]
        task_ref = row["task_ref"]
        op_task_refs[op_id] = task_ref
        op_order[op_id] = index
        if row["basis_kind"] == "execution_seed":
            for seg_start, seg_end, machine_id, operator_id in seed_segments.by_operation[row["operation_ref"]]:
                seg_low, seg_high = max(start, seg_start), min(end, seg_end)
                if seg_low >= seg_high:
                    continue
                order_key = (seg_low, index)
                for kind, key in (("machine", machine_id), ("operator", operator_id)):
                    resource_key = (kind, key)
                    actual_groups[resource_key][op_id].append((seg_low, seg_high))
                    task_ref_order[resource_key].setdefault(task_ref, order_key)
                    keys.add(resource_key)
        else:
            order_key = (low, index)
            for kind in ("machine", "operator"):
                key = row[kind + "_id"]
                if key is not None:
                    resource_key = (kind, key)
                    planned_groups[resource_key][op_id].append((low, high))
                    task_ref_order[resource_key][task_ref] = order_key
                    keys.add(resource_key)
    ordered_task_refs = {
        k: [ref for ref, _ in sorted(refs.items(), key=lambda item: item[1])]
        for k, refs in task_ref_order.items()
    }
    return planned_groups, actual_groups, ordered_task_refs, op_task_refs, op_order, keys


def _resource_occupancy(
    kind,
    key,
    planned_ops,
    actual_ops,
    task_refs,
    op_task_refs,
    op_order,
    calendar,
    resources,
    label,
    *,
    include_segments: bool,
):
    planned_by_op = {op_id: union(fragments) for op_id, fragments in planned_ops.items()}
    actual_by_op = {op_id: union(fragments) for op_id, fragments in actual_ops.items()}
    planned_intervals = [interval for segs in planned_by_op.values() for interval in segs]
    actual_per_op = [interval for segs in actual_by_op.values() for interval in segs]
    all_intervals = planned_intervals + actual_per_op
    # 历史实占彼此重叠（如一人看多机）是现场真实发生过的：逐工序负荷累加照实计入，但不计为排程冲突；
    # 仅将全部历史实占归并为一个实占包络参与与新排计划的冲突检测。
    conflict_intervals = (
        planned_intervals + union(actual_per_op)
        if len(actual_ops) > 1
        else all_intervals
    )
    ordered_op_intervals = [
        (op_task_refs[op_id], planned_by_op[op_id] if op_id in planned_by_op else actual_by_op[op_id])
        for op_id in sorted(set(planned_ops) | set(actual_ops), key=op_order.__getitem__)
    ]
    operation_count = len(ordered_op_intervals)
    row = public_resource(kind, key, resources, None)
    row["label"] = calendar["label"] if calendar is not None else label
    available = available_intervals(calendar) if calendar is not None else None
    metrics = _bounding_window_metrics(
        all_intervals,
        conflict_intervals,
        available,
        ordered_op_intervals,
        include_segments=include_segments,
    )
    arranged_hours, occupied_hours, overlap_hours = (metrics[field] for field in (
        "span_summed_hours", "span_occupied_hours", "span_overlap_hours"))
    issues = list(calendar["issues"]) if calendar is not None else [issue("calendar_unavailable")]
    if metrics["reason"] == "zero_available_capacity":
        issues.append(issue("zero_available_capacity"))
    capacity_measures, utilization, insufficient = _capacity_measures(metrics)
    measures = {"arranged_hours": arranged_hours, "occupied_hours": occupied_hours,
                "overlap_hours": overlap_hours, "excess_arranged_hours": arranged_hours - occupied_hours,
                **capacity_measures}
    row.update(measures)
    row.update(state="available" if available is not None else "unavailable", operation_count=operation_count,
               task_refs=task_refs,
               capacity_basis=calendar["basis"] if calendar is not None else "unknown",
               utilization=utilization,
               available_overlap_hours=metrics["available_overlap_hours"],
               has_overlap=bool(metrics["conflict_segments"]) if metrics["conflict_segments"] is not None else None,
               capacity_insufficient=insufficient,
               metric_version=RESOURCE_METRIC_VERSION,
               outside_calendar_basis="reservation_span_outside_work_calendar",
               conflict_basis="work_calendar_reservation_overlap",
               issues=issues,
               conflict_segments=metrics["conflict_segments"], segments=metrics["segments"])
    return row, metrics["segments_complete"]


def _conflict_segments(conflicts, ordered_op_intervals):
    result = []
    for low, high, count in conflicts:
        cuts = {low, high}
        active_ops = []
        for task_ref, op_segs in ordered_op_intervals:
            overlapping = [(a, b) for a, b in op_segs if a < high and b > low]
            if not overlapping:
                continue
            active_ops.append((task_ref, overlapping))
            for a, b in overlapping:
                if low < a < high:
                    cuts.add(a)
                if low < b < high:
                    cuts.add(b)
        points = sorted(cuts)
        for sub_low, sub_high in zip(points, points[1:]):
            result.append({
                "start": wire(sub_low),
                "end": wire(sub_high),
                "concurrent_operations": count,
                "task_refs": [
                    task_ref
                    for task_ref, segs in active_ops
                    if any(a < sub_high and b > sub_low for a, b in segs)
                ],
            })
    return result


def _bounding_window_metrics(
    intervals,
    conflict_intervals,
    available,
    ordered_op_intervals,
    *,
    include_segments: bool,
):
    """Utilization metrics over the span that covers every arranged and available interval."""
    bounds = intervals + (available or [])
    first = min((low for low, _ in bounds), default=datetime.min)
    last = max((high for _, high in bounds), default=first)
    calculator = ResourceUtilizationMetrics.from_normalized_availability(intervals, available)
    conflict_calculator = (
        calculator
        if conflict_intervals is intervals
        else ResourceUtilizationMetrics.from_normalized_availability(conflict_intervals, available)
    )
    conflicts = (
        [(low, high, count) for low, high, count in conflict_calculator.calendar.load.rows if count > 1]
        if conflict_calculator.calendar is not None
        else None
    )
    raw_segments = calculator.segments
    segments_complete = include_segments or all(count > 1 for _, _, count in raw_segments)
    kept_segments = raw_segments if include_segments else [
        segment for segment in raw_segments if segment[2] > 1
    ]
    window = calculator.window(first, last, precision=None)
    if conflict_calculator is not calculator:
        conflict_window = conflict_calculator.window(first, last, precision=None)
        window["overlap_hours"] = conflict_window["overlap_hours"]
        window["span_overlap_hours"] = conflict_window["span_overlap_hours"]
    conflict_segments = _conflict_segments(conflicts, ordered_op_intervals) if conflicts is not None else None
    return {**window,
            "available_overlap_hours": hours([(low, high) for low, high, _count in conflicts]) if conflicts is not None else None,
            "conflict_segments": conflict_segments,
            "segments": [{"start": wire(low), "end": wire(high), "concurrent_operations": count}
                         for low, high, count in kept_segments],
            "segments_complete": segments_complete}


def _capacity_measures(metrics):
    if metrics["available_hours"] is None:
        return {"available_hours": None, "available_occupied_hours": None,
                "outside_available_hours": None, "capacity_shortfall_hours": None}, None, None
    capacity = metrics["available_hours"]
    in_calendar = metrics["occupied_hours"]
    outside = metrics["outside_calendar_hours"]
    # Elapsed reservation spans may include lunch/night waits. They are not processing load.
    shortage = max(0.0, metrics["summed_load_hours"] - capacity)
    utilization = metrics["utilization_ratio"]
    return {"available_hours": capacity, "available_occupied_hours": in_calendar,
            "outside_available_hours": outside, "capacity_shortfall_hours": shortage}, utilization, shortage > 1e-9


def project_plan_occupancy(*, scope, calendar_facts, selected, include_segments: bool):
    """calendar_facts is the private result of project_plan_calendar over the same selection."""
    rows, time_scope = selected.rows, selected.time_scope
    start, end = selected.window.start, selected.window.end
    seed_segments = calendar_facts["execution_segments"]
    if seed_segments is None:
        return {
            "state": "unavailable",
            "plan_ref": scope.plan_ref,
            "time_scope": time_scope,
            "basis": "selected_plan_only",
            "resources": [],
            "issues": [issue(calendar_facts["reason"])],
            "segments_complete": False,
        }
    effective_resources = calendar_facts["merged_resources"]
    constraints = TaskConstraints(calendar_facts)
    planned_groups, actual_groups, task_refs, op_task_refs, op_order, keys = _occupancy_groups(
        rows, start, end, constraints, seed_segments
    )
    calendars = calendar_facts["resources"]
    labels = {
        **{
            (kind, row[kind + "_id"]): row[kind + "_name"]
            for row in rows
            for kind in ("machine", "operator")
            if row[kind + "_id"] is not None
        },
        **seed_segments.labels,
    }
    public = []
    segments_complete = True
    for kind, key in sorted(keys):
        row, row_complete = _resource_occupancy(
            kind,
            key,
            planned_groups[kind, key],
            actual_groups[kind, key],
            task_refs[kind, key],
            op_task_refs,
            op_order,
            calendars[kind][key] if calendars is not None else None,
            effective_resources,
            labels[kind, key],
            include_segments=include_segments,
        )
        public.append(row)
        segments_complete = segments_complete and row_complete
    # 班表因范围、组合或记录超限读不出时，整份占用先说明这条具体原因，再列各安排的约束问题。
    reason = calendar_facts["reason"]
    issues = ([issue(reason)] if reason is not None else []) + constraints.public()
    states = [row["state"] for row in public]
    state = "available" if all(value == "available" for value in states) else "unavailable" if all(
        value == "unavailable" for value in states) else "partial"
    return {
        "state": state,
        "plan_ref": scope.plan_ref,
        "time_scope": time_scope,
        "basis": "selected_plan_only",
        "resources": public,
        "issues": issues,
        "segments_complete": segments_complete,
    }
