"""Read/display orchestration only. AJ owns every execution projection and write."""

from contextlib import contextmanager
from dataclasses import dataclass
from typing import AbstractSet, Any, Dict, Iterator, List, Mapping, NoReturn, Optional, Sequence, Tuple

from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_execution import ExecutionProjection
from core.services.execution.ledger_reader import (
    ExecutionLedgerReadScope,
    project_loaded_operation,
)
from core.services.execution.projection import (
    active_report_dto,
    generated_report_content_index,
    projection_resource_refs,
)
from core.services.workbench.execution.field_workspace_scope import FieldScope
from core.services.workbench.facts.execution_projection import ExecutionContextFactory, attach_context
from core.services.workbench.facts.source_revisions import EXECUTION_SOURCE_KEYS, read_source_revisions
from core.services.workbench.facts.zero_duration import point_event_dto
from core.services.workbench.plan.projection import project_plan
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from core.services.workbench.plan.read_context import PlanReadContext
from core.shared.local_datetime import us_to_iso
from core.shared.pagination import page_count
from data.repositories.workbench_field_query_repo import (
    WorkbenchFieldQueryRepository,
    empty_field_summary,
)


@dataclass(frozen=True)
class FieldWorkspaceReadScope:
    plan_context: PlanReadContext
    ledger_scope: ExecutionLedgerReadScope


@dataclass(frozen=True)
class FieldReadState:
    """``scope`` is the effective admitted scope: the request's, pinned to the plan it resolved to."""

    plan_ref: Optional[str]
    scope: FieldScope
    state: str


# 查看当前正式计划时提示的已结案退出批次最多几批；再多请缩小搜索范围。
CLOSED_OUT_HINT_LIMIT = 20


def _not_in_scope():
    return WorkbenchCommandRejected('entity_not_found', '所选任务不在当前范围，请刷新后重选。', 404)


def _operation_conflict():
    return WorkbenchCommandRejected('constraint_conflict', '选中的工序和这条任务对不上，安排没有变化。请刷新页面后重新选择工序。')


def _reject_export_row_limit() -> NoReturn:
    raise WorkbenchCommandRejected('invalid_input', '导出超过 5000 行，请缩小筛选范围。', 422)


