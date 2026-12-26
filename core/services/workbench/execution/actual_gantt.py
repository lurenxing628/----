"""Read-only plan/execution composition; execution arithmetic belongs to the ledger."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from fractions import Fraction
from typing import Dict, Iterator, List

from core.models.hours import exact_hours_text
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_WINDOW_REPORTS
from core.services.execution.ledger_reader import (
    ExecutionLedgerReadScope,
    ReportEventLimit,
    project_archived_operation,
)
from core.services.workbench.facts.execution_values import execution_deviation_with_raw, rounded_minutes
from core.services.workbench.plan.projection import (
    project_plan,
    project_tasks,
    resource_directory,
    row_resource_entries,
)
from core.services.workbench.plan.queries import (
    WorkbenchPlanQueryService,
    read_official_gantt_graph_inputs,
)
from core.services.workbench.plan.read_context import PlanReadContext
from core.shared.local_datetime import datetime_to_us
from data.repositories.schedule_planned_basis_repo import SchedulePlannedBasisRepository

from .ledger import ExecutionLedgerService, resource_collections

# 现场实际甘特的响应与 CSV 字节上限，单窗的 32 MiB 装不下，单独取值。满载实测（20000 道工序、50000 条报工）：
# 整窗 JSON 107,527,091 B（约 102.5 MiB），CSV 51,346,701 B；按 1.25 倍余量取不小于它的 2 的幂，定为 256 MiB。
MAX_ACTUAL_RESPONSE_BYTES = 256 * 1024 * 1024


def _bind_deviations(data, clock_dt: datetime) -> List[int]:
    as_of_us, as_of_iso = datetime_to_us(clock_dt), clock_dt.isoformat()
    finish_us_values: List[int] = []
    for item in data["items"]:
        execution = item["execution"]
        state = execution["execution_state"]
        deviation, finish_us, _elapsed_us = execution_deviation_with_raw(
            datetime_to_us(datetime.fromisoformat(item["task"]["end"])),
            datetime_to_us(datetime.fromisoformat(execution["confirmed_finish"])) if state == "complete" else None,
            state,
            as_of_us,
            as_of_iso,
        )
        item["deviation"] = deviation
        if finish_us is not None:
            finish_us_values.append(finish_us)
    return finish_us_values


def bind_item_deviations(data, as_of):
    """Derive each item's finish/unclosed deviation against the pinned snapshot clock."""
    _bind_deviations(data, datetime.fromisoformat(as_of))
    return data


def bind_axis_time(data, as_of):
    """The visible clock is derived from the pinned as_of, not the browser clock."""
    clock_dt = datetime.fromisoformat(as_of)
    finish_us_values = _bind_deviations(data, clock_dt)
    clock = clock_dt.replace(minute=0, second=0, microsecond=0)
    start = clock.isoformat(timespec="seconds")
    end = (clock + timedelta(hours=1)).isoformat(timespec="seconds")
    data["axis_span"] = {"start": min(data["axis_span"]["start"], start), "end": max(data["axis_span"]["end"], end)}
    data["execution_summary"] = _execution_summary(data, finish_us_values)
    return data


def _execution_summary(data, finish_us_values: List[int]):
    items = data["items"]
    complete = sum(item["deviation"]["complete"] for item in items)
    pending = sum(item["execution"]["execution_state"] == "unreported" for item in items)
    return {
        "complete": complete,
        "reported": len(items) - complete - pending,
        "pending": pending,
        "average_finish_deviation_minutes": (
            rounded_minutes(Fraction(sum(finish_us_values), len(finish_us_values))) if finish_us_values else None
        ),
        "known_finish_count": len(finish_us_values),
        "scope": "full_response_cohort",
    }


