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

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Mapping, Sequence, Tuple

from core.services.capacity.plan_calendar_intervals import hours, union, wire
from core.services.capacity.plan_calendar_issues import issue
from core.services.capacity.plan_calendar_windows import available_intervals
from core.services.capacity.resource_utilization_metrics import ResourceUtilizationMetrics
from core.services.workbench.facts.arrangement_segments import (
    ArrangementSegment,
    HistorySegment,
    arrangement_segments,
    occupied_segment_dtos,
)
from core.services.workbench.facts.history_documents import FrozenSegment
from core.services.workbench.facts.resource_projection import RESOURCE_METRIC_VERSION
from core.shared.local_datetime import row_interval

from .calendar_context import public_resource
from .occupancy_constraints import TaskConstraints


def _row_in_window(row: Mapping[str, Any], row_start: datetime, row_end: datetime, start: datetime, end: datetime) -> bool:
    if row["is_point_event"]:
        return start <= row_start < end
    return row_start < end and row_end > start


@dataclass(frozen=True)
class VersionOccupancy:
    """一版正式计划的冻结历史实占段及所涉资源身份与冻结名称（任何版本只读自身冻结段，不回查活表报工）。

    占用口径：
    - ``basis_kind == 'execution_seed'``：冻结段（实占）；
    - 有冻结历史段的计划行（在制续占、暂停余段）：冻结段（实占）+ 行区间（计划）；
    - 其余行：行区间（计划）。
    """

    frozen_by_op: Mapping[str, Tuple[FrozenSegment, ...]]
    ref_to_key: Dict[Tuple[str, str], str]
    identities: Dict[str, Dict[str, Any]]
    labels: Dict[Tuple[str, str], str]

    def actual_segments(self, row: Mapping[str, Any]) -> Tuple[FrozenSegment, ...]:
        if row["source"] != "internal":
            return ()
        return self.frozen_by_op.get(row["operation_ref"], ())

    def resource_key(self, kind: str, ref: str) -> str:
        return self.ref_to_key[kind, ref]

    def row_segments(self, row: Mapping[str, Any]) -> Tuple[ArrangementSegment, ...]:
        """Expand one official ``Schedule`` row through the shared ``arrangement_segments`` primitive."""
        history = tuple(
            HistorySegment(
                start=seg.start,
                end=seg.end,
                machine={"ref": seg.machine_ref, "label": seg.machine_label},
                operator={"ref": seg.operator_ref, "label": seg.operator_label},
                report_ref=seg.report_ref,
            )
            for seg in self.actual_segments(row)
        )
        return arrangement_segments(
            source=row["source"],
            retention_reason=row["retention_reason"],
            interval=row_interval(row),
            machine=(
                None
                if row["machine_ref"] is None
                else {"ref": row["machine_ref"], "label": row["machine_label"]}
            ),
            operator=(
                None
                if row["operator_ref"] is None
                else {"ref": row["operator_ref"], "label": row["operator_label"]}
            ),
            history=history,
        )

    def task_segments(self, row: Mapping[str, Any]) -> List[Dict[str, Any]]:
        if not self.actual_segments(row):
            return []
        return occupied_segment_dtos(self.row_segments(row))


EMPTY_VERSION_OCCUPANCY = VersionOccupancy({}, {}, {"machine": {}, "operator": {}}, {})


def build_version_occupancy(
    frozen_by_op: Mapping[str, Tuple[FrozenSegment, ...]],
    rows: Sequence[Mapping[str, Any]],
    resolve_identities: Callable[[Iterable[str]], Mapping[str, Any]],
) -> VersionOccupancy:
    """按给定版本冻结历史段与目标排程行构造唯一占用视图，批量解析所涉永久资源身份一次。"""
    if not frozen_by_op:
        return EMPTY_VERSION_OCCUPANCY
    used_segments: List[FrozenSegment] = []
    for row in rows:
        if row["source"] != "internal":
            continue
        segs = frozen_by_op.get(row["operation_ref"])
        if segs:
            used_segments.extend(segs)
    if not used_segments:
        return EMPTY_VERSION_OCCUPANCY
    refs = list(
        dict.fromkeys(
            ref
            for seg in used_segments
            for ref in (seg.machine_ref, seg.operator_ref)
        )
    )
    resolved = resolve_identities(refs)
    ref_to_key: Dict[Tuple[str, str], str] = {}
    identities: Dict[str, Dict[str, Any]] = {"machine": {}, "operator": {}}
    labels: Dict[Tuple[str, str], str] = {}
    for seg in used_segments:
        for kind, ref, label in (
            ("machine", seg.machine_ref, seg.machine_label),
            ("operator", seg.operator_ref, seg.operator_label),
        ):
            if (kind, ref) in ref_to_key:
                continue
            identity = resolved[ref]
            # 活跃资源按当前业务键接入班表与占用；事后删除或同号删建失效的旧身份以永久编号隔离，避免冒领同名新资源班表。
            key = identity.entity_key if identity.active else ref
            ref_to_key[kind, ref] = key
            identities[kind][key] = identity
            labels[kind, key] = label
    return VersionOccupancy(frozen_by_op, ref_to_key, identities, labels)


