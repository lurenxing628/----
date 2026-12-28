"""Current workbench report calculations consume an already selected plan.

Utilization and downtime impact take two steps: ``ReportEngine.utilization_facts`` / ``downtime_facts`` read the
bounded raw rows inside the caller's read transaction, then, after that transaction is released, each report sends
the stored integer microseconds to the aps-solver kernel in one round trip and converts its integer results to hours
once at the exit: ``utilization_report`` asks for each occupied resource's calendar projection over the report window
together with its occupancy against that calendar (calendar days and plan occupancy in one frame), and
``downtime_report`` for the machine-window downtime summary."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from fractions import Fraction
from types import MappingProxyType
from typing import Any, ClassVar, Dict, List, Mapping, Optional, Tuple

from core.infrastructure.kernel_session import default_kernel_session
from core.infrastructure.wire_codec import (
    BIT_DOWNTIME_OVERLAP,
    PROJECT_MODE_MACHINE_WINDOW_SUMMARY,
    DowntimeInputRow,
    OccCellRow,
    ProjectRequest,
    TaskInputRow,
)
from core.models.duration import rounded_hours
from core.models.schedule_plan_resolution import SchedulePlanResolution
from core.models.workbench_capacity_issues import issue
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_WINDOW_DOWNTIMES, MAX_WINDOW_OPERATIONS
from core.services.workbench.facts.calendar_days import CalendarDayQueries, epoch_date
from core.services.workbench.facts.calendar_facts import (
    CalendarFacts,
    ProjectionLimit,
    calendar_read_limit,
    calendar_read_span,
)
from core.services.workbench.facts.calendar_inputs import facts_calendar_encoder
from core.services.workbench.facts.history_documents import group_frozen_segments
from core.services.workbench.facts.project_frame import ProjectFrame
from core.services.workbench.facts.resource_intervals import OccupancyQueries
from core.services.workbench.plan.occupancy import build_version_occupancy
from core.shared.local_datetime import LocalWindow, datetime_to_us
from data.repositories.machine_downtime_repo import MachineDowntimeRepository
from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository
from data.repositories.schedule_version_archive_repo import ScheduleVersionArchiveRepository
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository

# 整窗占用率的计算方式版本：班表内有效占用 ÷ 机位可用容量，导出与页面一并标注。
METRIC_VERSION = "available_occupancy_v2"
_KINDS = ("machine", "operator")


def _report_window(start: date, end: date) -> Tuple[datetime, datetime]:
    """统计起日零点到止日次日零点。"""
    return datetime(start.year, start.month, start.day), datetime(end.year, end.month, end.day) + timedelta(days=1)


class ReportEngine:
    """Calculate current reports; workbench owns plan selection and exports."""

    XLSX_CONTENT_TYPE: ClassVar[str] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    EXPORT_MAX_ROWS: ClassVar[int] = 20000

    def __init__(self, conn, logger=None):
        self.conn = conn
        self.machine_downtime_repo = MachineDowntimeRepository(conn, logger=logger)
        self.plan_query_repo = SchedulePlanQueryRepository(conn, logger=logger)
        self.archive_repo = ScheduleVersionArchiveRepository(conn, logger=logger)
        self.identity_repo = WorkbenchIdentityRepository(conn, logger=logger)

    @staticmethod
    def _bound_window_rows(rows):
        if len(rows) > MAX_WINDOW_OPERATIONS:
            raise WorkbenchCommandRejected(
                "query_too_large",
                "这个统计范围里的正式计划工序太多，一次读不完，报表没有生成。请缩小统计起日到止日的范围后重试。",
                413,
            )
        return rows

    def utilization_facts(self, resolution: SchedulePlanResolution, start: date, end: date) -> Dict[str, Any]:
        """读事务内：按本版在用自制工序读取统计窗口里占时长的正时长计划余段与冻结历史实占段（按工序数计上限，
        外协、点事件与已退出在用的行在 SQL 层即排除），复用 ``plan/occupancy.py`` 完成永久资源身份映射与
        ``arrangement_segments`` 分段展开，再按所涉活跃设备、人员读取日历上下文原始行；投影与占用计算留给读事务外的
        ``utilization_report``。"""
        start_dt, end_dt_excl = _report_window(start, end)
        win_start_us, win_end_us = datetime_to_us(start_dt), datetime_to_us(end_dt_excl)
        schedule_rows = self._bound_window_rows(
            self.plan_query_repo.list_utilization_operation_rows(
                version=resolution.version,
                start=start_dt,
                end=end_dt_excl,
                limit=MAX_WINDOW_OPERATIONS,
            )
        )
        op_refs = [row["operation_ref"] for row in schedule_rows]
        frozen_by_op = (
            group_frozen_segments(self.archive_repo.list_frozen_segments(resolution.version, operation_refs=op_refs))
            if op_refs
            else {}
        )
        occupancy = build_version_occupancy(frozen_by_op, schedule_rows, self.identity_repo.map_by_refs)
        segments: List[Dict[str, Any]] = []
        resource_sets: Dict[str, set] = {kind: set() for kind in _KINDS}
        for row in schedule_rows:
            op_ref = row["operation_ref"]
            for seg in occupancy.row_segments(row):
                seg_start_us, seg_end_us = datetime_to_us(seg.start), datetime_to_us(seg.end)
                if seg_start_us >= win_end_us or seg_end_us <= win_start_us:
                    continue
                is_actual = seg.role == "actual"
                if is_actual:
                    machine_key = occupancy.resource_key("machine", seg.machine["ref"])
                    operator_key = occupancy.resource_key("operator", seg.operator["ref"])
                    machine_label, operator_label = seg.machine["label"], seg.operator["label"]
                else:
                    machine_key, operator_key = row["machine_id"], row["operator_id"]
                    machine_label, operator_label = row["machine_label"], row["operator_label"]
                if machine_key is not None:
                    resource_sets["machine"].add(machine_key)
                if operator_key is not None:
                    resource_sets["operator"].add(operator_key)
                segments.append(
                    {
                        "operation_ref": op_ref,
                        "start_us": seg_start_us,
                        "end_us": seg_end_us,
                        "machine_key": machine_key,
                        "machine_label": machine_label,
                        "operator_key": operator_key,
                        "operator_label": operator_label,
                        "actual": is_actual,
                    }
                )
        resource_ids = {kind: sorted(resource_sets[kind]) for kind in _KINDS}
        calendar_rows, calendar_limit = None, None
        if resource_ids["machine"] or resource_ids["operator"]:
            span = calendar_read_span(LocalWindow(start_dt, end_dt_excl, end_inclusive=False))
            calendar_limit = calendar_read_limit(span.natural_days, span.policy_days, resource_ids)
            if calendar_limit is None:
                reader = CalendarFacts(self.conn)
                try:
                    reader.calendar(
                        span.first_policy_date.isoformat(),
                        span.last_policy_date.isoformat(),
                        resource_ids["operator"],
                    )
                    reader.resource_states(
                        resource_ids["machine"],
                        resource_ids["operator"],
                        start_dt,
                        end_dt_excl,
                    )
                    calendar_rows = reader.rows
                except ProjectionLimit as exc:
                    calendar_limit = str(exc)
        resolved_identities = {
            kind: {key: ident.ref for key, ident in occupancy.identities[kind].items() if key in resource_sets[kind]}
            for kind in _KINDS
        }
        return {
            "segments": segments,
            "resource_ids": resource_ids,
            "resolved_identities": resolved_identities,
            "calendar_rows": calendar_rows,
            "calendar_limit": calendar_limit,
            "start_dt": start_dt,
            "end_dt_excl": end_dt_excl,
        }

    def downtime_facts(self, resolution: SchedulePlanResolution, start: date, end: date) -> Dict[str, Any]:
        """读事务内：统计窗口里的有效停机记录，再只读这些停机设备上当前版本 ``planned`` 计划行的正时长区间（点事件
        不占设备时长，不读也不计入上限），各自多读一行判断是否超限。窗口里没有停机就没有要对照的设备，不读计划行。"""
        start_dt, end_dt_excl = _report_window(start, end)
        downtime_rows = self.machine_downtime_repo.list_active_overlaps_with_machine_names(
            start_dt,
            end_dt_excl,
            limit=MAX_WINDOW_DOWNTIMES,
        )
        if len(downtime_rows) > MAX_WINDOW_DOWNTIMES:
            raise WorkbenchCommandRejected(
                "query_too_large",
                "这个统计范围里的停机记录太多，一次读不完，报表没有生成。请缩小统计起日到止日的范围后重试。",
                413,
            )
        machine_ids = {row["machine_id"] for row in downtime_rows}
        schedule_rows = (
            []
            if not machine_ids
            else self._bound_window_rows(
                self.plan_query_repo.list_planned_machine_spans_between(
                    version=resolution.version,
                    machine_ids=machine_ids,
                    start=start_dt,
                    end=end_dt_excl,
                    limit=MAX_WINDOW_OPERATIONS,
                )
            )
        )
        return {
            "downtime_rows": downtime_rows,
            "machine_ids": machine_ids,
            "schedule_rows": schedule_rows,
            "start_dt": start_dt,
            "end_dt_excl": end_dt_excl,
        }


def _resource_groups(segments) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """每个被占用的设备、人员：窗口内不同工序数（按 ``operation_ref`` 去重）与名称。"""
    groups: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for seg in segments:
        op_ref = seg["operation_ref"]
        for kind in _KINDS:
            key = seg[kind + "_key"]
            if key is None:
                continue
            group = groups.setdefault((kind, key), {"op_refs": set(), "label": None})
            group["op_refs"].add(op_ref)
            group["label"] = seg[kind + "_label"]
    return {res: {"task_count": len(info["op_refs"]), "label": info["label"]} for res, info in groups.items()}


#: 一个资源的整窗占用格（容量未知时为 None）与日历问题。
_Measured = Tuple[Optional[OccCellRow], List[Dict[str, Any]]]


def _project_utilization(facts, groups) -> Dict[Tuple[str, str], _Measured]:
    """每个资源的整窗占用格（容量未知时为 None）连同日历问题。整份报表一帧：
    日历日位给出各资源在统计窗上的逐日已知判定，占用位在同一投影上按工序编号归并多段算整窗容量与占用；
    资源记录缺失或日历未读时不查。"""
    rows, limit = facts["calendar_rows"], facts["calendar_limit"]
    result: Dict[Tuple[str, str], _Measured] = {}
    if rows is None:
        result.update((key, (None, [issue(limit)])) for key in groups)
        return result
    machines = {row["machine_id"]: row for row in rows["machines"]}
    operators = {row["operator_id"]: row for row in rows["operators"]}
    records = {"machine": machines, "operator": operators}
    result.update((key, (None, [issue("resource_missing")])) for key in groups if key[1] not in records[key[0]])
    queried = [key for key in groups if key not in result]
    if not queried:
        return result
    frame = ProjectFrame(facts["resource_ids"]["machine"], facts["resource_ids"]["operator"])
    frame.calendar(facts_calendar_encoder(rows, machines=machines, operators=operators))
    days = CalendarDayQueries(frame)
    occupancy = OccupancyQueries(frame)
    bounds = datetime_to_us(facts["start_dt"]), datetime_to_us(facts["end_dt_excl"])
    source = occupancy.source(*bounds, cross_window=False)
    op_index: Dict[str, int] = {}
    for seg in facts["segments"]:
        op = op_index.setdefault(seg["operation_ref"], len(op_index))
        arrangement = frame.arrangement(seg["start_us"], seg["end_us"], op, seg["machine_key"], seg["operator_key"])
        occupancy.row(source, arrangement, actual=seg["actual"])
    day_handles = [days.projection(kind, key, *bounds) for kind, key in queried]
    occ_handles = [occupancy.window(occupancy.subject(source, kind, key), *bounds, whole=True) for kind, key in queried]
    days.submit(need_pieces=False, need_owned=False)
    occupancy.submit()
    response = frame.run()
    calendar_days = days.decode(response)
    occ_result = occupancy.decode(response)
    for key, day_handle, occ_handle in zip(queried, day_handles, occ_handles):
        projection = calendar_days.projection(day_handle)
        unknown = projection.first_unknown()
        if unknown is not None:
            result[key] = (None, [issue("calendar_invalid", policy_date=epoch_date(unknown.day).isoformat())])
        else:
            result[key] = (occ_result.cell(occ_handle).measures, [])
    return result


def utilization_report(facts: Dict[str, Any]) -> Dict[str, Any]:
    """读事务外：按资源汇总统计窗口里的真实分段占用（冻结实占 + 计划余段），一次内核调用投影各资源的日历并算班表内占用，
    再换算成整窗占用率。同类资源按班表内占用的整数微秒从大到小排，容量算不出来的排最后，同值按编号。"""
    groups = _resource_groups(facts["segments"])
    measured = _project_utilization(facts, groups)
    result: Dict[str, List[Dict[str, Any]]] = {kind: [] for kind in _KINDS}
    exact_sort_keys: Dict[Tuple[str, str], Mapping[str, Any]] = {}

    def occupied_order(resource):
        cell = measured[resource][0]
        return cell is None, 0 if cell is None else -cell.occupied_us, resource[1]

    for kind, key in sorted(groups, key=occupied_order):
        group = groups[kind, key]
        cell, issues = measured[kind, key]
        measures, sort_keys = _utilization_measures(cell, issues)
        row = {
            kind + "_id": key,
            kind + "_name": group["label"],
            "task_count": group["task_count"],
            **measures,
            "metric_version": METRIC_VERSION,
        }
        result[kind].append(row)
        exact_sort_keys[(kind, key)] = sort_keys
    return {
        "metric_version": METRIC_VERSION,
        "metric_source": "planned",
        "machines": result["machine"],
        "operators": result["operator"],
        "exact_sort_keys": MappingProxyType(exact_sort_keys),
        # 利用率报表只有“资源容量算不出来”这一种降级。
        "report_degraded": any(cell is None for cell, _issues in measured.values()),
    }


def _utilization_measures(
    cell: Optional[OccCellRow], issues: List[Dict[str, Any]]
) -> Tuple[Dict[str, Any], Mapping[str, Any]]:
    """一行的公开指标与精确排序键一次从占用格取出：时长在整数微秒上相减后各从精确有理数舍入一次成小时（保留 6 位）；
    占用率（6 位）与百分比（2 位）各自从整数微秒的精确比值舍入一次，排序键保留整数微秒与精确 ``Fraction`` 比例；
    容量未知时全为空，计算说明列出日历问题；可用工时为 0 时保留真实时长、占用率为空并说明。"""
    if cell is None:
        return (
            {
                "hours": None,
                "capacity_hours": None,
                "utilization": None,
                "summed_load_hours": None,
                "overlap_hours": None,
                "outside_calendar_hours": None,
                "utilization_percent": None,
                "availability_note": "；".join(item["message"] for item in issues),
            },
            MappingProxyType(
                {
                    "hours": None,
                    "capacity_hours": None,
                    "utilization_percent": None,
                    "summed_load_hours": None,
                    "overlap_hours": None,
                    "outside_calendar_hours": None,
                }
            ),
        )
    capacity, occupied, load, span = cell.cap_us, cell.occupied_us, cell.load_us, cell.span_occupied_us
    overlap = cell.avail_excess_us
    outside = span - occupied
    measured = capacity > 0
    percent_exact = Fraction(occupied * 100, capacity) if measured else None
    return (
        {
            "hours": rounded_hours(occupied, ndigits=6),
            "capacity_hours": rounded_hours(capacity, ndigits=6),
            "utilization": float(round(Fraction(occupied, capacity), 6)) if measured else None,
            "summed_load_hours": rounded_hours(load, ndigits=6),
            "overlap_hours": rounded_hours(overlap, ndigits=6),
            "outside_calendar_hours": rounded_hours(outside, ndigits=6),
            "utilization_percent": float(round(percent_exact, 2)) if percent_exact is not None else None,
            "availability_note": "" if measured else "此范围无可用工时",
        },
        MappingProxyType(
            {
                "hours": occupied,
                "capacity_hours": capacity,
                "utilization_percent": percent_exact,
                "summed_load_hours": load,
                "overlap_hours": overlap,
                "outside_calendar_hours": outside,
            }
        ),
    )


def downtime_report(facts: Dict[str, Any]) -> Dict[str, Any]:
    """读事务外：内核把同机严格重叠的停机归并（首尾相接的两条仍是两段）后裁到统计窗口，再和这些设备上的本厂计划
    工序求重叠时长与（停机段, 工序）相交对数；停机条数按原始记录计。设备按原值主键区分，按归并停机的整数微秒从大到小排（同值按
    编号），出口从整数微秒一次舍入成两位小数的小时。"""
    downtime_rows = facts["downtime_rows"]
    if not downtime_rows:
        return {"machines": [], "exact_sort_keys": MappingProxyType({})}
    machine_index: Dict[str, int] = {}
    machines: List[Tuple[str, Any]] = []
    for row in downtime_rows:
        if row["machine_id"] not in machine_index:
            machine_index[row["machine_id"]] = len(machines)
            machines.append((row["machine_id"], row["machine_name"]))
    response = default_kernel_session().project(
        ProjectRequest(
            output_mask=BIT_DOWNTIME_OVERLAP,
            mode=PROJECT_MODE_MACHINE_WINDOW_SUMMARY,
            max_intersections=0,
            machine_count=len(machines),
            operator_count=0,
            window_start_us=datetime_to_us(facts["start_dt"]),
            window_end_excl_us=datetime_to_us(facts["end_dt_excl"]),
            downtimes=[
                DowntimeInputRow(machine_index[row["machine_id"]], row["start_us"], row["end_us"], row_id)
                for row_id, row in enumerate(downtime_rows)
            ],
            tasks=[
                TaskInputRow(True, machine_index[row["machine_id"]], row["start_us"], row["end_us"])
                for row in facts["schedule_rows"]
            ],
            gantt_tasks=[],
            gantt_predecessors=[],
            gantt_segments=[],
        )
    )
    items = []
    exact_sort_keys: Dict[Tuple[str, str], Mapping[str, Any]] = {}
    for impact in sorted(
        response.machine_impacts, key=lambda impact: (-impact.merged_window_us, machines[impact.machine_idx][0])
    ):
        machine_id, machine_name = machines[impact.machine_idx]
        items.append(
            {
                "machine_id": machine_id,
                "machine_name": machine_name,
                "downtime_hours": rounded_hours(impact.merged_window_us, ndigits=2),
                "downtime_count": impact.raw_count,
                "schedule_overlap_hours": rounded_hours(impact.overlap_us, ndigits=2),
                "schedule_overlap_count": impact.overlap_pair_count,
            }
        )
        exact_sort_keys[("machine", machine_id)] = MappingProxyType(
            {
                "downtime_hours": impact.merged_window_us,
                "schedule_overlap_hours": impact.overlap_us,
            }
        )
    return {"machines": items, "exact_sort_keys": MappingProxyType(exact_sort_keys)}
