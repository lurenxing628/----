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

``PlanOccupancy`` selects the rows in Python — the frozen actual segments and in-window planned rows of each resource,
a point event counting only toward its resources' operations and task refs — registers them, the task feasibility
rows and one whole-window cell per resource in the plan read's frame, and after its single kernel call ``dto`` folds
the integer measures into the public occupancy. Operations are indexed by their last row, so a conflict segment's
task refs come back in plan order.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

from core.infrastructure.wire_codec import ProjectResponse
from core.models.duration import us_to_hours
from core.models.workbench_capacity_issues import issue
from core.services.workbench.facts.arrangement_segments import (
    ArrangementSegment,
    HistorySegment,
    arrangement_segments,
    occupied_segment_dtos,
)
from core.services.workbench.facts.history_documents import FrozenSegment
from core.services.workbench.facts.project_frame import ProjectFrame
from core.services.workbench.facts.resource_intervals import OccupancyQueries
from core.services.workbench.facts.resource_projection import RESOURCE_METRIC_VERSION
from core.shared.local_datetime import LocalWindow, datetime_to_us, row_interval, us_to_iso

from .calendar_context import public_resource
from .occupancy_constraints import RowConstraints


def planned_in_window(row: Mapping[str, Any], window: LocalWindow) -> bool:
    """Whether a selected row is one of the window's plan arrangements, the rows occupancy plans and task feasibility
    checks: internal, not an execution seed, and inside ``window`` — a point event at ``start <= t < end`` (or at the
    end itself when the window includes it), a positive row strictly meeting it."""
    if row["source"] != "internal" or row["basis_kind"] == "execution_seed":
        return False
    start_us, end_us = window.bounds_us
    if row["is_point_event"]:
        at = row["start_us"]
        return start_us <= at < end_us or window.end_inclusive and at == end_us
    return row["start_us"] < end_us and row["end_us"] > start_us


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

    def window_segments(self, row: Mapping[str, Any], window: LocalWindow) -> Iterator[Tuple[FrozenSegment, int, int]]:
        """The row's frozen actual segments with a positive length inside ``window``, each with its unclipped
        microsecond bounds; an actual segment is never a point, so the window's end point adds none."""
        start_us, end_us = window.bounds_us
        for seg in self.actual_segments(row):
            low, high = datetime_to_us(seg.start), datetime_to_us(seg.end)
            if max(start_us, low) < min(end_us, high):
                yield seg, low, high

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
                None if row["machine_ref"] is None else {"ref": row["machine_ref"], "label": row["machine_label"]}
            ),
            operator=(
                None if row["operator_ref"] is None else {"ref": row["operator_ref"], "label": row["operator_label"]}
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
    refs = list(dict.fromkeys(ref for seg in used_segments for ref in (seg.machine_ref, seg.operator_ref)))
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
        **{kind: {**resources[kind], **occupancy.identities[kind]} for kind in ("machine", "operator")},
    }


def occupancy_resource_ids(
    rows: Sequence[Mapping[str, Any]],
    window: LocalWindow,
    occupancy: VersionOccupancy,
) -> Dict[str, List[str]]:
    """按窗口内真实占用（冻结历史段 + 非执行种子行的计划段）收集所涉设备与人员查找键。"""
    machines, operators = set(), set()
    for row in rows:
        if row["source"] != "internal":
            continue
        for seg, _low, _high in occupancy.window_segments(row, window):
            machines.add(occupancy.resource_key("machine", seg.machine_ref))
            operators.add(occupancy.resource_key("operator", seg.operator_ref))
        if planned_in_window(row, window):
            if row["machine_id"] is not None:
                machines.add(row["machine_id"])
            if row["operator_id"] is not None:
                operators.add(row["operator_id"])
    return {"machine": sorted(machines), "operator": sorted(operators)}


def _record_task_order(
    order_map: Dict[str, Tuple[int, int]],
    task_ref: str,
    order_key: Tuple[int, int],
) -> None:
    existing = order_map.get(task_ref)
    if existing is None or order_key < existing:
        order_map[task_ref] = order_key