def merge_occupancy_resources(resources, occupancy: VersionOccupancy):
    if not occupancy.identities["machine"] and not occupancy.identities["operator"]:
        return resources
    return {
        **resources,
        **{
            kind: {**resources[kind], **occupancy.identities[kind]}
            for kind in ("machine", "operator")
        },
    }


def occupancy_resource_ids(
    rows: Sequence[Mapping[str, Any]],
    start: datetime,
    end: datetime,
    occupancy: VersionOccupancy,
) -> Dict[str, List[str]]:
    """按窗口内真实占用（冻结历史段 + 非执行种子行的计划段）收集所涉设备与人员查找键。"""
    machines, operators = set(), set()
    for row in rows:
        if row["source"] != "internal":
            continue
        for seg in occupancy.actual_segments(row):
            if max(start, seg.start) < min(end, seg.end):
                machines.add(occupancy.resource_key("machine", seg.machine_ref))
                operators.add(occupancy.resource_key("operator", seg.operator_ref))
        if row["basis_kind"] != "execution_seed":
            row_start, row_end = row_interval(row)
            if _row_in_window(row, row_start, row_end, start, end):
                if row["machine_id"] is not None:
                    machines.add(row["machine_id"])
                if row["operator_id"] is not None:
                    operators.add(row["operator_id"])
    return {"machine": sorted(machines), "operator": sorted(operators)}


def _record_task_order(
    order_map: Dict[str, Tuple[datetime, int]],
    task_ref: str,
    order_key: Tuple[datetime, int],
) -> None:
    existing = order_map.get(task_ref)
    if existing is None or order_key < existing:
        order_map[task_ref] = order_key


def _occupancy_groups(rows, start, end, constraints, occupancy: VersionOccupancy):
    planned_groups = defaultdict(lambda: defaultdict(list))
    actual_groups = defaultdict(lambda: defaultdict(list))
    task_ref_order: Dict[Tuple[str, str], Dict[str, Tuple[datetime, int]]] = defaultdict(dict)
    op_task_refs: Dict[str, str] = {}
    op_order: Dict[str, int] = {}
    keys = set()
    for index, row in enumerate(rows):
        if row["source"] == "external":
            continue
        row_start, row_end = row_interval(row)
        in_window = _row_in_window(row, row_start, row_end, start, end)
        low, high = max(start, row_start), min(end, row_end)
        if in_window:
            constraints.check(row, low, high, row_start=row_start, row_end=row_end)
        op_ref = row["operation_ref"]
        task_ref = row["task_ref"]
        op_task_refs[op_ref] = task_ref
        op_order[op_ref] = index
        for seg in occupancy.actual_segments(row):
            seg_low, seg_high = max(start, seg.start), min(end, seg.end)
            if seg_low >= seg_high:
                continue
            order_key = (seg_low, index)
            for kind, ref in (("machine", seg.machine_ref), ("operator", seg.operator_ref)):
                resource_key = (kind, occupancy.resource_key(kind, ref))
                actual_groups[resource_key][op_ref].append((seg_low, seg_high))
                _record_task_order(task_ref_order[resource_key], task_ref, order_key)
                keys.add(resource_key)
        if row["basis_kind"] != "execution_seed" and in_window:
            order_key = (low, index)
            for kind in ("machine", "operator"):
                key = row[kind + "_id"]
                if key is not None:
                    resource_key = (kind, key)
                    planned_groups[resource_key][op_ref].append((low, high))
                    _record_task_order(task_ref_order[resource_key], task_ref, order_key)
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
    planned_by_op = {op_ref: union(fragments) for op_ref, fragments in planned_ops.items()}
    actual_by_op = {op_ref: union(fragments) for op_ref, fragments in actual_ops.items()}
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
        (
            op_task_refs[op_ref],
            union(planned_by_op.get(op_ref, []) + actual_by_op.get(op_ref, [])),
        )
        for op_ref in sorted(set(planned_ops) | set(actual_ops), key=op_order.__getitem__)
    ]
    operation_count = len(ordered_op_intervals)
    row = public_resource(kind, key, resources, None)
    row["label"] = label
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
    occupancy: VersionOccupancy = calendar_facts["version_occupancy"]
    effective_resources = calendar_facts["merged_resources"]
    constraints = TaskConstraints(calendar_facts)
    planned_groups, actual_groups, task_refs, op_task_refs, op_order, keys = _occupancy_groups(
        rows, start, end, constraints, occupancy
    )
    calendars = calendar_facts["resources"]
    labels = {
        **{
            (kind, row[kind + "_id"]): row[kind + "_label"]
            for row in rows
            for kind in ("machine", "operator")
            if row[kind + "_id"] is not None
        },
        **occupancy.labels,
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
