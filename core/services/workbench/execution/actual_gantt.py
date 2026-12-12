"""Read-only plan/execution composition; execution arithmetic belongs to the ledger."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import fsum
from typing import Dict, Iterator, Optional

from core.models.content import content_text
from core.models.enums import RetentionReason, ScheduleBasisKind
from core.models.hours import exact_hours_text
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_WINDOW_REPORTS
from core.services.execution.ledger_reader import (
    ExecutionLedgerReadScope,
    ReportEventLimit,
    project_archived_operation,
)
from core.services.workbench.facts.execution_values import execution_deviation
from core.services.workbench.facts.gantt_graph import project_actual_gantt_graph
from core.services.workbench.facts.source_revisions import ACTUAL_GANTT_SOURCE_KEYS, read_source_revisions
from core.services.workbench.plan.projection import (
    project_plan,
    project_tasks,
    resource_directory,
    row_resource_entries,
)
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from core.services.workbench.plan.read_context import PlanReadContext
from data.repositories.schedule_lineage_sql import is_planned_basis_row
from data.repositories.schedule_planned_basis_repo import SchedulePlannedBasisRepository

from .ledger import ExecutionLedgerService, resource_collections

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


def _frozen_segment_labels(frozen_segments) -> Dict[str, str]:
    labels: Dict[str, str] = {}
    for segments in frozen_segments.values():
        for seg in segments:
            labels.setdefault(seg["machine_ref"], seg["machine_label"])
            labels.setdefault(seg["operator_ref"], seg["operator_label"])
    return labels


def _merge_resources(
    planned,
    actual,
    *,
    version_labels_loader,
    frozen_segments_loader,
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
        all_refs = (*machine_refs, *operator_refs)
        if any(ref not in frozen_labels for ref in all_refs):
            for ref, label in _frozen_segment_labels(frozen_segments_loader()).items():
                frozen_labels.setdefault(ref, label)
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


def _row_reservation(row):
    return {
        "start": row["start_time"],
        "end": row["end_time"],
        "machine_ref": row["machine_ref"],
        "operator_ref": row["operator_ref"],
        "retention_reason": row["retention_reason"],
    }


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


def _projection(facts, resources, rows):
    """The ledger-loaded ``rows`` (plan V's own task rows), each with its operation's effective reports measured
    against the work the row froze (``project_archived_operation``), so any version's actual Gantt reads as that
    version published it; and the resources the window lists. No voided reports, histories or write contexts, and
    nothing more is read."""
    return {
        "projections": {row["operation_ref"]: project_archived_operation(facts, row["operation_ref"], row).to_dict()
                        for row in rows},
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

    def _resource_rows(self, rows, row_refs, scope):
        """The window ``rows`` (operations ``row_refs``) the resource filter shows: planned on the resource, or with
        an effective report recording it. Only these reach the ledger, so other resources' reports never use up the
        filter's report limit."""
        kind = scope.resource_type
        reported = self.ledger.repo.operations_recording_resource(kind, scope.resource_ref, row_refs)
        return [row for row in rows
                if row[kind + "_ref"] == scope.resource_ref or row["operation_ref"] in reported]

    def _execution(self, ledger_scope: ExecutionLedgerReadScope, selected, selected_refs):
        """The ``selected`` rows (operations ``selected_refs``) load once, and their loaded reports name the
        resources listed: the whole window without a resource filter, and the resource filter's rows for CSV export,
        which reuses the selected facts without rescanning the whole window's reports."""
        with _window_report_limit() as event_limit:
            window = self.ledger.workspace_window(
                ledger_scope, selected_refs, comparison_task_refs=_comparison_task_refs(selected),
                include_history=False, event_limit=event_limit,
            )
        return _projection(window.facts, window.resources, selected)

    def _resource_execution(self, ledger_scope: ExecutionLedgerReadScope, row_refs, selected, selected_refs):
        """Full workspace with a resource filter: only the ``selected`` rows (operations ``selected_refs``) load, and
        the resources still list every actual resource the whole window's reports (operations ``row_refs``) record."""
        with _window_report_limit() as event_limit:
            facts = self.ledger.load(
                ledger_scope, selected_refs, comparison_task_refs=_comparison_task_refs(selected),
                include_history=False, event_limit=event_limit,
            )
        refs = self.ledger.repo.actual_resource_refs(row_refs)
        return _projection(facts, self.ledger.resources(ledger_scope, refs), selected)

    def _graph_reservations(self, version, selected, full_graph):
        """从版本 ``version`` 自身排程行构造正时长计划预约映射（按 ``task_ref``）：
        - ``selected`` 中本身就是计划基准行（普通计划、暂停余段）的直接复用已读行，零额外 SQL；
        - ``selected`` 中在制续占行（计划基准行来自旧版 ``p``）按 ``task_ref`` 唯一索引点查本版 ``s``；
        - 范围外关键链正时长计划节点一并点查，保证关键链详情条显示完整本版预约信息。"""
        reservations = {}
        lookup_refs = []
        seen_selected = set()
        for row in selected:
            task_ref = row["task_ref"]
            seen_selected.add(task_ref)
            if is_planned_basis_row(row):
                if not row["is_point_event"]:
                    reservations[task_ref] = _row_reservation(row)
            elif (
                row["basis_kind"] == ScheduleBasisKind.PLANNED.value
                and row["retention_reason"] == RetentionReason.WIP_CONTINUATION.value
            ):
                lookup_refs.append(task_ref)
        critical_refs = set(full_graph["critical_task_refs"])
        if critical_refs:
            for node in full_graph["nodes"]:
                task_ref = node["task_ref"]
                if (
                    task_ref in critical_refs
                    and task_ref not in seen_selected
                    and node["basis_kind"] == ScheduleBasisKind.PLANNED.value
                    and node["start"] != node["end"]
                ):
                    lookup_refs.append(task_ref)
        if lookup_refs:
            reservations.update(self.planned_basis.list_task_reservations(version, lookup_refs))
        return reservations

    def workspace(self, gantt_scope: ActualGanttReadScope, scope, *, full_workspace):
        context = gantt_scope.plan_context
        entry, span = context.selected(scope.plan_ref)
        version = entry.version
        # V 里重排沿用实际的任务（执行种子、组实际推导）按原计划安排读：计划条起止、计划资源、时间窗与计划完工日
        # 筛选、排序和完工偏差都按这道工序在 V 及以前最新一条计划行，任务身份仍是 V 的。
        rows = self.planned_basis.list_rows(
            version, window=scope.window, finish_bounds_us=scope.finish_bounds_us, batch_ids=scope.batch_ids,
            task_ref=scope.task_ref)
        ledger_scope = gantt_scope.ledger_scope
        row_refs = [row["operation_ref"] for row in rows]
        selected = rows if scope.resource_ref is None else self._resource_rows(rows, row_refs, scope)
        selected_refs = row_refs if selected is rows else [row["operation_ref"] for row in selected]
        # 三条路径装进台账的都是 ``selected``。投影只从工序行读身份是否有效，工作量取 V 的任务行冻结的列
        # （``_projection``），所以先按轻量身份行预置这次读取的台账快照，台账不再连批次工序与活表批次读工序行。
        self.ledger.seed_operations(ledger_scope, self.ledger.repo.operation_identities(selected_refs))
        if scope.resource_ref is not None and full_workspace:
            projection = self._resource_execution(ledger_scope, row_refs, selected, selected_refs)
        else:
            projection = self._execution(ledger_scope, selected, selected_refs)
        state = self.snapshot_state(gantt_scope)
        def version_labels_loader(*, machine_refs, operator_refs):
            return self.planned_basis.frozen_resource_labels(
                version, machine_refs=machine_refs, operator_refs=operator_refs
            )

        def frozen_segments_loader():
            return context.history_documents(version).frozen_segments

        def live_resources_loader(refs):
            return self.ledger.resources(ledger_scope, refs)

        if not full_workspace:
            tasks = project_tasks(scope.plan_ref, selected, None)
            planned_resources = resource_directory(row_resource_entries(selected))
            return {
                "scope": scope.scope(),
                "items": _items(tasks, projection),
                "resources": _merge_resources(
                    planned_resources,
                    projection["resources"],
                    version_labels_loader=version_labels_loader,
                    frozen_segments_loader=frozen_segments_loader,
                    live_resources_loader=live_resources_loader,
                ),
            }, state
        # 报工上限已在台账装载时核过：之后才投影计划任务和工序图，超限拒绝时不白算。
        # 任务按计划基准行投影，不进读上下文按任务行缓存的计划任务；计划基准行按原计划安排，只占自己这一行（无实占段）。
        tasks = project_tasks(scope.plan_ref, selected, None)
        planned_resources = resource_directory(row_resource_entries(rows))
        items = _items(tasks, projection)
        resources_directory = _merge_resources(
            planned_resources,
            projection["resources"],
            version_labels_loader=version_labels_loader,
            frozen_segments_loader=frozen_segments_loader,
            live_resources_loader=live_resources_loader,
        )
        _add_exact_hours(items)
        graph_batches = {row["batch_id"] for row in rows} if scope.task_ref is not None else (scope.batch_ids or None)
        full_graph = context.history_documents(version).gantt_graph
        reservations = self._graph_reservations(version, selected, full_graph)
        gantt_graph = project_actual_gantt_graph(
            full_graph,
            graph_batches,
            reservations_by_task_ref=reservations,
        )
        data = {"plan": project_plan(entry, scope.plan_ref), "scope": scope.scope(), "plan_span": span,
                "axis_span": _span(span, items),
                "items": items, "task_count": len(items),
                "report_count": sum(len(item["execution"]["reports"]) for item in items),
                "resources": resources_directory, "gantt_graph": gantt_graph,
                "semantics": {"cohort": "plan_finish_date_and_plan_overlap", "resources": "planned_or_actual",
                              "reports": "all_effective_reports_of_selected_operations", "local_filters": "search_late_feedback_selected",
                              "export": "full_snapshot_cohort_or_explicit_local_view", "time_basis": "factory_local"}}
        return data, state
