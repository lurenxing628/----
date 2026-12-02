"""Read-only plan/execution composition; execution arithmetic belongs to the ledger."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import fsum
from typing import Iterator, Optional

from core.models.content import content_text
from core.models.hours import exact_hours_text
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_WINDOW_REPORTS
from core.services.execution.ledger_reader import ExecutionLedgerReadScope, ReportEventLimit
from core.services.workbench.facts.execution_values import execution_deviation
from core.services.workbench.facts.gantt_graph import project_scoped_gantt_graph
from core.services.workbench.facts.source_revisions import ACTUAL_GANTT_SOURCE_KEYS, read_source_revisions
from core.services.workbench.plan.projection import (
    project_plan,
    project_tasks,
    resource_directory,
    resource_ref,
    row_resource_entries,
)
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from core.services.workbench.plan.read_context import PlanReadContext
from data.repositories.schedule_planned_basis_repo import SchedulePlannedBasisRepository

from .ledger import ExecutionLedgerService, LedgerWindow

# 现场实际甘特的响应与 CSV 字节上限，单窗的 32 MiB 装不下，单独取值。满载实测（20000 道工序、50000 条报工）：
# 整窗 JSON 107,527,091 B（约 102.5 MiB），CSV 51,346,701 B；按 1.25 倍余量取不小于它的 2 的幂，定为 256 MiB。
MAX_ACTUAL_RESPONSE_BYTES = 256 * 1024 * 1024


def _bind_deviations(data, clock_dt):
    for item in data["items"]:
        item["deviation"] = execution_deviation(item["task"]["end"], item["execution"], clock_dt)


def bind_item_deviations(data, as_of):
    """Derive each item's finish/unclosed deviation against the pinned snapshot clock."""
    _bind_deviations(data, datetime.fromisoformat(as_of))
    return data


def bind_axis_time(data, as_of):
    """The visible clock is derived from the pinned as_of, not the browser clock."""
    clock_dt = datetime.fromisoformat(as_of)
    _bind_deviations(data, clock_dt)
    clock = clock_dt.replace(minute=0, second=0, microsecond=0)
    start = clock.isoformat(timespec="seconds")
    end = (clock + timedelta(hours=1)).isoformat(timespec="seconds")
    data["axis_span"] = {"start": min(data["axis_span"]["start"], start), "end": max(data["axis_span"]["end"], end)}
    data["execution_summary"] = _execution_summary(data)
    return data


def _execution_summary(data):
    items = data["items"]
    complete = sum(item["deviation"]["complete"] for item in items)
    pending = sum(item["execution"]["execution_state"] == "unreported" for item in items)
    values = [item["deviation"]["finish_deviation_minutes"] for item in items
              if item["deviation"]["finish_deviation_minutes"] is not None]
    return {
        "complete": complete,
        "reported": len(items) - complete - pending,
        "pending": pending,
        "average_finish_deviation_minutes": round(fsum(values) / len(values), 2) if values else None,
        "known_finish_count": len(values),
        "scope": "full_response_cohort",
    }


def _merge_resources(planned, actual):
    resources = {row["ref"]: row for row in planned}
    for kind, key in (("machine", "machines"), ("operator", "operators")):
        for row in actual[key]:
            public = {"kind": kind, "ref": row["ref"], "business_code": row["business_code"], "label": row["label"]}
            resources.setdefault(row["ref"], public)
    return [resources[key] for key in sorted(resources)]


@contextmanager
def _window_report_limit() -> Iterator[ReportEventLimit]:
    """有效报工条数在台账分块装载时就按上限把关，超了不再读后面的分块、不投影也不查资源。"""
    try:
        yield ReportEventLimit(
            MAX_WINDOW_REPORTS,
            f"所选范围超过一次能读的 {MAX_WINDOW_REPORTS} 条报工上限，系统没有返回截断后的记录。",
            effective_reports=True,
        )
    except WorkbenchCommandRejected as exc:
        if exc.code == "query_too_large":
            raise WorkbenchCommandRejected(exc.code,
                str(exc) + " 请缩小计划完工日期范围或减少所选批次后重试。", exc.status) from exc
        raise


def _items(tasks, projection):
    by_operation = projection["projections"]
    return [{"task": task, "execution": by_operation[task["operation_ref"]]} for task in tasks]


def _add_exact_hours(items):
    """Give each effective report its exact hours text for the browser's exact local group totals.

    ``exact_hours_text`` encodes the admitted value, whose ``hours_text`` is the stored text, so this is the
    stored exact amount in canonical form (the same path as ``sum_hours``); None stays unknown. The report
    dicts are this read's own ``ExecutionProjection.to_dict`` output, shared with no cache.
    """
    for item in items:
        for report in item["execution"]["reports"]:
            hours = report["effective_processing_hours"]
            report["effective_processing_hours_exact"] = None if hours is None else exact_hours_text(hours)


def _span(plan_span, items):
    times = [plan_span["start"], plan_span["end"]]
    for item in items:
        # 执行种子任务画的是原计划条，可能早于这份计划的跨度。
        times.extend((item["task"]["start"], item["task"]["end"]))
        e = item["execution"]
        for report in e["reports"]:
            times.extend(value for value in (report["actual_start"], report["actual_end"]) if value is not None)
        times.extend(value for value in (e["first_actual_start"], e["confirmed_finish"]) if value is not None)
    return {"start": min(times), "end": max(times)}


@dataclass
class ActualGanttReadScope:
    """One read transaction shared by the plan context and execution ledger."""

    plan_context: PlanReadContext
    ledger_scope: ExecutionLedgerReadScope
    state: Optional[str] = None