def _merge_resources(
    planned,
    actual,
    *,
    version_labels_loader,
    frozen_segment_labels_loader,
    live_resources_loader,
):
    entries = {row["ref"]: row for row in planned}
    actual_labels: Dict[str, str] = {}
    machine_refs = [row["ref"] for row in planned if row["kind"] == "machine"]
    operator_refs = [row["ref"] for row in planned if row["kind"] == "operator"]
    for kind, key, target in (("machine", "machines", machine_refs), ("operator", "operators", operator_refs)):
        for row in actual[key]:
            ref = row["ref"]
            actual_labels[ref] = row["label"]
            if ref not in entries:
                entries[ref] = {
                    "kind": kind,
                    "ref": ref,
                    "business_code": row["business_code"],
                    "label": row["label"],
                }
                target.append(ref)

    frozen_labels: Dict[str, str] = {}
    if machine_refs or operator_refs:
        frozen_labels = version_labels_loader(machine_refs=machine_refs, operator_refs=operator_refs)
        missing_machines = [ref for ref in machine_refs if ref not in frozen_labels]
        missing_operators = [ref for ref in operator_refs if ref not in frozen_labels]
        if missing_machines or missing_operators:
            for ref, label in frozen_segment_labels_loader(missing_machines, missing_operators).items():
                frozen_labels.setdefault(ref, label)
            all_refs = (*machine_refs, *operator_refs)
            missing_refs = [ref for ref in all_refs if ref not in frozen_labels and ref not in actual_labels]
            if missing_refs:
                for row in live_resources_loader(missing_refs):
                    actual_labels[row["ref"]] = row["label"]

    result = []
    for ref in sorted(entries):
        row = entries[ref]
        if row["kind"] == "supplier":
            result.append(row)
            continue
        label = frozen_labels.get(ref)
        if label is None:
            label = actual_labels.get(ref, row["label"])
        result.append(
            row
            if label == row["label"]
            else {
                "kind": row["kind"],
                "ref": ref,
                "business_code": row["business_code"],
                "label": label,
            }
        )
    return result


@contextmanager
def _window_report_limit() -> Iterator[ReportEventLimit]:
    """有效报工条数在台账分块装载时就按上限把关，超了不再读后面的分块、不投影也不查资源。"""
    try:
        yield ReportEventLimit(
            MAX_WINDOW_REPORTS,
            f"所选范围超过一次能读的 {MAX_WINDOW_REPORTS} 条报工上限。",
            effective_reports=True,
        )
    except WorkbenchCommandRejected as exc:
        if exc.code == "query_too_large":
            raise WorkbenchCommandRejected(
                exc.code, str(exc) + " 请缩小计划完工日期范围或减少所选批次后重试。", exc.status
            ) from exc
        raise


def _projection(facts, resources, rows):
    """The ledger-loaded ``rows`` (plan V's own task rows), each with its operation's effective reports measured
    against the work the row froze (``project_archived_operation``), so any version's actual Gantt reads as that
    version published it; and the resources the window lists. No voided reports, histories or write contexts, and
    nothing more is read."""
    return {
        "projections": {
            row["operation_ref"]: project_archived_operation(facts, row["operation_ref"], row).to_dict() for row in rows
        },
        "resources": resource_collections(resources),
    }


def _comparison_task_refs(rows):
    """The task ref each loaded row (plan V's own task row) is in V: the comparison side the ledger needs is already
    in hand, so the ledger reads no archived task of V."""
    return {row["operation_ref"]: row["task_ref"] for row in rows}


def _items(tasks, projection):
    """Each task DTO with its execution. The DTO carries the ``source`` its row froze (an external operation's
    reports carry no effective processing hours)."""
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


@dataclass(frozen=True)
class ActualGanttReadScope:
    """One read transaction shared by the plan context and execution ledger."""

    plan_context: PlanReadContext
    ledger_scope: ExecutionLedgerReadScope


