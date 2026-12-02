"""Import planning from the retained decoded file and full-cohort exports; AJ validates all facts."""

import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import AbstractSet, Any, Dict, FrozenSet, List, Mapping, Optional, Set, Tuple, Union

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_execution import ProductionReport
from core.models.workbench_execution_input import ACTUAL_DATA_FIELDS
from core.models.workbench_terms import REPORT_SOURCE_LABELS
from core.services.execution.ledger_reader import ExecutionLedgerReadScope
from core.services.workbench.facts.execution_projection import (
    COMPLETION_BASIS_TEXT,
    DATA_QUALITY_TEXT,
    EXECUTION_STATE_TEXT,
)
from core.services.workbench.facts.export_cells import local_time_text
from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository
from data.repositories.workbench_field_query_repo import WorkbenchFieldQueryRepository

from .field_report_files_codec import encode_reports
from .field_report_files_identity import identity_values, matched_task, task_index
from .production_report_prepare import new_report_key
from .production_report_validation import excel_supplement_target

# 一行报工自己填写的内容。设备人员不在其中：模板按计划预填，原样留着不说明这一行要报工；
# 只填了备注的行也要导入，带原报工编号时给那条报工补备注。
_FILLED_FIELDS = ACTUAL_DATA_FIELDS + ('remark',)


def _generated_blank_report_no(source_ref: str, row_number: int) -> str:
    return 'BG-X-' + source_ref + '-' + str(row_number)


@dataclass(frozen=True)
class ClassifiedReportRows:
    """单次源行预分类产物：在读快照内分出拒绝、空白、待核对行，并产出收窄后的目标任务集、含空白单号任务集与预读单号表。"""

    source_ref: str
    rows: List[Dict[str, Any]]
    active: List[Tuple[Dict[str, Any], str]]
    task_refs: Tuple[str, ...]
    blank_number_task_refs: FrozenSet[str]
    persisted_by_number: Dict[str, Any]
    parsed_times: Dict[str, datetime]


@dataclass(frozen=True)
class PreloadedReportTargets:
    """文件行解析后的预读单号表与逐行早查已确认的同工序活跃补齐目标引用。"""

    by_number: Dict[str, Any]
    supplement_targets: Tuple[Optional[str], ...]


def _content_numbers(
    blank_counts: Counter,
    claimed_by_task: Mapping[str, Set[str]],
    content_indexes: Mapping[str, Mapping[Tuple[Any, ...], List[str]]],
) -> Dict[Tuple[str, Tuple[Any, ...]], Optional[str]]:
    """每组同任务同内容的空单号行只决定一次：没有未被认领的旧报工就开新单，一行对一条就认回，其余分不清。"""
    resolved: Dict[Tuple[str, Tuple[Any, ...]], Optional[str]] = {}
    for (task_ref, content_key), count in blank_counts.items():
        all_matches = content_indexes[task_ref].get(content_key, ())
        claimed = claimed_by_task.get(task_ref, ())
        if not any(no not in claimed for no in all_matches):
            resolved[(task_ref, content_key)] = 'new'
        elif len(all_matches) == 1 and count == 1:
            resolved[(task_ref, content_key)] = all_matches[0]
        else:
            resolved[(task_ref, content_key)] = None
    return resolved


