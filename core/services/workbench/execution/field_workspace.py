"""Read/display orchestration only. AJ owns every execution projection and write.

Viewing the current official plan reads its in-use tasks. Explicitly viewing an earlier official version reads that
version's own archive for the summary, search, location, pages, task detail and the plain report export; report
templates always work on the in-use tasks (``WorkbenchFieldQueryRepository``). The tasks of that archive measure
their execution against the work their rows froze (``project_archived_operation``); the current official plan and
templates against the live operations. Every task row read here is a task of the version viewed, so the ledger is
handed those task refs as the comparison tasks instead of looking them up again. Report file imports read their own
targets (``FieldFileCohortService``).
"""

from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Mapping, NoReturn, Optional, Tuple

from core.models.content import content_text
from core.models.schedule_plan_resolution import SchedulePlanResolution
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_execution import ExecutionProjection
from core.models.workbench_execution_input import processing_hours_apply
from core.services.execution.ledger_reader import (
    ExecutionLedgerReadScope,
    project_archived_operation,
    project_loaded_operation,
)
from core.services.execution.projection import active_report_dto, projection_resource_refs
from core.services.execution.quality import recordable
from core.services.workbench.execution.field_report_files_identity import operation_label
from core.services.workbench.execution.field_workspace_scope import (
    FieldReadState,
    FieldScope,
    FieldWorkspaceReadScope,
)
from core.services.workbench.execution.ledger import ExecutionLedgerService
from core.services.workbench.facts.execution_projection import ExecutionContextFactory, attach_context
from core.services.workbench.facts.source_revisions import (
    ARCHIVED_FIELD_SOURCE_KEYS,
    EXECUTION_SOURCE_KEYS,
    read_source_revisions,
)
from core.services.workbench.facts.zero_duration import point_event_dto
from core.services.workbench.plan.projection import project_plan
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from core.shared.local_datetime import us_to_iso
from core.shared.pagination import page_count
from data.repositories.workbench_field_query_repo import (
    WorkbenchFieldQueryRepository,
    empty_field_summary,
    summarize_field_matches,
)

# 查看当前正式计划时提示的已结案退出批次最多几批；再多请缩小搜索范围。
CLOSED_OUT_HINT_LIMIT = 20


def _not_in_scope():
    return WorkbenchCommandRejected("entity_not_found", "所选任务不在当前范围，请刷新后重选。", 404)


def _operation_conflict():
    return WorkbenchCommandRejected("constraint_conflict", "选中的工序和这条任务对不上，请刷新页面后重新选择工序。")


def _reject_export_row_limit() -> NoReturn:
    raise WorkbenchCommandRejected("invalid_input", "导出超过 5000 行，请缩小筛选范围。", 422)


def _reject_stale_page() -> NoReturn:
    raise WorkbenchCommandRejected("invalid_input", "翻页位置已失效，请回到第 1 页重新查询。", 400)


def _page_meta(number: int, size: int, total: int, pages: int) -> Dict[str, Any]:
    return {
        "number": number,
        "size": size,
        "total": total,
        "pages": pages,
        "sort": [{"field": "batch_id", "direction": "asc"}],
    }


