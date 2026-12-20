"""Bounded plan reads under a caller-owned snapshot; never allocates identities.

Each plan read reads and materializes its facts inside the snapshot and returns them; their ``project`` builds the
response after the snapshot closes, without SQL.
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import (
    Any,
    Collection,
    Dict,
    FrozenSet,
    Iterator,
    List,
    Mapping,
    Optional,
    Protocol,
    Set,
    Tuple,
    Union,
    cast,
)

from core.infrastructure.connection_guards import query_only
from core.infrastructure.transaction import TransactionManager
from core.models.schedule_plan_resolution import SchedulePlanResolution
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_WINDOW_OPERATIONS
from core.models.workbench_plan_reference import WorkbenchPlanReferenceError
from core.models.workbench_plan_scope import PlanReadScope
from core.services.workbench.facts.history_documents import (
    FrozenSegment,
    HistoryDocuments,
    OfficialVersionGraphArtifact,
)
from core.shared.local_datetime import LocalWindow
from core.shared.pagination import page_count
from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository
from data.repositories.workbench_plan_identity_repo import WorkbenchPlanIdentityRepository

from .baseline import (
    PlanBaselinePageLoad,
    PlanBaselineSummaryRead,
    load_plan_baseline_page,
    read_plan_baseline_summary,
    resolve_plan_baseline,
)
from .calendar import PlanCalendarRead, read_plan_calendar
from .calendar_context import SelectedPlanContext
from .delivery import PlanDeliveryAdmission, admit_plan_delivery
from .occupancy import VersionOccupancy
from .projection import (
    occupancy_resource_entries,
    project_official_plan,
    project_plan,
    project_tasks,
    resource_directory,
    row_resource_entries,
)
from .read_context import PlanReadContext, paused_efforts
from .workspace_dto import (
    plan_capacity_projections,
    plan_gantt_graph,
    plan_process_order,
    read_gantt_node_count,
    workspace_projections,
)

TASK_PAGE_SIZE = 5000

_Span = Dict[str, Union[str, bool]]
_Efforts = Optional[HistoryDocuments]


def _bound_window(count):
    if count > MAX_WINDOW_OPERATIONS:
        raise WorkbenchCommandRejected(
            "query_too_large", f"本次范围的安排超过 {MAX_WINDOW_OPERATIONS} 条，请缩小时间范围后重试。", 413
        )


class PlanReadLoad(Protocol):
    """One plan read's facts materialized inside its snapshot."""

    def project(self) -> Dict[str, Any]: ...


@dataclass(frozen=True)
class PlanWorkspaceLoad:
    entry: SchedulePlanResolution
    span: _Span
    scope: PlanReadScope
    rows: List[Dict[str, Any]]
    resources: Dict[str, Dict[str, Any]]
    occupancy: VersionOccupancy
    frozen_by_op: Mapping[str, Tuple[FrozenSegment, ...]]
    efforts: _Efforts
    baseline: PlanBaselineSummaryRead
    selected: SelectedPlanContext
    calendar: PlanCalendarRead
    delivery: PlanDeliveryAdmission
    gantt_node_count: int

    def project(self) -> Dict[str, Any]:
        scope, rows, occupancy = self.scope, self.rows, self.occupancy
        total = len(rows)
        sliced_tasks = project_tasks(
            scope.plan_ref, rows[:TASK_PAGE_SIZE], occupancy, efforts=paused_efforts(self.efforts)
        )
        in_scope_entries = row_resource_entries(rows)
        occupancy_entries = occupancy_resource_entries(occupancy)
        registered_resource_keys: Set[Tuple[str, str]] = {
            (item["kind"], item["ref"]) for item in in_scope_entries
        } | {
            (item["kind"], item["ref"]) for item in occupancy_entries
        }
        projections, baseline_facts, gantt_graph = workspace_projections(
            scope=scope,
            resources=self.resources,
            occupancy=occupancy,
            baseline=self.baseline,
            selected=self.selected,
            calendar=self.calendar,
            delivery=self.delivery,
            gantt_node_count=self.gantt_node_count,
            registered_resource_keys=registered_resource_keys,
        )
        return {
            "plan": project_plan(self.entry, scope.plan_ref),
            "scope": scope.scope(),
            "time_scope": scope.time_scope(self.span),
            "plan_span": self.span,
            "task_span": PlanReadContext.rows_span(rows, self.frozen_by_op),
            "tasks": sliced_tasks,
            "task_count": total,
            "tasks_complete": len(sliced_tasks) == total,
            "resources": resource_directory(in_scope_entries + occupancy_entries + baseline_facts.resource_entries),
            "projections": projections,
            "gantt_graph": gantt_graph,
            "provenance": baseline_facts.provenance,
        }