class FieldReportFileService:
    def __init__(self, conn, *, production):
        self.queries = WorkbenchFieldQueryRepository(conn)
        self.execution_repo = WorkbenchExecutionRepository(conn)
        self.production = production

    def classify_source(self, source) -> ClassifiedReportRows:
        return self.classify_rows(
            source.parsed(),
            source_ref=source.source_ref,
            parsed_times=source.parsed_times(),
        )

    def classify_rows(
        self,
        rows: List[Dict[str, Any]],
        *,
        source_ref: str,
        parsed_times: Dict[str, datetime],
    ) -> ClassifiedReportRows:
        """单次源行预分类：先于范围匹配与任务读取分出解码错、空白与未入库模板空行。

        对无实际填报内容但带显式单号的行，在读快照内结合同文件有内容行已认领单号与库内
        ``WorkbenchProductionReports`` 单次闭包查询判定；既未被同文件有内容行认领也不在库中的单号
        （如模板预填的 ``BG-T-*`` 未填行）直接标为 ``blank``，不收集进 ``task_refs``、不进入 ``matched_task``。
        """
        pending: List[Tuple[Dict[str, Any], str, bool]] = []
        claimed_by_filled: Set[str] = set()
        for row in rows:
            if row['errors']:
                row['result'] = 'rejected'
                continue
            value = row['values']
            number = value['report_no']
            has_filled = any(value[key] not in (None, '') for key in _FILLED_FIELDS)
            if not has_filled and not number:
                row['result'] = 'blank'
                continue
            if has_filled:
                if number:
                    claimed_by_filled.add(number)
                pending.append((row, number, False))
            else:
                pending.append((row, number, True))

        unclaimed_unfilled_numbers = {
            number for _, number, is_unfilled in pending if is_unfilled and number not in claimed_by_filled
        }
        filled_query_numbers = {
            number if number else _generated_blank_report_no(source_ref, row['row'])
            for row, number, is_unfilled in pending
            if not is_unfilled
        }
        persisted_by_number = self.execution_repo.report_headers(
            filled_query_numbers | unclaimed_unfilled_numbers
        )
        if unclaimed_unfilled_numbers:
            active: List[Tuple[Dict[str, Any], str]] = []
            for row, number, is_unfilled in pending:
                if is_unfilled and number not in claimed_by_filled and number not in persisted_by_number:
                    row['result'] = 'blank'
                    continue
                active.append((row, number))
        else:
            active = [(row, number) for row, number, _ in pending]

        refs: List[str] = []
        seen_refs: Set[str] = set()
        blank_number_task_refs: Set[str] = set()
        for row, number in active:
            task_ref = row['values']['task_ref']
            if task_ref:
                if task_ref not in seen_refs:
                    seen_refs.add(task_ref)
                    refs.append(task_ref)
                if not number:
                    blank_number_task_refs.add(task_ref)
        return ClassifiedReportRows(
            source_ref=source_ref,
            rows=rows,
            active=active,
            task_refs=tuple(refs),
            blank_number_task_refs=frozenset(blank_number_task_refs),
            persisted_by_number=persisted_by_number,
            parsed_times=parsed_times,
        )

    def _resource_index(self, machine_terms: AbstractSet[str], operator_terms: AbstractSet[str]):
        result: Dict[str, Dict[Tuple[str, str], Set[str]]] = {'codes': {}, 'labels': {}}
        for row in self.queries.active_resource_index_rows(
            machine_terms=machine_terms,
            operator_terms=operator_terms,
        ):
            for index, value in (('codes', row["entity_key"]), ('labels', row["label"])):
                if value:
                    result[index].setdefault((row["kind"], value), set()).add(row["ref"])
        return result

    @staticmethod
    def _resource(index, kind, value):
        if not value:
            return None
        options = index['codes'].get((kind, value)) or index['labels'].get((kind, value), set())
        if len(options) != 1:
            raise WorkbenchCommandRejected('invalid_input', '填的设备或人员在系统里找不到，或者有重名分不清，请核对。', 422)
        return next(iter(options))

    def _candidates(self, tasks, classified: ClassifiedReportRows):
        """对预分类后的待核对行做范围匹配、复用轻读交付的旧空单号内容索引与资源解析。"""
        by_ref = task_index(tasks)
        matched: List[Tuple[Dict[str, Any], str, str, str]] = []
        persisted_by_number = classified.persisted_by_number
        content_indexes: Dict[str, Mapping[Tuple[Any, ...], List[str]]] = {}
        for row, number in classified.active:
            try:
                task = matched_task(row, by_ref)
            except WorkbenchCommandRejected as exc:
                row['result'] = 'rejected'
                row['errors'].append({'row': row['row'], 'message': str(exc), 'code': exc.code})
                continue
            task_ref = task['task_ref']
            matched.append((row, task_ref, task['operation_ref'], number))
            if not number and task_ref not in content_indexes:
                by_content, generated_headers = task['generated_report_index']
                content_indexes[task_ref] = by_content
                for report_no, header in generated_headers.items():
                    persisted_by_number.setdefault(report_no, header)

        valid_matched: List[Tuple[Dict[str, Any], str, Dict[str, Any], str, Optional[str]]] = []
        machine_terms: Set[str] = set()
        operator_terms: Set[str] = set()
        for row, task_ref, operation_ref, number in matched:
            supplement_ref: Optional[str] = None
            if number:
                try:
                    supplement_ref = excel_supplement_target(persisted_by_number.get(number), operation_ref)
                except WorkbenchCommandRejected as exc:
                    row['result'] = 'rejected'
                    row['errors'].append({'row': row['row'], 'message': str(exc), 'code': exc.code})
                    continue
            value = row['values']
            if value['machine_label']:
                machine_terms.add(value['machine_label'])
            if value['operator_label']:
                operator_terms.add(value['operator_label'])
            valid_matched.append((row, task_ref, value, number, supplement_ref))

        resources = self._resource_index(machine_terms, operator_terms) if (machine_terms or operator_terms) else None
        candidates = []
        claimed_by_task: Dict[str, Set[str]] = defaultdict(set)
        blank_counts: Counter = Counter()
        for row, task_ref, value, number, supplement_ref in valid_matched:
            try:
                payload = {key: value[key] for key in _FILLED_FIELDS if value[key] not in (None, '')}
                for kind in ('machine', 'operator'):
                    selected = self._resource(resources, kind, value[kind + '_label'])
                    if selected is not None:
                        payload['actual_' + kind + '_ref'] = selected
            except WorkbenchCommandRejected as exc:
                row['result'] = 'rejected'
                row['errors'].append({'row': row['row'], 'message': str(exc), 'code': exc.code})
                continue
            payload['source'] = 'excel'
            if number:
                claimed_by_task[task_ref].add(number)
                candidates.append((row, task_ref, payload, number, None, supplement_ref))
            else:
                content_key = new_report_key(payload)
                blank_counts[(task_ref, content_key)] += 1
                candidates.append((row, task_ref, payload, None, content_key, None))
        return candidates, _content_numbers(blank_counts, claimed_by_task, content_indexes), persisted_by_number

    def _items_from_classified(self, tasks, classified: ClassifiedReportRows):
        """两遍解析：先认下文件里显式填写的报工编号，再给空单号行按内容找回系统生成编号的旧导入报工。

        早先的空单号导入只存了生成的编号，没存原文件；同工序里一条旧报工只能被一行空单号认回，
        多行争同一条、一行对多条、或同内容旧报工只被认领了一部分，都要用户填原报工编号，不能悄悄合并。
        """
        candidates, resolved, persisted_by_number = self._candidates(tasks, classified)
        items, positions, supplement_targets, generated_report_nos = [], [], [], set()
        for row, task_ref, payload, fixed_no, content_key, supplement_ref in candidates:
            if fixed_no is None:
                fixed_no = resolved[(task_ref, content_key)]
                if fixed_no == 'new':
                    fixed_no = _generated_blank_report_no(classified.source_ref, row['row'])
                    generated_report_nos.add(fixed_no)
                elif fixed_no is None:
                    row['result'] = 'rejected'
                    row['errors'].append({'row': row['row'], 'message': '内容相同的导入报工无法唯一对应，请填写原报工编号。',
                                          'code': 'invalid_input'})
                    continue
            payload['report_no'] = fixed_no
            items.append({'action': 'create', 'ref': task_ref, 'payload': payload})
            positions.append(row['row'])
            supplement_targets.append(supplement_ref)
            row['result'] = 'pending'
        preloaded = PreloadedReportTargets(
            by_number=persisted_by_number,
            supplement_targets=tuple(supplement_targets),
        )
        return classified.rows, items, positions, preloaded, generated_report_nos

    def prepare_classified(
        self,
        ledger_scope: ExecutionLedgerReadScope,
        classified: ClassifiedReportRows,
        cohort,
    ):
        """Return the public preview and its private, already checked batch facts."""
        rows, items, positions, preloaded, generated_report_nos = self._items_from_classified(
            cohort['tasks'], classified
        )
        check, preparation = None, None
        if not any(row['errors'] for row in rows):
            task_operation_refs = {task['task_ref']: task['operation_ref'] for task in cohort['tasks']}
            try:
                check, preparation = self._checked_rows(
                    ledger_scope,
                    items,
                    rows,
                    positions,
                    preloaded=preloaded,
                    task_operation_refs=task_operation_refs,
                    generated_report_nos=generated_report_nos,
                    parsed_times=classified.parsed_times,
                )
            except WorkbenchCommandRejected as exc:
                # 没有行号的是整批拒绝（如报工历史超过读取上限、工艺前后关系核对不了），原样作为这次请求的错误返回。
                if exc.row_number is None:
                    raise
                self._preview_error(exc, rows, positions)
        rejected = sum(bool(row['errors']) for row in rows)
        summary = {'total': len(rows), 'blank': sum(row['result'] == 'blank' for row in rows), 'rejected': rejected,
                   'changed': check['changed'] if check else 0, 'unchanged': check['unchanged'] if check else 0}
        public = [{'row': row['row'], 'result': row['result'], 'errors': row['errors']} for row in rows]
        return {'rows': public, 'summary': summary, 'can_confirm': not rejected and bool(items),
                'actual_source_ref': classified.source_ref, 'scope': cohort['scope']}, preparation

    def _checked_rows(
        self,
        ledger_scope: ExecutionLedgerReadScope,
        items,
        rows,
        positions,
        *,
        task_operation_refs: Mapping[str, str],
        preloaded: PreloadedReportTargets,
        generated_report_nos: AbstractSet[str],
        parsed_times: Dict[str, datetime],
    ):
        preparation = (
            self.production.prepare_batch_in_scope(
                ledger_scope,
                items,
                preloaded_by_number=preloaded.by_number,
                supplement_targets=preloaded.supplement_targets,
                task_operation_refs=task_operation_refs,
                generated_report_nos=generated_report_nos,
                parsed_times=parsed_times,
            )
            if items
            else None
        )
        checked = preparation.rows if preparation else []
        changed = len(preparation.appended) if preparation else 0
        mapped = dict(zip(positions, checked))
        for row in rows:
            if row['row'] in mapped:
                item = mapped[row['row']]
                row['result'] = item['result'] if item['result'] == 'unchanged' else item['action']
        return {'changed': changed, 'unchanged': len(checked) - changed}, preparation

    @staticmethod
    def _preview_error(exc, rows, positions):
        """把落在第 ``exc.row_number`` 条报工上的拒绝挂到它的 Excel 行。"""
        original = positions[exc.row_number - 1]
        target = next(row for row in rows if row['row'] == original)
        target['result'] = 'rejected'
        target['errors'].append({'row': original, 'message': str(exc), 'code': exc.code, 'conflicts': exc.conflicts})

    @staticmethod
    def _export_row(report: Optional[ProductionReport], task, codes):
        # 只有分次报工模板新开的空白行按计划预填设备人员；已有报工（含模板带出的未补齐报工）一律带真实已存值，
        # 不能把计划资源当成实际资源填进去，否则原样回导会被当成补齐并判完工。
        if report is None:
            return {
                'report_no': 'BG-T-' + uuid.uuid4().hex,
                'batch_id': task['batch_id'],
                'operation_label': task['operation_label'],
                'completed_quantity': None,
                'actual_start': None,
                'actual_end': None,
                'effective_processing_hours': None,
                'machine_label': codes.get(task['planned_machine_ref']),
                'operator_label': codes.get(task['planned_operator_ref']),
                'remark': '',
                **identity_values(task),
            }
        return {
            'report_no': report.report_no,
            'batch_id': task['batch_id'],
            'operation_label': task['operation_label'],
            'completed_quantity': report.completed_quantity,
            # 回导按解析后的时刻比较（空格与 T 都认，解析成同一个已存值），所以写成和页面一样的空格写法原样导回仍是“未改”。
            'actual_start': local_time_text(report.actual_start),
            'actual_end': local_time_text(report.actual_end),
            'effective_processing_hours': report.effective_processing_hours,
            'machine_label': codes.get(report.actual_machine_ref),
            'operator_label': codes.get(report.actual_operator_ref),
            'remark': report.remark,
            **identity_values(task),
        }

    @staticmethod
    def download(cohort, template, *, resource_codes):
        if template:
            rows = [
                FieldReportFileService._export_row(report, task, resource_codes)
                for task in cohort['tasks']
                for report in task['template_reports']
            ]
            return encode_reports(rows, summaries=(), metadata=()), len(rows)
        rows = []
        summaries: List[List[Optional[Union[str, int, float]]]] = [['批次号', '工序', '应做数量', '累计完成', '剩余数量', '工序状态', '完成依据', '资料完整性']]
        metadata: List[List[Optional[Union[str, int, float]]]] = [['报工编号', '录入时间', '报工来源', '补齐及更正次数']]
        for task in cohort['tasks']:
            p = task['execution']
            summaries.append([task['batch_id'], task['operation_label'], p.target_quantity, p.known_completed_quantity,
                              p.remaining_quantity, EXECUTION_STATE_TEXT[p.execution_state],
                              None if p.completion_basis is None else COMPLETION_BASIS_TEXT[p.completion_basis],
                              DATA_QUALITY_TEXT[p.data_quality]])
            rows.extend(FieldReportFileService._export_row(report, task, resource_codes) for report in p.reports)
            for report in p.reports:
                corrections = report.revision_count - 1
                metadata.append([report.report_no, local_time_text(report.recorded_at),
                                 REPORT_SOURCE_LABELS[report.source], corrections])
        # 模板和导出都带说明表，两者的差别只剩要不要另外附汇总与录入信息。
        return encode_reports(rows, summaries=summaries, metadata=metadata), len(rows)