class ActualGanttService:
    def __init__(self, conn, logger=None):
        self.plans = WorkbenchPlanQueryService(conn, logger)
        self.ledger = ExecutionLedgerService(conn)
        self.planned_basis = SchedulePlannedBasisRepository(conn, logger)

    @contextmanager
    def read_snapshot(self) -> Iterator[ActualGanttReadScope]:
        with self.plans.read_snapshot() as plan_context:
            with self.ledger.read_snapshot(plan_catalog=plan_context.catalog) as ledger_scope:
                yield ActualGanttReadScope(plan_context=plan_context, ledger_scope=ledger_scope)

    def _resource_rows(self, rows, row_refs, scope):
        """The window ``rows`` (operations ``row_refs``) the resource filter shows: planned on the resource, or with
        an effective report recording it. Only these reach the ledger, so other resources' reports never use up the
        filter's report limit."""
        kind = scope.resource_type
        reported = self.ledger.repo.operations_recording_resource(kind, scope.resource_ref, row_refs)
        return [row for row in rows if row[kind + "_ref"] == scope.resource_ref or row["operation_ref"] in reported]

    def _execution(self, ledger_scope: ExecutionLedgerReadScope, selected, selected_refs):
        """The ``selected`` rows (operations ``selected_refs``) load once, and their loaded reports name the
        resources listed: the whole window without a resource filter, and the resource filter's rows for CSV export,
        which reuses the selected facts without rescanning the whole window's reports."""
        with _window_report_limit() as event_limit:
            window = self.ledger.workspace_window(
                ledger_scope,
                selected_refs,
                comparison_task_refs=_comparison_task_refs(selected),
                include_history=False,
                event_limit=event_limit,
            )
        return _projection(window.facts, window.resources, selected)

    def _resource_execution(self, ledger_scope: ExecutionLedgerReadScope, row_refs, selected, selected_refs):
        """Full workspace with a resource filter: only the ``selected`` rows (operations ``selected_refs``) load, and
        the resources still list every actual resource the whole window's reports (operations ``row_refs``) record."""
        with _window_report_limit() as event_limit:
            facts = self.ledger.load(
                ledger_scope,
                selected_refs,
                comparison_task_refs=_comparison_task_refs(selected),
                include_history=False,
                event_limit=event_limit,
            )
        refs = self.ledger.repo.actual_resource_refs(row_refs)
        return _projection(facts, self.ledger.resources(ledger_scope, refs), selected)

    def _load_scoped_projection(self, gantt_scope: ActualGanttReadScope, scope, *, include_window_resources: bool):
        context = gantt_scope.plan_context
        entry, span = context.selected(scope.plan_ref)
        version = entry.version
        # V 里重排沿用实际的任务（执行种子、组实际推导）按原计划安排读：计划条起止、计划资源、时间窗与计划完工日
        # 筛选、排序和完工偏差都按这道工序在 V 及以前最新一条计划行，任务身份仍是 V 的；
        # 当前正式计划仅展示仍在用的行（历史版本回看保留当时归档全貌）。
        rows = self.planned_basis.list_rows(
            version,
            window=scope.window,
            finish_bounds_us=scope.finish_bounds_us,
            batch_ids=scope.batch_ids,
            task_ref=scope.task_ref,
            in_use_only=entry.is_current_official,
        )
        ledger_scope = gantt_scope.ledger_scope
        row_refs = [row["operation_ref"] for row in rows]
        selected = rows if scope.resource_ref is None else self._resource_rows(rows, row_refs, scope)
        selected_refs = row_refs if selected is rows else [row["operation_ref"] for row in selected]
        # 三条路径装进台账的都是 ``selected``。投影只从工序行读身份是否有效，工作量取 V 的任务行冻结的列
        # （``_projection``），所以先按轻量身份行预置这次读取的台账快照，台账不再连批次工序与活表批次读工序行。
        self.ledger.seed_operations(ledger_scope, self.ledger.repo.operation_identities(selected_refs))
        if scope.resource_ref is not None and include_window_resources:
            projection = self._resource_execution(ledger_scope, row_refs, selected, selected_refs)
        else:
            projection = self._execution(ledger_scope, selected, selected_refs)
        return entry, span, rows, selected, projection

    def _merge_version_resources(
        self,
        gantt_scope: ActualGanttReadScope,
        version: int,
        planned_resources,
        actual_resources,
    ):
        context = gantt_scope.plan_context
        ledger_scope = gantt_scope.ledger_scope

        def version_labels_loader(*, machine_refs, operator_refs):
            return self.planned_basis.frozen_resource_labels(
                version, machine_refs=machine_refs, operator_refs=operator_refs
            )

        def frozen_segment_labels_loader(missing_machines, missing_operators):
            return context.archive.frozen_segment_resource_labels(
                version, machine_refs=missing_machines, operator_refs=missing_operators
            )

        def live_resources_loader(refs):
            return self.ledger.resources(ledger_scope, refs)

        return _merge_resources(
            planned_resources,
            actual_resources,
            version_labels_loader=version_labels_loader,
            frozen_segment_labels_loader=frozen_segment_labels_loader,
            live_resources_loader=live_resources_loader,
        )

    def export_workspace(self, gantt_scope: ActualGanttReadScope, scope):
        """CSV 导出只读当前筛选范围的计划基准与执行投影，不加载甘特关系图。"""
        entry, _, _, selected, projection = self._load_scoped_projection(
            gantt_scope, scope, include_window_resources=False
        )
        tasks = project_tasks(scope.plan_ref, selected, None)
        planned_resources = resource_directory(row_resource_entries(selected))
        return {
            "plan": project_plan(entry, scope.plan_ref),
            "scope": scope.scope(),
            "items": _items(tasks, projection),
            "resources": self._merge_version_resources(
                gantt_scope, entry.version, planned_resources, projection["resources"]
            ),
        }

    def workspace(
        self,
        gantt_scope: ActualGanttReadScope,
        scope,
        *,
        include_gantt_graph: bool = True,
    ):
        """现场实际甘特工作区：``include_gantt_graph=False`` 时由路由层拼接版本级静态图字节缓存，
        否则在同快照内按命中批次 ∪ 关键链窄读并投影 ``gantt_graph``。"""
        entry, span, rows, selected, projection = self._load_scoped_projection(
            gantt_scope, scope, include_window_resources=True
        )
        # 报工上限已在台账装载时核过：之后才投影计划任务和工序图，超限拒绝时不白算。
        # 任务按计划基准行投影，不进读上下文按任务行缓存的计划任务；计划基准行按原计划安排，只占自己这一行（无实占段）。
        tasks = project_tasks(scope.plan_ref, selected, None)
        planned_resources = resource_directory(row_resource_entries(rows))
        items = _items(tasks, projection)
        resources_directory = self._merge_version_resources(
            gantt_scope, entry.version, planned_resources, projection["resources"]
        )
        _add_exact_hours(items)
        data = {
            "plan": project_plan(entry, scope.plan_ref),
            "scope": scope.scope(),
            "plan_span": span,
            "axis_span": _span(span, items),
            "items": items,
            "task_count": len(items),
            "report_count": sum(len(item["execution"]["reports"]) for item in items),
            "resources": resources_directory,
            "semantics": {
                "cohort": "plan_finish_date_and_plan_overlap",
                "resources": "planned_or_actual",
                "reports": "all_effective_reports_of_selected_operations",
                "local_filters": "search_late_feedback_selected",
                "export": "full_snapshot_cohort_or_explicit_local_view",
                "time_basis": "factory_local",
            },
        }
        if include_gantt_graph:
            graph_batches = (
                {row["batch_id"] for row in rows} if scope.task_ref is not None else (scope.batch_ids or None)
            )
            graph_inputs = read_official_gantt_graph_inputs(
                gantt_scope.plan_context.repo,
                entry.version,
                scoped_batch_ids=graph_batches,
                include_reservations=True,
            )
            data["gantt_graph"] = graph_inputs.project()
        return data