class ActualGanttService:
    def __init__(self, conn, logger=None):
        self.conn = conn
        self.plans = WorkbenchPlanQueryService(conn, logger)
        self.ledger = ExecutionLedgerService(conn)
        self.planned_basis = SchedulePlannedBasisRepository(conn, logger)

    @contextmanager
    def read_snapshot(self) -> Iterator[ActualGanttReadScope]:
        with self.plans.read_snapshot() as plan_context:
            with self.ledger.read_snapshot(plan_catalog=plan_context.catalog) as ledger_scope:
                yield ActualGanttReadScope(plan_context=plan_context, ledger_scope=ledger_scope)

    def snapshot_state(self, gantt_scope: ActualGanttReadScope):
        # 报工台账各表的写入由触发器推进 execution_ledger，指纹只绑实际甘特真实读取的来源修订。
        if gantt_scope.state is None:
            gantt_scope.state = content_text({
                "revisions": read_source_revisions(self.conn, ACTUAL_GANTT_SOURCE_KEYS),
            })
        return gantt_scope.state

    def _resource_rows(self, rows, resources, scope):
        """The window rows the resource filter shows: planned on the resource, or with an effective report
        recording it. Only these reach the ledger, so other resources' reports never use up the filter's report
        limit."""
        kind = scope.resource_type
        reported = self.ledger.repo.operations_recording_resource(
            kind, scope.resource_ref, [row["operation_ref"] for row in rows])
        return [row for row in rows
                if resource_ref(row, kind, resources) == scope.resource_ref or row["operation_ref"] in reported]

    def _execution(self, ledger_scope: ExecutionLedgerReadScope, scope, rows):
        """Without a resource filter: the whole window loads once, and its loaded reports name its resources."""
        with _window_report_limit() as event_limit:
            window = self.ledger.workspace_window(
                ledger_scope, scope.plan_ref, [row["operation_ref"] for row in rows],
                include_history=False, event_limit=event_limit,
            )
        return window.project()

    def _resource_execution(self, ledger_scope: ExecutionLedgerReadScope, scope, rows, selected, *, full_workspace: bool):
        """With a resource filter: only the ``selected`` candidates load. Full workspace still lists every
        actual resource the whole window's reports record; CSV export reuses the selected facts without
        rescanning the whole window's reports."""
        if not full_workspace:
            return self._execution(ledger_scope, scope, selected)
        with _window_report_limit() as event_limit:
            facts = self.ledger.load(
                ledger_scope, [row["operation_ref"] for row in selected], comparison_plan_ref=scope.plan_ref,
                include_history=False, event_limit=event_limit,
            )
        refs = self.ledger.repo.actual_resource_refs([row["operation_ref"] for row in rows])
        return LedgerWindow(facts, False, self.ledger.resources(ledger_scope, refs)).project()

    def workspace(self, gantt_scope: ActualGanttReadScope, scope, *, full_workspace):
        context = gantt_scope.plan_context
        entry, span = context.selected(scope.plan_ref)
        version = entry.version
        # V 里重排沿用实际的任务（执行种子、组实际推导）按原计划安排读：计划条起止、计划资源、时间窗与计划完工日
        # 筛选、排序和完工偏差都按这道工序在 V 及以前最新一条计划行，任务身份仍是 V 的。
        rows = self.planned_basis.list_rows(
            version, window=scope.window, finish_bounds_us=scope.finish_bounds_us, batch_ids=scope.batch_ids,
            task_ref=scope.task_ref)
        resources = context.resource_identities(rows)
        ledger_scope = gantt_scope.ledger_scope
        if scope.resource_ref is None:
            selected = rows
            projection = self._execution(ledger_scope, scope, rows)
        else:
            selected = self._resource_rows(rows, resources, scope)
            projection = self._resource_execution(
                ledger_scope, scope, rows, selected, full_workspace=full_workspace
            )
        state = self.snapshot_state(gantt_scope)
        if not full_workspace:
            tasks = project_tasks(scope.plan_ref, selected, resources, None)
            planned_resources = resource_directory(row_resource_entries(selected, resources))
            return {
                "scope": scope.scope(),
                "items": _items(tasks, projection),
                "resources": _merge_resources(planned_resources, projection["resources"]),
            }, state
        # 报工上限已在台账装载时核过：之后才投影计划任务和工序图，超限拒绝时不白算。
        # 任务按计划基准行投影，不进读上下文按任务行缓存的计划任务；计划基准行按原计划安排，只占自己这一行（无实占段）。
        tasks = project_tasks(scope.plan_ref, selected, resources, None)
        planned_resources = resource_directory(row_resource_entries(rows, resources))
        items = _items(tasks, projection)
        resources_directory = _merge_resources(planned_resources, projection["resources"])
        _add_exact_hours(items)
        graph_batches = {row["batch_id"] for row in rows} if scope.task_ref is not None else (scope.batch_ids or None)
        gantt_graph = project_scoped_gantt_graph(
            context.gantt_graph(version),
            graph_batches,
        )
        data = {"plan": project_plan(entry, scope.plan_ref), "scope": scope.scope(), "plan_span": span,
                "axis_span": _span(span, items),
                "items": items, "task_count": len(items),
                "report_count": sum(len(item["execution"]["reports"]) for item in items),
                "resources": resources_directory, "gantt_graph": gantt_graph,
                "semantics": {"cohort": "plan_finish_date_and_plan_overlap", "resources": "planned_or_actual",
                              "reports": "all_effective_reports_of_selected_operations", "local_filters": "search_late_selected",
                              "export": "full_snapshot_cohort_or_explicit_local_view", "time_basis": "factory_local"}}
        return data, state