@dataclass(frozen=True)
class PlanWindowIndex:
    """不可变时间窗有序行锚点、全窗起止跨度与冻结历史段命中工序（零数据库连接，跨同版本同窗翻页共享）。"""

    anchors: Tuple[Tuple[int, int], ...]
    task_span: Optional[Dict[str, str]]
    extra_operation_refs: FrozenSet[str]


def resolve_plan_versions(conn: Any, plan_ref: str, *, logger: Any = None) -> Tuple[int, Optional[int]]:
    """按永久计划编号解析正式版本号与其基线版本号（不存在时抛 404）。"""
    try:
        row = WorkbenchPlanIdentityRepository(conn, logger=logger).fetch_plan_history_row(plan_ref)
    except WorkbenchPlanReferenceError as exc:
        raise WorkbenchCommandRejected("entity_not_found", str(exc), 404) from exc
    baseline_version = row["baseline_version"]
    return int(row["version"]), (None if baseline_version is None else int(baseline_version))


@contextmanager
def open_window_seed_snapshot(conn: Any, *, logger: Any = None) -> Iterator[SchedulePlanQueryRepository]:
    """开启仅读 SchedulePlanQueryRepository 的只读事务，供槽外窗口索引缓存加载种子行。"""
    with TransactionManager(conn).transaction():
        with query_only(conn):
            yield SchedulePlanQueryRepository(conn, logger=logger)


def read_window_index_seed_rows(
    repo: SchedulePlanQueryRepository,
    *,
    version: int,
    window: LocalWindow,
    extra_operation_refs: Collection[str],
) -> List[Dict[str, Any]]:
    """在只读快照内读取时间窗有序种子行并执行窗口工序上限校验。"""
    seed_rows = repo.list_schedule_window_seed_rows(
        version=int(version),
        window=window,
        extra_operation_refs=extra_operation_refs,
    )
    _bound_window(len(seed_rows))
    return seed_rows


def read_official_version_graph_inputs(
    repo: SchedulePlanQueryRepository,
    version: int,
) -> Tuple[Optional[str], Dict[str, Dict[str, Any]]]:
    """在只读快照内读取已发布正式版本的 ``gantt_graph_json`` 原文与本版正时长计划预约行。"""
    ver = int(version)
    return (
        repo.get_history_document_column(ver, "gantt_graph_json"),
        repo.list_version_reservations(ver),
    )


@dataclass(frozen=True)
class PlanTasksPageLoad:
    entry: SchedulePlanResolution
    span: _Span
    scope: PlanReadScope
    total: int
    task_span: Optional[Dict[str, str]]
    page_rows: List[Dict[str, Any]]
    occupancy: VersionOccupancy
    efforts: _Efforts
    page: int
    size: int
    pages: int

    def project(self) -> Dict[str, Any]:
        scope, total = self.scope, self.total
        sliced = project_tasks(scope.plan_ref, self.page_rows, self.occupancy, efforts=paused_efforts(self.efforts))
        return {
            "plan": project_plan(self.entry, scope.plan_ref),
            "scope": scope.scope(),
            "time_scope": scope.time_scope(self.span),
            "plan_span": self.span,
            "task_span": None if self.task_span is None else dict(self.task_span),
            "tasks": sliced,
            "task_count": total,
            "tasks_complete": len(sliced) == total,
            "page": {
                "number": self.page, "size": self.size, "total": total, "pages": self.pages,
                "has_more": self.page < self.pages,
            },
        }


@dataclass(frozen=True)
class PlanGanttGraphLoad:
    scope: PlanReadScope
    history: Dict[str, Any]
    documents: HistoryDocuments
    scoped_batch_ids: Optional[Set[str]]

    def project(self) -> Dict[str, Any]:
        return {
            "plan_ref": self.scope.plan_ref,
            "scope": self.scope.scope(),
            "process_order": plan_process_order(self.history),
            "gantt_graph": plan_gantt_graph(self.documents, self.scoped_batch_ids),
        }