class PlanOccupancy:
    """One selection's occupancy in a plan read's frame. The frame's directory must hold
    ``occupancy_resource_ids`` of the selection (``PlanCalendarRead.ids``); ``sources`` are the calendar facts it read
    (None when over a read limit), the same ones the frame's calendar context encodes."""

    def __init__(
        self,
        frame: ProjectFrame,
        *,
        selected,
        occupancy: VersionOccupancy,
        sources: Optional[Mapping[str, Any]],
        include_segments: bool,
    ):
        rows, window = selected.rows, selected.window
        start_us = window.bounds_us[0]
        self.selected, self.occupancy = selected, occupancy
        self.constraints = RowConstraints(frame, sources, window)
        self.queries = OccupancyQueries(frame)
        source = self.queries.source(*window.bounds_us, cross_window=False)
        op_order: Dict[str, int] = {}
        self.op_task_refs: Dict[str, str] = {}
        operations: Dict[Tuple[str, str], set] = defaultdict(set)
        # 任务次序按它在这个资源上窗口内最早的时刻（微秒）与行序。
        task_order: Dict[Tuple[str, str], Dict[str, Tuple[int, int]]] = defaultdict(dict)
        # (起, 止, 工序, 设备键, 人员键, 是否实绩, 核对的计划行)
        arranged: List[Tuple[int, int, str, Optional[str], Optional[str], bool, Optional[Mapping[str, Any]]]] = []
        for index, row in enumerate(rows):
            if row["source"] == "external":
                continue
            op_ref, task_ref = row["operation_ref"], row["task_ref"]
            self.op_task_refs[op_ref] = task_ref
            op_order[op_ref] = index
            for seg, low, high in occupancy.window_segments(row, window):
                keys = {
                    kind: occupancy.resource_key(kind, ref)
                    for kind, ref in (("machine", seg.machine_ref), ("operator", seg.operator_ref))
                }
                for kind, key in keys.items():
                    operations[kind, key].add(op_ref)
                    _record_task_order(task_order[kind, key], task_ref, (max(start_us, low), index))
                arranged.append((low, high, op_ref, keys["machine"], keys["operator"], True, None))
            if planned_in_window(row, window):
                for kind in ("machine", "operator"):
                    key = row[kind + "_id"]
                    if key is not None:
                        operations[kind, key].add(op_ref)
                        _record_task_order(task_order[kind, key], task_ref, (max(start_us, row["start_us"]), index))
                arranged.append(
                    (row["start_us"], row["end_us"], op_ref, row["machine_id"], row["operator_id"], False, row)
                )
        ranked = sorted({item[2] for item in arranged}, key=op_order.__getitem__)
        self.op_refs = {rank: op_ref for rank, op_ref in enumerate(ranked)}
        op_index = {op_ref: rank for rank, op_ref in self.op_refs.items()}
        for low, high, op_ref, machine, operator, actual, row in arranged:
            arrangement = frame.arrangement(low, high, op_index[op_ref], machine, operator)
            if low < high:
                self.queries.row(source, arrangement, actual=actual)
            if row is not None:
                self.constraints.row(row, arrangement)
        self.operations = operations
        self.task_refs = {
            key: [ref for ref, _ in sorted(refs.items(), key=lambda item: item[1])] for key, refs in task_order.items()
        }
        self.cells = {}
        for kind, key in sorted(operations):
            subject = self.queries.subject(
                source, kind, key, segments=True, multi_only=not include_segments, conflict_segments=True
            )
            self.cells[kind, key] = subject, self.queries.window(subject, *window.bounds_us, whole=True)
        self.constraints.submit()
        self.queries.submit()

    def dto(self, response: ProjectResponse, calendar_facts, *, scope) -> Dict[str, Any]:
        """``calendar_facts`` are ``plan_calendar_dto``'s private facts of the same frame."""
        result = self.queries.decode(response)
        calendars = calendar_facts["resources"]
        rows = self.selected.rows
        labels = {
            **{
                (kind, row[kind + "_id"]): row[kind + "_label"]
                for row in rows
                for kind in ("machine", "operator")
                if row[kind + "_id"] is not None
            },
            **self.occupancy.labels,
        }
        public = []
        segments_complete = True
        for (kind, key), (subject, query) in self.cells.items():
            facts = result.subject(subject)
            row = self._resource(
                kind,
                key,
                result.cell(query).measures,
                facts,
                calendars[kind][key] if calendars is not None else None,
                calendar_facts["merged_resources"],
                labels[kind, key],
            )
            public.append(row)
            segments_complete = segments_complete and not facts.segments_truncated
        # 班表因范围、组合或记录超限读不出时，整份占用先说明这条具体原因，再列各安排的约束问题。
        reason = calendar_facts["reason"]
        issues = ([issue(reason)] if reason is not None else []) + RowConstraints.issues(response)
        states = [row["state"] for row in public]
        state = (
            "available"
            if all(value == "available" for value in states)
            else "unavailable"
            if all(value == "unavailable" for value in states)
            else "partial"
        )
        return {
            "state": state,
            "plan_ref": scope.plan_ref,
            "time_scope": self.selected.time_scope,
            "basis": "selected_plan_only",
            "resources": public,
            "issues": issues,
            "segments_complete": segments_complete,
        }

    def _resource(self, kind, key, cell, facts, calendar, resources, label):
        row = public_resource(kind, key, resources, None)
        row["label"] = label
        available = calendar is not None and calendar["state"] == "available"
        issues = list(calendar["issues"]) if calendar is not None else [issue("calendar_unavailable")]
        row.update(
            arranged_hours=us_to_hours(cell.span_summed_us),
            occupied_hours=us_to_hours(cell.span_occupied_us),
            overlap_hours=us_to_hours(cell.conflict_overlap_span_us),
            excess_arranged_hours=us_to_hours(cell.span_summed_us - cell.span_occupied_us),
        )
        conflict_segments = None
        if available:
            cap = cell.cap_us
            if cap == 0:
                issues.append(issue("zero_available_capacity"))
            conflict_segments = [
                {
                    "start": us_to_iso(seg.start_us),
                    "end": us_to_iso(seg.end_us),
                    "concurrent_operations": seg.layers,
                    "task_refs": [self.op_task_refs[self.op_refs[op]] for op in seg.ops],
                }
                for seg in facts.conflict_segments
            ]
            row.update(
                available_hours=us_to_hours(cap),
                available_occupied_hours=us_to_hours(cell.occupied_us),
                outside_available_hours=us_to_hours(cell.span_occupied_us - cell.occupied_us),
                capacity_shortfall_hours=us_to_hours(max(0, cell.load_us - cap)),
                utilization=float(Fraction(cell.occupied_us, cap)) if cap > 0 else None,
                available_overlap_hours=us_to_hours(cell.conflict_avail_overlap_us),
                has_overlap=bool(conflict_segments),
                capacity_insufficient=cell.load_us > cap,
            )
        else:
            row.update(
                dict.fromkeys(
                    (
                        "available_hours",
                        "available_occupied_hours",
                        "outside_available_hours",
                        "capacity_shortfall_hours",
                        "utilization",
                        "available_overlap_hours",
                        "has_overlap",
                        "capacity_insufficient",
                    )
                )
            )
        row.update(
            state="available" if available else "unavailable",
            operation_count=len(self.operations[kind, key]),
            task_refs=self.task_refs[kind, key],
            capacity_basis=calendar["basis"] if calendar is not None else "unknown",
            metric_version=RESOURCE_METRIC_VERSION,
            outside_calendar_basis="reservation_span_outside_work_calendar",
            conflict_basis="work_calendar_reservation_overlap",
            issues=issues,
            conflict_segments=conflict_segments,
            segments=[
                {"start": us_to_iso(seg.start_us), "end": us_to_iso(seg.end_us), "concurrent_operations": seg.layers}
                for seg in facts.segments
            ],
        )
        return row