class FieldWorkspaceService:
    def __init__(self, conn, *, ledger=None):
        self.conn = conn
        self.ledger = ledger if ledger is not None else ExecutionLedgerService(conn)
        self.queries = WorkbenchFieldQueryRepository(conn)
        self.plans = WorkbenchPlanQueryService(conn)

    @contextmanager
    def read_snapshot(self) -> Iterator[FieldWorkspaceReadScope]:
        with self.plans.read_snapshot() as plan_context:
            with self.ledger.read_snapshot(plan_catalog=plan_context.catalog) as ledger_scope:
                yield FieldWorkspaceReadScope(plan_context=plan_context, ledger_scope=ledger_scope)

    def _plan_ref(self, ws_scope: FieldWorkspaceReadScope, scope):
        if scope.get("plan_ref"):
            return scope["plan_ref"]
        current_plan = self.ledger.current_plan(ws_scope.ledger_scope)
        return current_plan["plan_ref"] if current_plan is not None else None

    @staticmethod
    def _selected_plan(ws_scope: FieldWorkspaceReadScope, plan_ref: str) -> Tuple[SchedulePlanResolution, bool]:
        """The selected plan, and whether its tasks are read from its own archive: any version but the current
        official plan."""
        entry, _ = ws_scope.plan_context.selected(plan_ref)
        return entry, not entry.is_current_official

    def _resources(self, ledger_scope: ExecutionLedgerReadScope, refs, rows):
        """One batched read of every resource label and code in ``refs`` (what the shown reports record) or these tasks plan."""
        planned = {row[key] for row in rows for key in ("planned_machine_ref", "planned_operator_ref") if row[key]}
        return {row["ref"]: row for row in self.ledger.resources(ledger_scope, refs | planned)}

    @staticmethod
    def _projected_refs(projections):
        return {ref for projection in projections for ref in projection_resource_refs(projection)}

    @staticmethod
    def _project_row(facts, row, archived: bool) -> ExecutionProjection:
        """The loaded task ``row``'s execution: viewing a version from its own archive measures it against the work
        the row froze, otherwise against the live operation."""
        ref = row["operation_ref"]
        return project_archived_operation(facts, ref, row) if archived else project_loaded_operation(facts, ref)

    def _listed_projections(
        self, ws_scope: FieldWorkspaceReadScope, rows: List[Dict[str, Any]], archived: bool
    ) -> Dict[str, ExecutionProjection]:
        """The execution of a page's or the plain report export's task ``rows`` from their active reports
        (``_project_row``), by operation; each row is its operation's task in the version viewed, its comparison task.
        A version read from its own archive takes the work from the rows and only whether each operation identity is
        still valid from the operation, and this read loads nothing else of these operations: its ledger snapshot is
        seeded with the light identity rows, so the ledger reads no batch operation or live batch."""
        refs = [row["operation_ref"] for row in rows]
        ledger_scope = ws_scope.ledger_scope
        if archived:
            self.ledger.seed_operations(ledger_scope, self.ledger.repo.operation_identities(refs))
        comparison = {row["operation_ref"]: row["task_ref"] for row in rows}
        facts = self.ledger.load(ledger_scope, refs, comparison_task_refs=comparison, include_history=False)
        return {row["operation_ref"]: self._project_row(facts, row, archived) for row in rows}

    @staticmethod
    def _build_task_row(
        plan_ref: str,
        row: Mapping[str, Any],
        resources: Mapping[Optional[str], Mapping[str, Any]],
        execution: Any,
        hours_applicable: bool,
    ) -> Dict[str, Any]:
        part_name = row["part_name"]
        sequence = row["seq"]
        is_point = bool(row["is_point_event"])
        planned_start = us_to_iso(row["start_us"])
        planned_end = planned_start if is_point else us_to_iso(row["end_us"])
        task: Dict[str, Any] = {
            "task_ref": row["task_ref"],
            "plan_ref": plan_ref,
            "operation_ref": row["operation_ref"],
            "batch_id": row["batch_id"],
            "part_name": part_name if type(part_name) is str else "",
            "sequence": sequence,
            "operation_label": operation_label(sequence, row["op_type_name"]),
            "planned_start": planned_start,
            "planned_end": planned_end,
            "execution": execution,
            "piece_id": row["piece_id"],
            "quantity": row["quantity"],
            "batch_quantity": row["batch_quantity"],
            "quantity_basis": row["quantity_basis"],
            "quantity_reason": row["quantity_reason"],
        }
        if is_point:
            task.update(start=planned_start, end=planned_start, **point_event_dto())
        for kind in ("machine", "operator"):
            ref_val = row["planned_" + kind + "_ref"]
            resource = resources.get(ref_val)
            task["planned_" + kind + "_ref"] = ref_val
            task["planned_" + kind + "_label"] = resource["label"] if resource else None
            task["planned_" + kind + "_business_code"] = resource["business_code"] if resource else None
            task["planned_" + kind + "_recordable_now"] = bool(resource["recordable_now"]) if resource else False
        # 外协供应商取计划基准行冻结的永久编号与名称（没记供应商时都是 None），与计划任务同一来源。
        task["planned_supplier_ref"] = row["planned_supplier_ref"]
        task["planned_supplier_label"] = row["planned_supplier_label"]
        # 报工页据此对外协工序不提供实际设备、人员与工时，并直接消费工时适用性；写入时仍以服务端校验为准。
        task["source"] = row["source"]
        task["batch_pinned"] = bool(row["batch_pinned"])
        task["processing_hours_applicable"] = hours_applicable
        return task

    @staticmethod
    def _annotate_reports(reports, resources, hours_applicable: bool, *, include_business_codes: bool):
        for report in reports:
            for kind in ("machine", "operator"):
                resource = resources.get(report["actual_" + kind + "_ref"])
                report["actual_" + kind + "_label"] = resource["label"] if resource else None
                if include_business_codes:
                    report["actual_" + kind + "_business_code"] = resource["business_code"] if resource else None
                    report["actual_" + kind + "_recordable_now"] = (
                        bool(resource["recordable_now"]) if resource else False
                    )
            report["processing_hours_applicable"] = hours_applicable

    @classmethod
    def _listed_execution(cls, projection: ExecutionProjection, resources, hours_applicable: bool) -> Dict[str, Any]:
        """A list row's execution: its active reports with resource labels and no write contexts. The browser
        records only from a task's detail, which issues them."""
        execution = projection.to_dict()
        cls._annotate_reports(execution["reports"], resources, hours_applicable, include_business_codes=False)
        return execution

    def _listed_tasks(
        self, ws_scope: FieldWorkspaceReadScope, plan_ref: str, rows: List[Dict[str, Any]], archived: bool
    ) -> List[Dict[str, Any]]:
        """A page of tasks with their active reports only: no correction history, voids or write contexts.

        Recording reads the task's detail, which loads the full history and issues the write contexts."""
        if not rows:
            return []
        projected = self._listed_projections(ws_scope, rows, archived)
        resources = self._resources(ws_scope.ledger_scope, self._projected_refs(projected.values()), rows)
        tasks = []
        for row in rows:
            applicable = processing_hours_apply(row["source"])
            execution = self._listed_execution(projected[row["operation_ref"]], resources, applicable)
            tasks.append(self._build_task_row(plan_ref, row, resources, execution, applicable))
        return tasks

    def _detailed_task(
        self,
        ws_scope: FieldWorkspaceReadScope,
        plan_ref: str,
        version: int,
        row: Dict[str, Any],
        context_factory: ExecutionContextFactory,
        archived: bool,
    ) -> Dict[str, Any]:
        """One task with its full report history, voided reports and the write contexts recording uses.

        Its execution is the one projection of the version viewed (``_project_row``): from its own archive against
        the work the task row froze, otherwise against the live operation. Recording acts on the live operation
        whichever version is viewed: the write contexts are issued on the live facts and whether its reports can be
        written is judged on the live operation, which the current official plan's projection measures itself (its
        in-use task row is the operation's current task, so only invalid data stops it) and an archived projection
        leaves to ``recordable``."""
        ref = row["operation_ref"]
        facts = self.ledger.load(
            ws_scope.ledger_scope, [ref], comparison_task_refs={ref: row["task_ref"]}, include_history=True
        )
        projection = self._project_row(facts, row, archived)
        writable = (
            recordable(facts["operations"][ref], projection) if archived else projection.data_quality != "invalid"
        )
        execution = attach_context(
            projection,
            context_factory,
            self.ledger.fact_snapshot(facts, ref),
            task_ref=row["task_ref"],
            histories=facts["reports"].get(ref, {}),
            voids=facts["voids"],
            closed_out=ref in self.ledger.closed_out_operation_refs(ws_scope.ledger_scope, facts),
            writable=writable,
        )
        reports = execution["reports"] + [item["report"] for item in execution["voided_reports"]]
        refs = {
            report[key] for report in reports for key in ("actual_machine_ref", "actual_operator_ref") if report[key]
        }
        resources = self._resources(ws_scope.ledger_scope, refs, [row])
        applicable = processing_hours_apply(row["source"])
        self._annotate_reports(reports, resources, applicable, include_business_codes=True)
        other_plan_refs = [
            report["recorded_against_plan_ref"] for report in reports if report["recorded_against_plan_ref"] != plan_ref
        ]
        other_versions = ws_scope.plan_context.resolve_plans(other_plan_refs) if other_plan_refs else {}
        for report in reports:
            recorded_ref = report["recorded_against_plan_ref"]
            if recorded_ref == plan_ref:
                relation = "current"
            else:
                relation = "earlier" if other_versions[recorded_ref] < version else "later"
            report["recorded_plan_relation"] = relation
        return self._build_task_row(plan_ref, row, resources, execution, applicable)

    def _closed_out_batches(
        self, ws_scope: FieldWorkspaceReadScope, read: FieldReadState, version: int, lost_operation_ref: Optional[str]
    ) -> List[Dict[str, Any]]:
        """查看当前正式计划时，要找的批次已结案退出了本版：只按工序定位、却定位不到当前任务时（``lost_operation_ref``）
        是这道工序所在的批次，否则是搜索词或批次范围匹配到的批次。每批带它最后一次排入的正式计划，现场可以转去那版
        查看与维护原报工。"""
        current = self.ledger.current_plan(ws_scope.ledger_scope)
        if current is None or current["plan_ref"] != read.plan_ref:
            return []
        if lost_operation_ref is not None:
            operation = self.ledger.repo.operation_rows([lost_operation_ref]).get(lost_operation_ref)
            if operation is None or operation["batch_id"] is None:
                return []
            batch_ids, query = [operation["batch_id"]], None
        else:
            # 与现场列表同口径：搜索词去掉首尾空白后为空就是不搜。
            batch_ids, query = read.scope.filters.get("batch_ids"), read.scope.filters.get("query")
            if batch_ids is None and not query:
                return []
        return self.queries.closed_out_batches(version, batch_ids=batch_ids, query=query, limit=CLOSED_OUT_HINT_LIMIT)

    def prepare_read(self, ws_scope: FieldWorkspaceReadScope, scope: FieldScope) -> FieldReadState:
        if not self.conn.in_transaction:
            raise RuntimeError("Field cohort requires caller read snapshot.")
        plan_ref = self._plan_ref(ws_scope, scope.filters)
        # 正式计划、批次工序与报工台账写入均由触发器推进来源修订：指纹只绑来源修订（有计划时另绑落到该计划的范围）。
        # 页面票只证明页面所见：当前正式计划绑 EXECUTION_SOURCE_KEYS，回看历史版本只绑它归档读到的 ARCHIVED_FIELD_SOURCE_KEYS。
        if plan_ref is None:
            state = content_text({"revisions": read_source_revisions(self.conn, EXECUTION_SOURCE_KEYS)})
            return FieldReadState(None, scope, state)
        _, archived = self._selected_plan(ws_scope, plan_ref)
        effective = scope.with_plan(plan_ref)
        state = content_text(
            {
                "scope": effective.filters,
                "revisions": read_source_revisions(
                    self.conn, ARCHIVED_FIELD_SOURCE_KEYS if archived else EXECUTION_SOURCE_KEYS
                ),
            }
        )
        return FieldReadState(plan_ref, effective, state)

    @staticmethod
    def _file_task_base(row: Mapping[str, Any]) -> Dict[str, Any]:
        return {
            "task_ref": row["task_ref"],
            "operation_ref": row["operation_ref"],
            "batch_id": row["batch_id"],
            "operation_label": operation_label(row["seq"], row["op_type_name"]),
            "piece_id": row["piece_id"],
            "planned_machine_ref": row["planned_machine_ref"],
            "planned_operator_ref": row["planned_operator_ref"],
        }

    def export_cohort(
        self,
        ws_scope: FieldWorkspaceReadScope,
        read: FieldReadState,
        *,
        template: bool,
        row_limit: int,
        new_rows_per_operation: int,
    ) -> Dict[str, Any]:
        """报工导出与分次报工模板的有界读取：先无排序聚合核对精确导出行数上限，超限零拉行当场拒绝。分次报工模板只允许
        当前正式计划下载（历史版返回 409），为每道未完工工序带出待补齐原单与 ``new_rows_per_operation`` 条预留新行；
        普通报工导出与页面同一范围（回看历史版本时是那一版的归档）。"""
        if read.plan_ref is None:
            return {"scope": read.scope.filters, "template": template, "tasks": []}
        scope, bounds, range_us = read.scope.filters, read.scope.finish_bounds_us, read.scope.range_bounds_us
        entry, archived = self._selected_plan(ws_scope, read.plan_ref)
        version = entry.version
        if template:
            if archived:
                raise WorkbenchCommandRejected(
                    "plan_not_writable",
                    "历史正式计划不能新下载报工模板，请切回当前正式计划再下载；历史版本仍可导出已有报工，旧计划下载的有效模板也可直接导回。",
                    409,
                )
            task_count, missing_report_count = self.queries.export_template_counts(
                version, scope, finish_bounds_us=bounds, range_bounds_us=range_us
            )
            if task_count == 0:
                return {"scope": scope, "template": True, "tasks": []}
            if task_count * new_rows_per_operation + missing_report_count > row_limit:
                _reject_export_row_limit()
            incomplete_rows = self.queries.field_file_task_rows(
                version, scope, finish_bounds_us=bounds, range_bounds_us=range_us, archived=False, incomplete_only=True
            )
            missing_targets = [
                (row["operation_ref"], 1 if row["source"] == "external" else 0)
                for row in incomplete_rows
                if row["rep_cnt"] > 0 and not row["records_complete"]
            ]
            incomplete_by_op = self.queries.incomplete_template_reports(missing_targets) if missing_targets else {}
            return {
                "scope": scope,
                "template": True,
                "tasks": [
                    {
                        **self._file_task_base(row),
                        "template_reports": [
                            active_report_dto(item) for item in incomplete_by_op.get(row["operation_ref"], ())
                        ]
                        + [None] * new_rows_per_operation,
                    }
                    for row in incomplete_rows
                ],
            }
        task_count, report_sum = self.queries.export_report_counts(
            version, scope, finish_bounds_us=bounds, range_bounds_us=range_us, archived=archived
        )
        if task_count == 0:
            return {"scope": scope, "template": False, "tasks": []}
        if report_sum > row_limit:
            _reject_export_row_limit()
        rows = self.queries.field_file_task_rows(
            version, scope, finish_bounds_us=bounds, range_bounds_us=range_us, archived=archived
        )
        loaded = self._listed_projections(ws_scope, rows, archived)
        return {
            "scope": scope,
            "template": False,
            "tasks": [{**self._file_task_base(row), "execution": loaded[row["operation_ref"]]} for row in rows],
        }

    def file_resource_codes(self, ws_scope: FieldWorkspaceReadScope, cohort: Dict[str, Any]) -> Dict[str, str]:
        """按导出文件实际写出的资源引用批量查业务编码：模板查有导出行的计划资源与待补齐报工实际资源；导出查有报工行的计划与实际资源。"""
        tasks = cohort["tasks"]
        if cohort["template"]:
            refs = {
                ref
                for task in tasks
                for ref in (task["planned_machine_ref"], task["planned_operator_ref"])
                if ref is not None
            }
            refs.update(
                ref
                for task in tasks
                for report in task["template_reports"]
                if report is not None
                for ref in (report.actual_machine_ref, report.actual_operator_ref)
                if ref is not None
            )
        else:
            refs = self._projected_refs(task["execution"] for task in tasks)
            refs.update(
                ref
                for task in tasks
                if task["execution"].reports
                for ref in (task["planned_machine_ref"], task["planned_operator_ref"])
                if ref is not None
            )
        if not refs:
            return {}
        return {row["ref"]: row["business_code"] for row in self.ledger.resources(ws_scope.ledger_scope, refs)}

    def page(
        self,
        ws_scope: FieldWorkspaceReadScope,
        read: FieldReadState,
        number: int,
        size: int,
        *,
        locate_task_ref: Optional[str] = None,
        locate_operation_ref: Optional[str] = None,
        check_task_ref: Optional[str] = None,
        clamp_page: bool = False,
    ) -> Dict[str, Any]:
        scope, bounds, range_us = read.scope.filters, read.scope.finish_bounds_us, read.scope.range_bounds_us
        locating = locate_task_ref is not None or locate_operation_ref is not None
        if read.plan_ref is None:
            if locating:
                raise _not_in_scope()
            if check_task_ref is None and not clamp_page and number > 1:
                _reject_stale_page()
            result: Dict[str, Any] = {
                "plan": None,
                "scope": scope,
                "tasks": [],
                "summary": empty_field_summary(),
                "page": _page_meta(1, size, 0, 1),
                "closed_out_batches": [],
            }
            if check_task_ref is not None:
                result["checked_task"] = {"task_ref": check_task_ref, "in_scope": False}
            return result
        entry, archived = self._selected_plan(ws_scope, read.plan_ref)
        version = entry.version
        target_task_ref = check_task_ref if check_task_ref is not None else locate_task_ref
        target_operation_ref = None if check_task_ref is not None else locate_operation_ref
        match_rows = self.queries.field_page_matches(
            version, scope, finish_bounds_us=bounds, range_bounds_us=range_us, archived=archived
        )
        summary, matched_task_refs, located = summarize_field_matches(
            match_rows,
            selected_state=scope.get("state"),
            target_task_ref=target_task_ref,
            target_operation_ref=target_operation_ref,
        )
        checked_task: Optional[Dict[str, Any]] = None
        if check_task_ref is not None:
            checked_index = None if located is None else located[0]
            checked_task = {"task_ref": check_task_ref, "in_scope": checked_index is not None}
            index = checked_index
            lost_operation_ref = None
        elif locating:
            if located is not None:
                index, op_ref = located
                if locate_operation_ref is not None and op_ref != locate_operation_ref:
                    raise _operation_conflict()
                lost_operation_ref = None
            elif locate_task_ref is not None:
                raise _not_in_scope()
            else:
                index = None
                # 外协回执只知道工序：它已随批次结案退出本版时，返回本页并指出那批最后排入的正式计划。
                lost_operation_ref = locate_operation_ref
        else:
            index = None
            lost_operation_ref = None
        closed_out = self._closed_out_batches(ws_scope, read, version, lost_operation_ref)
        if lost_operation_ref is not None and not closed_out:
            raise _not_in_scope()
        total = summary["tasks"]
        pages = page_count(total, size)
        if index is not None:
            number = index // size + 1
        elif checked_task is not None or (clamp_page and not locating):
            number = min(max(1, number), pages)
        elif number > pages:
            _reject_stale_page()
        start = (number - 1) * size
        page_task_refs = matched_task_refs[start : start + size]
        page_rows = (
            self.queries.field_task_rows_by_refs(version, page_task_refs, archived=archived) if page_task_refs else []
        )
        tasks = self._listed_tasks(ws_scope, read.plan_ref, page_rows, archived)
        result = {
            "plan": project_plan(entry, read.plan_ref),
            "scope": scope,
            "tasks": tasks,
            "summary": summary,
            "page": _page_meta(number, size, total, pages),
            "closed_out_batches": closed_out,
        }
        if checked_task is not None:
            result["checked_task"] = checked_task
        return result

    def detail(
        self,
        ws_scope: FieldWorkspaceReadScope,
        read: FieldReadState,
        task_ref: str,
        *,
        context_factory: ExecutionContextFactory,
        locate_task_ref: Optional[str] = None,
        locate_operation_ref: Optional[str] = None,
    ) -> Dict[str, Any]:
        """``task_ref`` comes from the address; a ``task_ref`` or ``operation_ref`` in the body must name this same task."""
        scope = read.scope.filters
        if read.plan_ref is None:
            raise _not_in_scope()
        if locate_task_ref is not None and locate_task_ref != task_ref:
            raise WorkbenchCommandRejected(
                "constraint_conflict", "要核对的任务和打开的任务对不上，请刷新页面后重新选择任务。"
            )
        entry, archived = self._selected_plan(ws_scope, read.plan_ref)
        version = entry.version
        rows = self.queries.field_task_rows(
            version,
            scope,
            finish_bounds_us=read.scope.finish_bounds_us,
            range_bounds_us=read.scope.range_bounds_us,
            archived=archived,
            task_ref=task_ref,
        )
        if not rows:
            raise _not_in_scope()
        # task_ref 在 Schedule 里唯一，按它最多读出一行。
        row = rows[0]
        if locate_operation_ref is not None and row["operation_ref"] != locate_operation_ref:
            raise _operation_conflict()
        return {
            "task": self._detailed_task(ws_scope, read.plan_ref, version, row, context_factory, archived),
            "scope": scope,
            "plan": project_plan(entry, read.plan_ref),
        }