@dataclass(frozen=True)
class PlanCapacityLoad:
    span: _Span
    scope: PlanReadScope
    resources: Dict[str, Dict[str, Any]]
    selected: SelectedPlanContext
    occupancy: VersionOccupancy
    calendar: PlanCalendarRead

    def project(self) -> Dict[str, Any]:
        scope, selected = self.scope, self.selected
        calendar, occupancy_dto = plan_capacity_projections(
            self.calendar, scope=scope, resources=self.resources, selected=selected,
            occupancy=self.occupancy, detailed=True
        )
        return {
            "plan_ref": scope.plan_ref,
            "scope": scope.scope(),
            "time_scope": scope.time_scope(self.span),
            "calendar": calendar,
            "occupancy": occupancy_dto,
        }


@dataclass(frozen=True)
class PlanExportLoad:
    entry: SchedulePlanResolution
    span: _Span
    scope: PlanReadScope
    rows: List[Dict[str, Any]]
    occupancy: VersionOccupancy
    efforts: _Efforts
    delivery: PlanDeliveryAdmission

    def project(self) -> Dict[str, Any]:
        scope, rows, occupancy = self.scope, self.rows, self.occupancy
        return {
            "plan": project_plan(self.entry, scope.plan_ref),
            "scope": scope.scope(),
            "time_scope": scope.time_scope(self.span),
            "plan_span": self.span,
            "tasks": project_tasks(scope.plan_ref, rows, occupancy, efforts=paused_efforts(self.efforts)),
            "resources": resource_directory(
                row_resource_entries(rows) + occupancy_resource_entries(occupancy)
            ),
            "projections": {"delivery_risks": {"items": self.delivery.project().items}},
        }


