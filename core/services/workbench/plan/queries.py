"""Bounded plan reads under a caller-owned snapshot; never allocates identities."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from typing import Any, Dict, Iterator, Tuple, cast

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_WINDOW_OPERATIONS
from core.models.workbench_plan_reference import WorkbenchPlanReferenceError
from core.shared.pagination import page_count
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository
from data.repositories.workbench_plan_identity_repo import WorkbenchPlanIdentityRepository

from .baseline import build_plan_baseline_page, resolve_plan_baseline
from .calendar import project_plan_calendar
from .delivery import admit_plan_delivery
from .occupancy import project_plan_occupancy, read_execution_seed_segments
from .projection import (
    project_official_plan,
    project_plan,
    project_tasks,
    resource_directory,
    row_resource_entries,
    seed_resource_entries,
)
from .read_context import PlanReadContext
from .workspace_dto import plan_gantt_graph, plan_process_order, workspace_projections

TASK_PAGE_SIZE = 5000


def _bound_window(count):
    if count > MAX_WINDOW_OPERATIONS:
        raise WorkbenchCommandRejected(
            "query_too_large", f"本次范围的安排超过 {MAX_WINDOW_OPERATIONS} 条，请缩小时间范围后重试。", 413
        )


class WorkbenchPlanQueryService:
    def __init__(self, conn, logger=None):
        self.conn = conn
        self.logger = logger
        self.references = WorkbenchPlanIdentityRepository(conn, logger=logger)
        self.entities = WorkbenchIdentityRepository(conn, logger=logger)

    @contextmanager
    def read_snapshot(self) -> Iterator[PlanReadContext]:
        try:
            scope = nullcontext() if self.conn.in_transaction else TransactionManager(self.conn).transaction()
            with scope:
                context = PlanReadContext(
                    self.conn,
                    self.logger,
                    references=self.references,
                    entities=self.entities,
                )
                with context.read_scope():
                    yield context
        except WorkbenchPlanReferenceError as exc:
            missing = exc.code == "reference_not_found"
            raise WorkbenchCommandRejected(
                "entity_not_found" if missing else exc.code,
                "所选计划已不存在，请刷新列表后重新选择。" if missing
                else "计划或安排编号已失效，请刷新列表后重新选择。",
                404 if missing else 409,
            ) from exc

    def catalog_page(self, context: PlanReadContext, scope, seek=None):
        heads, has_more = context.repo.history_page(page_size=scope.size, before_version=seek)
        plans = [
            project_official_plan(
                head["plan_ref"],
                head["version"],
                is_current_official=seek is None and index == 0,
            )
            for index, head in enumerate(heads)
        ]
        next_seek = heads[-1]["version"] if has_more else None
        data = {
            "plans": plans,
            "page": {
                "collection": scope.collection,
                "size": scope.size,
                "unit": "version",
                "has_more": has_more,
            },
        }
        return data, next_seek

    def workspace(self, context: PlanReadContext, scope):
        entry, span = context.selected(scope.plan_ref)
        baseline_resolution = resolve_plan_baseline(entry, context)
        rows = context.scoped_rows(entry, scope)
        total = len(rows)
        _bound_window(total)
        span_of_tasks = context.rows_span(rows)
        resources = context.resource_identities(rows)
        # One seed read serves the tasks, the calendar and the occupancy of these rows.
        seed_read = read_execution_seed_segments(self.conn, rows)
        sliced_tasks = project_tasks(scope.plan_ref, rows[:TASK_PAGE_SIZE], resources, seed_read.segments)
        in_scope_entries = row_resource_entries(rows, resources)
        seed_entries = seed_resource_entries(seed_read.segments)
        registered_resource_keys = {
            (item["kind"], item["ref"]) for item in in_scope_entries
        } | {
            (item["kind"], item["ref"]) for item in seed_entries
        }
        projections, baseline_facts, gantt_graph = workspace_projections(
            self.conn,
            entry=entry,
            scope=scope,
            resources=resources,
            seed_read=seed_read,
            baseline_resolution=baseline_resolution,
            registered_resource_keys=registered_resource_keys,
            logger=self.logger,
            context=context,
        )
        data = {
            "plan": project_plan(entry, scope.plan_ref),
            "scope": scope.scope(),
            "time_scope": scope.time_scope(span),
            "plan_span": span,
            "task_span": span_of_tasks,
            "tasks": sliced_tasks,
            "task_count": total,
            "tasks_complete": len(sliced_tasks) == total,
            "resources": resource_directory(in_scope_entries + seed_entries + baseline_facts.resource_entries),
            "projections": projections,
            "gantt_graph": gantt_graph,
            "provenance": baseline_facts.provenance,
        }
        return data, context.state

    def baseline_comparison(
        self, context: PlanReadContext, scope, *, page=1, size=5000,
    ) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
        entry, _ = context.selected(scope.plan_ref)
        data = build_plan_baseline_page(entry=entry, scope=scope, context=context, page=page, size=size)
        return data, scope.scope(), context.state

    def tasks_page(
        self, context: PlanReadContext, scope, *, page=1, size=TASK_PAGE_SIZE,
    ) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
        entry, span = context.selected(scope.plan_ref)
        window_rows = context.scoped_window_seed_rows(entry, scope)
        total = len(window_rows)
        _bound_window(total)
        pages = page_count(total, size)
        if page > pages:
            raise WorkbenchCommandRejected("invalid_input", "工序安排页码超出范围，请刷新后重试。", 400)
        if total:
            anchor = window_rows[(page - 1) * size]
            page_rows = context.scoped_page_rows(
                entry, scope, from_key=(anchor["start_us"], anchor["id"]), limit=size
            )
        else:
            page_rows = []
        resources = context.resource_identities(page_rows)
        # 和工作区首屏一样按整个范围的行读一次执行种子分段：同一快照下各页同一任务的实占段与首屏同源，
        # 整个范围超出报工上限或种子报工残缺时，首屏和每一页一同回退。
        seed_read = read_execution_seed_segments(self.conn, window_rows)
        sliced = project_tasks(scope.plan_ref, page_rows, resources, seed_read.segments)
        scope_dict = scope.scope()
        result: Dict[str, Any] = {
            "plan": project_plan(entry, scope.plan_ref),
            "scope": scope_dict,
            "time_scope": scope.time_scope(span),
            "plan_span": span,
            "task_span": context.rows_span(window_rows),
            "tasks": sliced,
            "task_count": total,
            "tasks_complete": len(sliced) == total,
            "page": {"number": page, "size": size, "total": total, "pages": pages, "has_more": page < pages},
        }
        return result, scope_dict, context.state

    def gantt_graph(
        self, context: PlanReadContext, scope,
    ) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
        entry, _ = context.selected(scope.plan_ref)
        version = entry.version
        history = cast(Dict[str, Any], context.history(version))
        if scope.window is None:
            _bound_window(history["op_count"])
            scoped_batch_ids = None
        else:
            window_count, scoped_batch_ids = context.repo.window_count_and_batch_ids(
                version=version, window=scope.window
            )
            _bound_window(window_count)
        scope_dict = scope.scope()
        result: Dict[str, Any] = {
            "plan_ref": scope.plan_ref,
            "scope": scope_dict,
            "process_order": plan_process_order(history),
            "gantt_graph": plan_gantt_graph(context, version, scoped_batch_ids, include_nodes=True),
        }
        return result, scope_dict, context.state

    def capacity_projections(
        self, context: PlanReadContext, scope,
    ) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
        entry, span = context.selected(scope.plan_ref)
        rows = context.scoped_rows(entry, scope)
        _bound_window(len(rows))
        resources = context.resource_identities(rows)
        selected = context.calendar_selection(entry, scope)
        calendar, calendar_facts = project_plan_calendar(
            self.conn, scope=scope, resources=resources, selected=selected,
            seed_read=read_execution_seed_segments(self.conn, selected.rows), include_windows=True
        )
        occupancy = project_plan_occupancy(
            scope=scope,
            calendar_facts=calendar_facts,
            selected=selected,
            include_segments=True,
        )
        scope_dict = scope.scope()
        result: Dict[str, Any] = {
            "plan_ref": scope.plan_ref,
            "scope": scope_dict,
            "time_scope": scope.time_scope(span),
            "calendar": calendar,
            "occupancy": occupancy,
        }
        return result, scope_dict, context.state

    def export_workspace(self, context: PlanReadContext, scope):
        entry, span = context.selected(scope.plan_ref)
        rows = context.scoped_rows(entry, scope)
        _bound_window(len(rows))
        resources = context.resource_identities(rows)
        seed_read = read_execution_seed_segments(self.conn, rows)
        if seed_read.reason is not None:
            raise WorkbenchCommandRejected(
                "plan_unavailable",
                "本次范围的执行报工超过可读取上限，无法完整导出多段实占资源，请缩小时间范围后重试。"
                if seed_read.reason == "execution_report_limit"
                else "本次范围的执行种子报工或实际资源不可用，无法完整导出，请到现场记录与基础资料核对。",
            )
        all_tasks = project_tasks(scope.plan_ref, rows, resources, seed_read.segments)
        delivery = {"items": admit_plan_delivery(context, entry, scope, scoped_rows=rows, logger=self.logger).require_items()}
        data = {
            "plan": project_plan(entry, scope.plan_ref),
            "scope": scope.scope(),
            "time_scope": scope.time_scope(span),
            "plan_span": span,
            "tasks": all_tasks,
            "resources": resource_directory(
                row_resource_entries(rows, resources) + seed_resource_entries(seed_read.segments)
            ),
            "projections": {"delivery_risks": delivery},
        }
        return data, context.state