class FieldWorkspaceService:
    def __init__(self, conn, *, ledger=None):
        from .ledger import ExecutionLedgerService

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
        if scope.get('plan_ref'):
            return scope['plan_ref']
        current_plan = self.ledger.current_plan(ws_scope.ledger_scope)
        return current_plan['plan_ref'] if current_plan is not None else None

    def _selected_plan_header(self, ws_scope: FieldWorkspaceReadScope, plan_ref: str) -> Tuple[int, Dict[str, Any]]:
        entry, _ = ws_scope.plan_context.selected(plan_ref)
        return entry.version, project_plan(entry, plan_ref)

    def _labels(self, ledger_scope: ExecutionLedgerReadScope, refs, rows):
        """One batched read of every resource label in ``refs`` (what the shown reports record) or these tasks plan."""
        planned = {row[key] for row in rows for key in ('planned_machine_ref', 'planned_operator_ref') if row[key]}
        return {row['ref']: row['label'] for row in self.ledger.resources(ledger_scope, refs | planned)}

    @staticmethod
    def _projected_refs(projections):
        return {ref for projection in projections for ref in projection_resource_refs(projection)}

    @staticmethod
    def _operation_label(sequence: int, op_type_name: str) -> str:
        return f"{sequence} {op_type_name}"

    @classmethod
    def _build_task_row(cls, plan_ref: str, row: Mapping[str, Any], labels: Mapping[Optional[str], Any], source: Any,
                        execution: Any) -> Dict[str, Any]:
        part_name = row['part_name']
        sequence = row['seq']
        is_point = bool(row['is_point_event'])
        planned_start = us_to_iso(row['start_us'])
        planned_end = planned_start if is_point else us_to_iso(row['end_us'])
        task: Dict[str, Any] = {
            'task_ref': row['task_ref'],
            'plan_ref': plan_ref,
            'operation_ref': row['operation_ref'],
            'batch_id': row['batch_id'],
            'part_name': part_name if type(part_name) is str else '',
            'sequence': sequence,
            'operation_label': cls._operation_label(sequence, row['op_type_name']),
            'planned_start': planned_start,
            'planned_end': planned_end,
            'execution': execution,
            'piece_id': row['piece_id'],
            'quantity': row['quantity'],
            'batch_quantity': row['batch_quantity'],
            'quantity_basis': row['quantity_basis'],
            'quantity_reason': row['quantity_reason'],
        }
        if is_point:
            task.update(start=planned_start, end=planned_start, **point_event_dto())
        for kind in ('machine', 'operator'):
            ref_val = row['planned_' + kind + '_ref']
            task['planned_' + kind + '_ref'] = ref_val
            task['planned_' + kind + '_label'] = labels.get(ref_val)
        # 报工页据此对外协工序不提供实际设备、人员选择；写入时仍以服务端校验为准。
        task['source'] = source
        return task

    @staticmethod
    def _annotate_report_labels(reports, labels):
        for report in reports:
            for kind in ('machine', 'operator'):
                report['actual_' + kind + '_label'] = labels.get(report['actual_' + kind + '_ref'])

    @classmethod
    def _listed_execution(cls, projection: ExecutionProjection, labels) -> Dict[str, Any]:
        """A list row's execution: its active reports with resource labels and no write contexts. The browser
        records only from a task's detail, which issues them."""
        execution = projection.to_dict()
        cls._annotate_report_labels(execution['reports'], labels)
        return execution

    def _listed_tasks(
        self, ws_scope: FieldWorkspaceReadScope, plan_ref: str, rows: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """A page of tasks with their active reports only: no correction history, voids or write contexts.

        Recording reads the task's detail, which loads the full history and issues the write contexts."""
        if not rows:
            return []
        refs = [row['operation_ref'] for row in rows]
        facts = self.ledger.load(ws_scope.ledger_scope, refs, comparison_plan_ref=plan_ref, include_history=False)
        projected = {ref: project_loaded_operation(facts, ref) for ref in facts['operations']}
        labels = self._labels(ws_scope.ledger_scope, self._projected_refs(projected.values()), rows)
        return [
            self._build_task_row(
                plan_ref,
                row,
                labels,
                facts['operations'][row['operation_ref']]['source'],
                self._listed_execution(projected[row['operation_ref']], labels),
            )
            for row in rows
        ]

    def _detailed_task(
        self,
        ws_scope: FieldWorkspaceReadScope,
        plan_ref: str,
        version: int,
        row: Dict[str, Any],
        context_factory: ExecutionContextFactory,
    ) -> Dict[str, Any]:
        """One task with its full report history, voided reports and the write contexts recording uses."""
        ref = row['operation_ref']
        facts = self.ledger.load(ws_scope.ledger_scope, [ref], comparison_plan_ref=plan_ref, include_history=True)
        histories = facts['reports'].get(ref, {})
        execution = attach_context(
            project_loaded_operation(facts, ref),
            context_factory,
            self.ledger.fact_snapshot(facts, ref),
            task_ref=row['task_ref'],
            histories=histories,
            voids=facts['voids'],
            closed_out=ref in self.ledger.closed_out_operation_refs(facts),
        )
        reports = execution['reports'] + [item['report'] for item in execution['voided_reports']]
        refs = {report[key] for report in reports for key in ('actual_machine_ref', 'actual_operator_ref') if report[key]}
        labels = self._labels(ws_scope.ledger_scope, refs, [row])
        self._annotate_report_labels(reports, labels)
        other_plan_refs = [
            report['recorded_against_plan_ref']
            for report in reports
            if report['recorded_against_plan_ref'] != plan_ref
        ]
        other_versions = ws_scope.plan_context.resolve_plans(other_plan_refs) if other_plan_refs else {}
        for report in reports:
            recorded_ref = report['recorded_against_plan_ref']
            if recorded_ref == plan_ref:
                relation = 'current'
            else:
                relation = 'earlier' if other_versions[recorded_ref] < version else 'later'
            report['recorded_plan_relation'] = relation
        return self._build_task_row(plan_ref, row, labels, facts['operations'][ref]['source'], execution)

    def _locate_task(
        self,
        version: int,
        scope: FieldScope,
        locate_task_ref: Optional[str],
        locate_operation_ref: Optional[str],
    ) -> Optional[int]:
        """The page-order position of the task named by ``locate_task_ref`` or, without it, of the current
        task of ``locate_operation_ref`` (an outsourcing receipt knows only its operations); None outside the scope."""
        found = self.queries.locate_task_index(
            version, scope.filters, finish_bounds_us=scope.finish_bounds_us, range_bounds_us=scope.range_bounds_us,
            task_ref=locate_task_ref, operation_ref=locate_operation_ref,
        )
        if found is None:
            return None
        index, op_ref = found
        if locate_operation_ref is not None and op_ref != locate_operation_ref:
            raise _operation_conflict()
        return index

    def _closed_out_batches(
        self, ws_scope: FieldWorkspaceReadScope, read: FieldReadState, version: int, lost_operation_ref: Optional[str]
    ) -> List[Dict[str, Any]]:
        """查看当前正式计划时，要找的批次已结案退出了本版：只按工序定位、却定位不到当前任务时（``lost_operation_ref``）
        是这道工序所在的批次，否则是搜索词或批次范围匹配到的批次。每批带它最后一次排入的正式计划，现场可以转去那版
        查看、维护工时与备注。"""
        current = self.ledger.current_plan(ws_scope.ledger_scope)
        if current is None or current['plan_ref'] != read.plan_ref:
            return []
        if lost_operation_ref is not None:
            operation = self.ledger.repo.operation_rows([lost_operation_ref]).get(lost_operation_ref)
            if operation is None or operation['batch_id'] is None:
                return []
            batch_ids, query = [operation['batch_id']], None
        else:
            # 与现场列表同口径：搜索词去掉首尾空白后为空就是不搜。
            batch_ids, query = read.scope.filters.get('batch_ids'), read.scope.filters.get('query')
            if batch_ids is None and not query:
                return []
        return self.queries.closed_out_batches(version, batch_ids=batch_ids, query=query, limit=CLOSED_OUT_HINT_LIMIT)

    def prepare_read(self, ws_scope: FieldWorkspaceReadScope, scope: FieldScope) -> FieldReadState:
        if not self.conn.in_transaction:
            raise RuntimeError('Field cohort requires caller read snapshot.')
        filters = scope.filters
        plan_ref = self._plan_ref(ws_scope, filters)
        # 正式计划、批次工序与报工台账写入均由触发器推进 EXECUTION_SOURCE_KEYS 中的来源修订：指纹只绑来源修订（有计划时另绑落到该计划的范围）。
        if plan_ref is None:
            state = content_text({'revisions': read_source_revisions(self.conn, EXECUTION_SOURCE_KEYS)})
            return FieldReadState(None, scope, state)
        ws_scope.plan_context.resolve(plan_ref)
        effective = scope.with_plan(plan_ref)
        state = content_text({
            'scope': effective.filters,
            'revisions': read_source_revisions(self.conn, EXECUTION_SOURCE_KEYS),
        })
        return FieldReadState(plan_ref, effective, state)

    @classmethod
    def _file_task_base(cls, row: Mapping[str, Any]) -> Dict[str, Any]:
        return {
            'task_ref': row['task_ref'],
            'operation_ref': row['operation_ref'],
            'batch_id': row['batch_id'],
            'operation_label': cls._operation_label(row['seq'], row['op_type_name']),
            'piece_id': row['piece_id'],
            'planned_machine_ref': row['planned_machine_ref'],
            'planned_operator_ref': row['planned_operator_ref'],
        }

    def file_cohort(
        self,
        ws_scope: FieldWorkspaceReadScope,
        read: FieldReadState,
        *,
        task_refs: Sequence[str],
        blank_number_task_refs: AbstractSet[str],
    ) -> Dict[str, Any]:
        """报工文件导入的目标任务集读取：按 ``task_refs`` 点查任务，并仅为 ``blank_number_task_refs`` 构建空单号内容索引。"""
        if read.plan_ref is None or not task_refs:
            return {'scope': read.scope.filters, 'tasks': []}
        scope, bounds, range_us = read.scope.filters, read.scope.finish_bounds_us, read.scope.range_bounds_us
        version = ws_scope.plan_context.selected(read.plan_ref)[0].version
        rows = self.queries.field_file_task_rows(
            version, scope, finish_bounds_us=bounds, range_bounds_us=range_us, task_refs=task_refs
        )
        if not rows:
            return {'scope': scope, 'tasks': []}
        content_facts: Optional[Dict[str, Any]] = None
        if blank_number_task_refs:
            blank_op_refs = list(dict.fromkeys(
                row['operation_ref'] for row in rows if row['task_ref'] in blank_number_task_refs
            ))
            if blank_op_refs:
                facts = self.ledger.load(
                    ws_scope.ledger_scope,
                    blank_op_refs,
                    comparison_plan_ref=read.plan_ref,
                    include_history=True,
                )
                blank_loaded = {ref: project_loaded_operation(facts, ref) for ref in facts['operations']}
                content_facts = {
                    'active_reports': {
                        ref: [facts['reports'][ref][report.report_ref][-1] for report in projection.reports]
                        for ref, projection in blank_loaded.items()
                        if projection.reports
                    },
                    'projections': blank_loaded,
                }
        tasks = [
            {
                **self._file_task_base(row),
                **(
                    {'generated_report_index': generated_report_content_index(content_facts, row['operation_ref'])}
                    if content_facts is not None and row['task_ref'] in blank_number_task_refs
                    else {}
                ),
            }
            for row in rows
        ]
        return {'scope': scope, 'tasks': tasks}

    def export_cohort(
        self,
        ws_scope: FieldWorkspaceReadScope,
        read: FieldReadState,
        *,
        template: bool,
        row_limit: int,
    ) -> Dict[str, Any]:
        """报工导出与分次报工模板的有界读取：先无排序聚合核对精确导出行数上限，超限零拉行当场拒绝。"""
        if read.plan_ref is None:
            return {'scope': read.scope.filters, 'template': template, 'tasks': []}
        scope, bounds, range_us = read.scope.filters, read.scope.finish_bounds_us, read.scope.range_bounds_us
        version = ws_scope.plan_context.selected(read.plan_ref)[0].version
        if template:
            task_count, template_row_sum = self.queries.export_template_counts(
                version, scope, finish_bounds_us=bounds, range_bounds_us=range_us
            )
            if task_count == 0:
                return {'scope': scope, 'template': True, 'tasks': []}
            if template_row_sum > row_limit:
                _reject_export_row_limit()
            incomplete_rows = self.queries.field_file_task_rows(
                version, scope, finish_bounds_us=bounds, range_bounds_us=range_us, incomplete_only=True
            )
            missing_targets = [
                (row['operation_ref'], 1 if row['live_source'] == 'external' else 0)
                for row in incomplete_rows
                if row['rep_cnt'] > 0 and not row['records_complete']
            ]
            incomplete_by_op = (
                self.queries.incomplete_template_reports(missing_targets)
                if missing_targets
                else {}
            )
            return {
                'scope': scope,
                'template': True,
                'tasks': [
                    {
                        **self._file_task_base(row),
                        'template_reports': (
                            [active_report_dto(item) for item in incomplete_by_op[row['operation_ref']]]
                            if row['operation_ref'] in incomplete_by_op
                            else [None]
                        ),
                    }
                    for row in incomplete_rows
                ],
            }
        task_count, report_sum = self.queries.export_report_counts(
            version, scope, finish_bounds_us=bounds, range_bounds_us=range_us
        )
        if task_count == 0:
            return {'scope': scope, 'template': False, 'tasks': []}
        if report_sum > row_limit:
            _reject_export_row_limit()
        rows = self.queries.field_file_task_rows(
            version, scope, finish_bounds_us=bounds, range_bounds_us=range_us
        )
        facts = self.ledger.load(
            ws_scope.ledger_scope,
            [row['operation_ref'] for row in rows],
            comparison_plan_ref=read.plan_ref,
            include_history=False,
        )
        loaded = {ref: project_loaded_operation(facts, ref) for ref in facts['operations']}
        return {
            'scope': scope,
            'template': False,
            'tasks': [
                {
                    **self._file_task_base(row),
                    'execution': loaded[row['operation_ref']],
                }
                for row in rows
            ],
        }

    def file_resource_codes(self, ws_scope: FieldWorkspaceReadScope, cohort: Dict[str, Any]) -> Dict[str, str]:
        """按导出文件实际写出的资源引用批量查业务编码：模板只查空白行计划资源与待补齐报工实际资源。"""
        tasks = cohort['tasks']
        if cohort['template']:
            refs = {
                ref
                for task in tasks
                for report in task['template_reports']
                for ref in (
                    (task['planned_machine_ref'], task['planned_operator_ref'])
                    if report is None
                    else (report.actual_machine_ref, report.actual_operator_ref)
                )
                if ref is not None
            }
        else:
            refs = self._projected_refs(task['execution'] for task in tasks)
        if not refs:
            return {}
        return {row['ref']: row['business_code'] for row in self.ledger.resources(ws_scope.ledger_scope, refs)}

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
                raise WorkbenchCommandRejected('invalid_input', '翻页位置已失效，请回到第 1 页重新查询。', 400)
            result: Dict[str, Any] = {
                'plan': None,
                'scope': scope,
                'tasks': [],
                'summary': empty_field_summary(),
                'page': {'number': 1, 'size': size, 'total': 0, 'pages': 1, 'sort': [{'field': 'batch_id', 'direction': 'asc'}]},
                'closed_out_batches': [],
            }
            if check_task_ref is not None:
                result['checked_task'] = {'task_ref': check_task_ref, 'in_scope': False}
            return result
        version, plan_dto = self._selected_plan_header(ws_scope, read.plan_ref)
        checked_task: Optional[Dict[str, Any]] = None
        if check_task_ref is not None:
            checked_index = self._locate_task(version, read.scope, check_task_ref, None)
            checked_task = {'task_ref': check_task_ref, 'in_scope': checked_index is not None}
            index = checked_index
            lost_operation_ref = None
        else:
            index = self._locate_task(version, read.scope, locate_task_ref, locate_operation_ref) if locating else None
            if locating and index is None and locate_task_ref is not None:
                raise _not_in_scope()
            # 外协回执只知道工序：它已随批次结案退出本版时，返回本页并指出那批最后排入的正式计划。
            lost_operation_ref = locate_operation_ref if locating and index is None else None
        closed_out = self._closed_out_batches(ws_scope, read, version, lost_operation_ref)
        if lost_operation_ref is not None and not closed_out:
            raise _not_in_scope()
        summary = self.queries.field_summary(version, scope, finish_bounds_us=bounds, range_bounds_us=range_us)
        total = summary['tasks']
        pages = page_count(total, size)
        if index is not None:
            number = index // size + 1
        elif checked_task is not None or (clamp_page and not locating):
            number = min(max(1, number), pages)
        elif number > pages:
            raise WorkbenchCommandRejected('invalid_input', '翻页位置已失效，请回到第 1 页重新查询。', 400)
        page_rows = (
            self.queries.field_task_rows(version, scope, finish_bounds_us=bounds, range_bounds_us=range_us,
                                         limit=size, offset=(number - 1) * size)
            if total > 0
            else []
        )
        tasks = self._listed_tasks(ws_scope, read.plan_ref, page_rows)
        result = {
            'plan': plan_dto,
            'scope': scope,
            'tasks': tasks,
            'summary': summary,
            'page': {
                'number': number,
                'size': size,
                'total': total,
                'pages': pages,
                'sort': [{'field': 'batch_id', 'direction': 'asc'}],
            },
            'closed_out_batches': closed_out,
        }
        if checked_task is not None:
            result['checked_task'] = checked_task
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
            raise WorkbenchCommandRejected('constraint_conflict', '要核对的任务和打开的任务对不上，安排没有变化。请刷新页面后重新选择任务。')
        version, plan_dto = self._selected_plan_header(ws_scope, read.plan_ref)
        rows = self.queries.field_task_rows(version, scope, finish_bounds_us=read.scope.finish_bounds_us,
                                            range_bounds_us=read.scope.range_bounds_us, task_ref=task_ref)
        if not rows:
            raise _not_in_scope()
        # task_ref 在 Schedule 里唯一，按它最多读出一行。
        row = rows[0]
        if locate_operation_ref is not None and row['operation_ref'] != locate_operation_ref:
            raise _operation_conflict()
        return {'task': self._detailed_task(ws_scope, read.plan_ref, version, row, context_factory), 'scope': scope, 'plan': plan_dto}
