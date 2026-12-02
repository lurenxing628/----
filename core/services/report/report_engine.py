"""Current workbench report calculations consume an already selected plan.

Utilization and downtime impact take two steps: ``ReportEngine.utilization_facts`` / ``downtime_facts`` read the
bounded raw rows inside the caller's read transaction, then ``utilization_report`` / ``downtime_report`` project
calendars and do the interval arithmetic in memory after that transaction is released."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, BinaryIO, Callable, ClassVar, Dict, Tuple

from core.models.report_export import ReportExport, ReportExportDecision
from core.models.schedule_plan_resolution import SchedulePlanResolution
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_WINDOW_DOWNTIMES, MAX_WINDOW_OPERATIONS
from core.services.capacity.resource_utilization_metrics import METRIC_VERSION
from core.shared.degradation import DegradationCollector
from data.repositories.machine_downtime_repo import MachineDowntimeRepository
from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository
from data.repositories.schedule_planned_basis_repo import SchedulePlannedBasisRepository

from .downtime_impact import compute_downtime_impact
from .utilization import group_utilization_rows, occupied_resource_keys, utilization_from_groups
from .utilization_calendars import read_resource_calendars, resource_ids_from_groups


def _report_window(start: date, end: date) -> Tuple[datetime, datetime]:
    """统计起日零点到止日次日零点。"""
    return datetime(start.year, start.month, start.day), datetime(end.year, end.month, end.day) + timedelta(days=1)


class ReportEngine:
    """Calculate current reports; workbench owns plan selection and exports."""

    XLSX_CONTENT_TYPE: ClassVar[str] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    EXPORT_DIRECT_MAX_ROWS: ClassVar[int] = 2000
    EXPORT_STREAM_MAX_ROWS: ClassVar[int] = 20000

    def __init__(self, conn, logger=None):
        self.conn = conn
        self.machine_downtime_repo = MachineDowntimeRepository(conn, logger=logger)
        self.plan_query_repo = SchedulePlanQueryRepository(conn, logger=logger)
        self.planned_basis_repo = SchedulePlannedBasisRepository(conn, logger=logger)

    @staticmethod
    def _bound_window_rows(rows):
        if len(rows) > MAX_WINDOW_OPERATIONS:
            raise WorkbenchCommandRejected(
                "query_too_large",
                "这个统计范围里的正式计划工序太多，一次读不完，报表没有生成。请缩小统计起日到止日的范围后重试。",
                413,
            )
        return rows

    @classmethod
    def build_export_decision(cls, estimated_rows: int) -> ReportExportDecision:
        if estimated_rows <= cls.EXPORT_DIRECT_MAX_ROWS:
            return ReportExportDecision(mode="direct", estimated_rows=estimated_rows)
        if estimated_rows <= cls.EXPORT_STREAM_MAX_ROWS:
            return ReportExportDecision(mode="stream", estimated_rows=estimated_rows)
        return ReportExportDecision(mode="reject_need_async", estimated_rows=estimated_rows)

    def _build_xlsx_export(
        self,
        *,
        filename: str,
        decision: ReportExportDecision,
        build_direct: Callable[[], BinaryIO],
        build_stream: Callable[[], BinaryIO],
    ) -> ReportExport:
        data = build_stream() if decision.mode == "stream" else build_direct()
        return ReportExport(
            filename=filename,
            content_type=self.XLSX_CONTENT_TYPE,
            data=data,
            estimated_rows=decision.estimated_rows,
        )

    def utilization_facts(self, resolution: SchedulePlanResolution, start: date, end: date) -> Dict[str, Any]:
        """读事务内：按计划基准只读统计窗口里占时长的本厂正时长正式计划工序原始行（外协与点事件在 SQL 层即排除，
        不计入上限），再按它们占用的设备、人员读日历投影要用的原始行；区间裁切和按资源分组留给读事务外的
        ``utilization_report``。"""
        start_dt, end_dt_excl = _report_window(start, end)
        schedule_rows = self._bound_window_rows(
            self.planned_basis_repo.list_detail_rows_between(
                version=resolution.version, start=start_dt, end=end_dt_excl, limit=MAX_WINDOW_OPERATIONS,
            )
        )
        resource_ids = resource_ids_from_groups(occupied_resource_keys(schedule_rows))
        return {
            "schedule_rows": schedule_rows,
            "calendar_facts": read_resource_calendars(self.conn, resource_ids, start_dt, end_dt_excl),
            "start_dt": start_dt,
            "end_dt_excl": end_dt_excl,
        }

    def downtime_facts(self, resolution: SchedulePlanResolution, start: date, end: date) -> Dict[str, Any]:
        """读事务内：统计窗口里的有效停机记录，再只读这些停机设备上当前版本 ``planned`` 计划行的正时长区间（点事件
        不占设备时长，不读也不计入上限），各自多读一行判断是否超限。窗口里没有停机就没有要对照的设备，不读计划行。"""
        start_dt, end_dt_excl = _report_window(start, end)
        downtime_rows = self.machine_downtime_repo.list_active_overlaps_with_machine_names(
            start_dt, end_dt_excl, limit=MAX_WINDOW_DOWNTIMES,
        )
        if len(downtime_rows) > MAX_WINDOW_DOWNTIMES:
            raise WorkbenchCommandRejected(
                "query_too_large",
                "这个统计范围里的停机记录太多，一次读不完，报表没有生成。请缩小统计起日到止日的范围后重试。",
                413,
            )
        machine_ids = {row["machine_id"] for row in downtime_rows}
        schedule_rows = [] if not machine_ids else self._bound_window_rows(
            self.plan_query_repo.list_planned_machine_spans_between(
                version=resolution.version, machine_ids=machine_ids,
                start=start_dt, end=end_dt_excl, limit=MAX_WINDOW_OPERATIONS,
            )
        )
        return {
            "downtime_rows": downtime_rows,
            "machine_ids": machine_ids,
            "schedule_rows": schedule_rows,
            "start_dt": start_dt,
            "end_dt_excl": end_dt_excl,
        }


def utilization_report(facts: Dict[str, Any]) -> Dict[str, Any]:
    """读事务外：把工序区间裁到统计窗口并按资源分组，逐资源投影日历，再按班表内占用并集算整窗占用率。"""
    degradation_collector = DegradationCollector()
    machine_rows, operator_rows = utilization_from_groups(
        group_utilization_rows(facts["schedule_rows"], facts["start_dt"], facts["end_dt_excl"]),
        start_dt=facts["start_dt"],
        end_dt_excl=facts["end_dt_excl"],
        calendars=facts["calendar_facts"].project(),
        degradation_collector=degradation_collector,
    )
    return {
        "metric_version": METRIC_VERSION,
        "metric_source": "planned",
        "machines": machine_rows,
        "operators": operator_rows,
        # 利用率计算只登记“资源容量算不出来”这一种降级。
        "report_degraded": bool(degradation_collector),
    }


def downtime_report(facts: Dict[str, Any]) -> Dict[str, Any]:
    """读事务外：同机停机段归并后裁到统计窗口，再和本厂工序求重叠。"""
    return {"machines": compute_downtime_impact(
        downtime_rows=facts["downtime_rows"],
        schedule_rows=facts["schedule_rows"],
        start_dt=facts["start_dt"],
        end_dt_excl=facts["end_dt_excl"],
    )}