class WorkbenchPlanQueryService:
    def __init__(
        self,
        conn,
        logger=None,
        *,
        version_graphs: Optional[Mapping[int, OfficialVersionGraphArtifact]] = None,
    ):
        self.conn = conn
        self.logger = logger
        self.references = WorkbenchPlanIdentityRepository(conn, logger=logger)
        self.entities = WorkbenchIdentityRepository(conn, logger=logger)
        self._version_graphs = version_graphs

    @contextmanager
    def read_snapshot(
        self,
        *,
        version_graphs: Optional[Mapping[int, OfficialVersionGraphArtifact]] = None,
    ) -> Iterator[PlanReadContext]:
        """The context is sealed when the snapshot closes: a projection reads only what its read step materialized."""
        graphs = self._version_graphs if version_graphs is None else version_graphs
        try:
            scope = nullcontext() if self.conn.in_transaction else TransactionManager(self.conn).transaction()
            with scope:
                context = PlanReadContext(
                    self.conn,
                    self.logger,
                    references=self.references,
                    entities=self.entities,
                    version_graphs=graphs,
                )
                with context.read_scope():
                    yield context
        except WorkbenchPlanReferenceError as exc:
            raise WorkbenchCommandRejected("entity_not_found", str(exc), 404) from exc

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

    def workspace(self, context: PlanReadContext, scope: PlanReadScope) -> PlanWorkspaceLoad:
        entry, span = context.selected(scope.plan_ref)
        baseline_resolution = resolve_plan_baseline(entry, context)
        rows = context.scoped_rows(entry, scope)
        _bound_window(len(rows))
        resources = context.resource_identities(rows)
        # One version-occupancy read serves the tasks, the calendar and the occupancy of these rows.
        occupancy = context.version_occupancy(entry.version, rows)
        selected = context.calendar_selection(entry, scope)
        scoped_batch_ids = {row["batch_id"] for row in selected.rows} if scope.range_start is not None else None
        return PlanWorkspaceLoad(
            entry,
            span,
            scope,
            rows,
            resources,
            occupancy,
            context.history_documents(entry.version).parsed_frozen_segments,
            context.paused_remainder_efforts(entry.version, rows[:TASK_PAGE_SIZE], occupancy),
            read_plan_baseline_summary(entry=entry, scope=scope, context=context, resolution=baseline_resolution),
            selected,
            read_plan_calendar(self.conn, selected=selected, occupancy=occupancy),
            admit_plan_delivery(context, entry, scope, scoped_rows=selected.rows),
            read_gantt_node_count(context, entry.version, scoped_batch_ids),
        )

    def baseline_comparison(
        self, context: PlanReadContext, scope: PlanReadScope, *, page=1, size=5000,
    ) -> PlanBaselinePageLoad:
        entry, _ = context.selected(scope.plan_ref)
        return load_plan_baseline_page(entry=entry, scope=scope, context=context, page=page, size=size)

    def tasks_page(
        self,
        context: PlanReadContext,
        scope: PlanReadScope,
        *,
        page=1,
        size=TASK_PAGE_SIZE,
        window_index: Optional[PlanWindowIndex],
    ) -> PlanTasksPageLoad:
        entry, span = context.selected(scope.plan_ref)
        if scope.window is None:
            history = cast(Dict[str, Any], context.history(entry.version))
            total = history["op_count"]
            _bound_window(total)
            pages = page_count(total, size)
            if page > pages:
                raise WorkbenchCommandRejected("invalid_input", "工序安排页码超出范围，请刷新后重试。", 400)
            if total:
                anchor = context.repo.get_schedule_page_anchor(version=entry.version, offset=(page - 1) * size)
                page_rows = context.scoped_page_rows(
                    entry,
                    scope,
                    from_key=anchor,
                    limit=size,
                    extra_operation_refs=frozenset(),
                )
                task_span: Optional[Dict[str, str]] = {
                    "start": history["plan_start_time"],
                    "end": history["plan_end_time"],
                }
            else:
                page_rows = []
                task_span = None
        else:
            assert window_index is not None
            anchors = window_index.anchors
            task_span = window_index.task_span
            total = len(anchors)
            pages = page_count(total, size)
            if page > pages:
                raise WorkbenchCommandRejected("invalid_input", "工序安排页码超出范围，请刷新后重试。", 400)
            page_rows = (
                context.scoped_page_rows(
                    entry,
                    scope,
                    from_key=anchors[(page - 1) * size],
                    limit=size,
                    extra_operation_refs=window_index.extra_operation_refs,
                )
                if total
                else []
            )
        occupancy = context.version_occupancy(entry.version, page_rows)
        return PlanTasksPageLoad(
            entry,
            span,
            scope,
            total,
            task_span,
            page_rows,
            occupancy,
            context.paused_remainder_efforts(entry.version, page_rows, occupancy),
            page,
            size,
            pages,
        )

    def gantt_graph(self, context: PlanReadContext, scope: PlanReadScope) -> PlanGanttGraphLoad:
        entry, _ = context.selected(scope.plan_ref)
        version = entry.version
        history = cast(Dict[str, Any], context.history(version))
        if scope.window is None:
            _bound_window(history["op_count"])
            scoped_batch_ids = None
        else:
            extra_ops = context.frozen_window_ops(version, scope.window)
            window_count, scoped_batch_ids = context.repo.window_count_and_batch_ids(
                version=version, window=scope.window, extra_operation_refs=extra_ops
            )
            _bound_window(window_count)
        documents = context.materialize_history_documents(version, ("gantt_graph_json",))
        return PlanGanttGraphLoad(scope, history, documents, scoped_batch_ids)

    def capacity_projections(self, context: PlanReadContext, scope: PlanReadScope) -> PlanCapacityLoad:
        entry, span = context.selected(scope.plan_ref)
        rows = context.scoped_rows(entry, scope)
        _bound_window(len(rows))
        resources = context.resource_identities(rows)
        selected = context.calendar_selection(entry, scope)
        occupancy = context.version_occupancy(entry.version, selected.rows)
        return PlanCapacityLoad(
            span, scope, resources, selected, occupancy,
            read_plan_calendar(self.conn, selected=selected, occupancy=occupancy),
        )

    def export_workspace(self, context: PlanReadContext, scope: PlanReadScope) -> PlanExportLoad:
        entry, span = context.selected(scope.plan_ref)
        rows = context.scoped_rows(entry, scope)
        _bound_window(len(rows))
        occupancy = context.version_occupancy(entry.version, rows)
        return PlanExportLoad(
            entry,
            span,
            scope,
            rows,
            occupancy,
            context.paused_remainder_efforts(entry.version, rows, occupancy),
            admit_plan_delivery(context, entry, scope, scoped_rows=rows),
        )
