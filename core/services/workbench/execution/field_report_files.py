"""Import planning from the retained decoded file and full-cohort exports; AJ validates all facts.

An import is not bound to the page's filters or version: each row names its operation by its 工序永久编号 and new
reports go to that operation's in-use task in the current official plan (``FieldFileCohortService``). Preview and
confirmation admit the rows and read every fact checking them needs inside one read snapshot (``read_preview`` /
``read_confirm``), then check them after it closes (``check_preview`` / ``check_confirm``)."""

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import AbstractSet, Any, Dict, Iterator, List, Mapping, Optional, Set, Tuple, Union, cast

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_execution import ProductionReport
from core.models.workbench_execution_input import ACTUAL_DATA_FIELDS
from core.models.workbench_field_report_file import allocate_template_report_no, is_valid_template_report_no
from core.models.workbench_terms import MAINTENANCE_ENTRY_PATHS, REPORT_SOURCE_LABELS
from core.services.execution.ledger_reader import ExecutionLedgerReadScope
from core.services.workbench.facts.execution_projection import (
    DATA_QUALITY_TEXT,
    EXECUTION_STATE_TEXT,
)
from core.services.workbench.facts.export_cells import local_time_text
from core.services.workbench.facts.file_issues_csv import ImportIssue
from core.services.workbench.facts.table_cells import number_text
from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository
from data.repositories.workbench_field_query_repo import WorkbenchFieldQueryRepository

from .field_file_cohort import FieldFileTargets
from .field_report_files_codec import encode_reports
from .field_report_files_identity import identity_values, source_operation
from .production_report import ReadReportFileBatch
from .production_report_prepare import PreparedReportBatch
from .production_report_validation import excel_supplement_target

# 一行报工自己填写的内容。判断新报工行是否为空白行只看这四项与备注；
# 只填了备注的行也要导入，带原报工编号时给那条报工补备注。
_FILLED_FIELDS = ACTUAL_DATA_FIELDS + ("remark",)

#: 问题清单里报工冲突的定位列：一条冲突关联几道工序就展开几行。
ISSUE_LOCATORS = ("关联批次", "关联工序", "分件", "正式计划版本", "计划开始", "计划结束", "冲突说明")

_DELTA_FIELDS = (
    ("completed_quantity", "数量"),
    ("actual_start", "实际开工"),
    ("actual_end", "本次完工"),
    ("effective_processing_hours", "有效工时"),
    ("actual_machine_ref", "实际设备"),
    ("actual_operator_ref", "实际人员"),
    ("remark", "备注"),
)
_DELTA_STATUS_SUMMARY = {
    "unchanged": "与已有报工一致，不重复写入",
    "blank": "未填写实际报工内容，忽略",
    "rejected": "校验未通过，不写入",
    "pending": "整批存在其他问题，尚未完成写入判定",
}


def _format_delta_value(field: str, value: Any, resource_display: Mapping[str, str]) -> str:
    if field == "completed_quantity":
        return number_text(value)
    if field == "effective_processing_hours":
        return number_text(value) + " 小时"
    if field in ("actual_start", "actual_end"):
        return cast(str, local_time_text(value))
    if field in ("actual_machine_ref", "actual_operator_ref"):
        return resource_display[value]
    return str(value)


def _build_row_delta(
    result: str,
    raw_delta: Mapping[str, Any],
    resource_display: Mapping[str, str],
) -> Dict[str, Any]:
    """将预检路径产出的单行真实写入差量转为前端与接口共用的结构化差量摘要。"""
    if result in ("create", "supplement"):
        fields = [
            {
                "field": key,
                "label": label,
                "value": _format_delta_value(key, raw_delta[key], resource_display),
            }
            for key, label in _DELTA_FIELDS
            if key in raw_delta
        ]
        prefix = "写入：" if result == "create" else "补齐："
        return {"fields": fields, "summary": prefix + "；".join(f"{item['label']} {item['value']}" for item in fields)}
    return {"fields": [], "summary": _DELTA_STATUS_SUMMARY[result]}


@dataclass(frozen=True)
class ClassifiedReportRows:
    """单次源行预分类产物：在读快照内分出拒绝、空白、待核对行，并产出待核对行的任务编号与预读单号表。"""

    rows: List[Dict[str, Any]]
    active: List[Tuple[Dict[str, Any], str]]
    task_refs: Tuple[str, ...]
    persisted_by_number: Dict[str, Any]
    parsed_times: Dict[str, datetime]


@dataclass(frozen=True)
class PreparedReportItems:
    """文件行准入后的共用命令产物：供预检与确认共享，不含预检专属展示信息。"""

    rows: List[Dict[str, Any]]
    items: List[Dict[str, Any]]
    task_operation_refs: Dict[str, str]
    supplement_targets: Tuple[Optional[str], ...]


@dataclass
class PreviewPresentation:
    """预检专属的定型收集结构：只由预检路径构造，承接 Excel 行号位置与资源展示名。"""

    positions: List[int] = field(default_factory=list)
    resource_display: Dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class FilePreviewReads:
    """预检在读快照内准入的文件行与展示收集；没有拒绝行且有待写报工时带上这批报工核对要读的全部事实（``read``）。"""

    prepared: PreparedReportItems
    presentation: PreviewPresentation
    read: Optional[ReadReportFileBatch]


_CONFIRM_STALE = "预检之后报工记录有变化，请点「重新预检」。"


@contextmanager
def _row_rejections_stale() -> Iterator[None]:
    """确认时落在某一行上的拒绝说明预检之后报工记录有变化；整批拒绝（没有行号）原样返回。"""
    try:
        yield
    except WorkbenchCommandRejected as exc:
        if exc.row_number is None:
            raise
        raise WorkbenchCommandRejected("stale_write", _CONFIRM_STALE) from exc


def _issue_location(conflict) -> Tuple[Any, ...]:
    """台账核对报的一条冲突在问题清单里的定位（``ISSUE_LOCATORS``）；关联工序在当前正式计划里没有安排时版本与计划时段留空。"""
    plan = conflict["plan"]
    arrangement = (
        (None, None, None)
        if plan is None
        else (plan["version"], local_time_text(plan["start"]), local_time_text(plan["end"]))
    )
    return (
        (conflict["batch_id"], conflict["operation_label"], conflict["piece_id"]) + arrangement + (conflict["message"],)
    )


def report_issues(rows: List[Dict[str, Any]]) -> Tuple[ImportIssue, ...]:
    """这次预检的全部行问题，按 Excel 行号写进问题清单；编号列写这一行的报工编号（报工编号格本身读不出时留空）。
    只有台账核对报的冲突带定位，每道关联工序展开一行；解码与身份核对的问题没有 ``conflicts``，写一行、定位列留空。"""
    return tuple(
        ImportIssue(
            row["row"],
            row["values"].get("report_no") or None,
            "拒绝",
            error["message"],
            tuple(_issue_location(conflict) for conflict in error.get("conflicts", ())),
        )
        for row in rows
        for error in row["errors"]
    )


class FieldReportFileService:
    def __init__(self, conn, *, production):
        self.queries = WorkbenchFieldQueryRepository(conn)
        self.execution_repo = WorkbenchExecutionRepository(conn)
        self.production = production

    def classify_source(self, source) -> ClassifiedReportRows:
        return self.classify_rows(
            source.parsed(),
            parsed_times=source.parsed_times(),
        )

    def classify_rows(
        self,
        rows: List[Dict[str, Any]],
        *,
        parsed_times: Dict[str, datetime],
    ) -> ClassifiedReportRows:
        """单次源行预分类：先于范围匹配与任务读取分出解码错、空白、空单号与同文件重号行。

        对无实际填报内容（``_FILLED_FIELDS`` 全空）但带显式单号的行，在读快照内结合同文件有内容行已认领单号与库内
        ``WorkbenchProductionReports`` 单次闭包查询判定；既未被同文件有内容行认领也不在库中的单号
        （如模板预填的 ``BG-T-*`` 未填行）直接标为 ``blank``，不收集进 ``task_refs``、不再核对身份。
        对其余全部待核对行执行空单号拒绝与全文件单号唯一性校验。
        """
        pending: List[Tuple[Dict[str, Any], Optional[str], bool]] = []
        claimed_by_filled: Set[str] = set()
        for row in rows:
            if row["errors"]:
                row["result"] = "rejected"
                continue
            value = row["values"]
            number: Optional[str] = value["report_no"]
            has_filled = any(value[key] not in (None, "") for key in _FILLED_FIELDS)
            if not has_filled and not number:
                row["result"] = "blank"
                continue
            if has_filled:
                if number:
                    claimed_by_filled.add(number)
                pending.append((row, number, False))
            else:
                pending.append((row, number, True))

        query_numbers = {number for _, number, _ in pending if number}
        persisted_by_number = self.execution_repo.report_headers(query_numbers)
        active: List[Tuple[Dict[str, Any], str]] = []
        first_row_by_number: Dict[str, int] = {}
        refs: List[str] = []
        seen_refs: Set[str] = set()
        for row, number, is_unfilled in pending:
            if is_unfilled and number not in claimed_by_filled and number not in persisted_by_number:
                row["result"] = "blank"
                continue
            if not number:
                row["result"] = "rejected"
                row["errors"].append(
                    {
                        "row": row["row"],
                        "message": (
                            "报工单号不能为空。请保留模板里预填的报工单号；"
                            "同一道工序需要多条新报工时，请在下载模板时调大每道未完工工序预留新行数。"
                        ),
                        "code": "invalid_input",
                    }
                )
                continue
            first_row = first_row_by_number.get(number)
            if first_row is not None:
                row["result"] = "rejected"
                row["errors"].append(
                    {
                        "row": row["row"],
                        "message": (
                            f"报工单号“{number}”在同一份文件里重复出现（首次出现在第 {first_row} 行）。"
                            "每条报工请使用各自预填的报工单号，不要复制。"
                        ),
                        "code": "invalid_input",
                    }
                )
                continue
            first_row_by_number[number] = row["row"]
            active.append((row, number))
            task_ref = row["values"]["task_ref"]
            if task_ref and task_ref not in seen_refs:
                seen_refs.add(task_ref)
                refs.append(task_ref)
        return ClassifiedReportRows(
            rows=rows,
            active=active,
            task_refs=tuple(refs),
            persisted_by_number=persisted_by_number,
            parsed_times=parsed_times,
        )

    def _resource_index(
        self,
        machine_terms: AbstractSet[str],
        operator_terms: AbstractSet[str],
        *,
        display_out: Optional[Dict[str, str]],
    ):
        codes: Dict[Tuple[str, str], Set[str]] = {}
        labels: Dict[Tuple[str, str], Set[str]] = {}
        for row in self.queries.active_resource_index_rows(
            machine_terms=machine_terms,
            operator_terms=operator_terms,
        ):
            code, label = row["entity_key"], row["label"]
            if display_out is not None:
                display_out[row["ref"]] = f"{code} · {label}" if label and label != code else code
            for index, value in ((codes, code), (labels, label)):
                if value:
                    index.setdefault((row["kind"], value), set()).add(row["ref"])
        return {"codes": codes, "labels": labels}

    @staticmethod
    def _resource(index, kind, value):
        if not value:
            return None
        options = index["codes"].get((kind, value)) or index["labels"].get((kind, value), set())
        if not options:
            label = "设备" if kind == "machine" else "人员"
            raise WorkbenchCommandRejected(
                "invalid_input",
                f"填的实际{label}“{value}”在系统里找不到。请先到「{MAINTENANCE_ENTRY_PATHS[kind]}」核对或维护后再导入。",
                422,
            )
        if len(options) > 1:
            label = "设备" if kind == "machine" else "人员"
            code_label = "设备编号" if kind == "machine" else "工号"
            raise WorkbenchCommandRejected(
                "invalid_input",
                f"填的实际{label}“{value}”有重名分不清。请改填唯一{code_label}，或先到「{MAINTENANCE_ENTRY_PATHS[kind]}」核对。",
                422,
            )
        return next(iter(options))

    def _items_from_classified(
        self,
        targets: FieldFileTargets,
        classified: ClassifiedReportRows,
        *,
        preview: Optional[PreviewPresentation] = None,
    ) -> PreparedReportItems:
        """对预分类后的待核对行按工序永久编号核对身份、判定已有原单补齐或预配单号新增，并批量解析实际资源。

        每行的报工对象是它这道工序在当前正式计划里的在用任务；工序没有在用任务（已撤出、删除或结案退出）时留文件里的
        任务编号，由台账核对按原报工补齐或按行拒绝新单。
        仅预检路径传入 ``PreviewPresentation`` 收集 Excel 行号与资源展示名；确认路径不传，保持零构造。"""
        persisted_by_number = classified.persisted_by_number
        valid_matched: List[Tuple[Dict[str, Any], str, str, Dict[str, Any], str, Optional[str]]] = []
        machine_terms: Set[str] = set()
        operator_terms: Set[str] = set()
        for row, number in classified.active:
            try:
                operation_ref = source_operation(row, targets.sources)
            except WorkbenchCommandRejected as exc:
                row["result"] = "rejected"
                row["errors"].append({"row": row["row"], "message": str(exc), "code": exc.code})
                continue
            existing = persisted_by_number.get(number)
            if existing is not None:
                try:
                    supplement_ref = excel_supplement_target(existing, operation_ref)
                except WorkbenchCommandRejected as exc:
                    row["result"] = "rejected"
                    row["errors"].append({"row": row["row"], "message": str(exc), "code": exc.code})
                    continue
                if supplement_ref is None:
                    row["result"] = "rejected"
                    row["errors"].append(
                        {
                            "row": row["row"],
                            "message": "这个报工单号已经属于另一道工序，不能改到当前工序。请保留模板里预填的报工单号。",
                            "code": "constraint_conflict",
                        }
                    )
                    continue
            else:
                if not is_valid_template_report_no(number, operation_ref):
                    row["result"] = "rejected"
                    row["errors"].append(
                        {
                            "row": row["row"],
                            "message": (
                                "这个报工单号不是当前工序的有效预留单号，可能被改写、多出空格或从其他工序复制。"
                                "请保留模板里预填的报工单号，需要更多新报工行时请在下载模板时调大预留新行数。"
                            ),
                            "code": "invalid_input",
                        }
                    )
                    continue
                supplement_ref = None
            task_ref = targets.current_tasks.get(operation_ref, row["values"]["task_ref"])
            value = row["values"]
            if value["machine_label"]:
                machine_terms.add(value["machine_label"])
            if value["operator_label"]:
                operator_terms.add(value["operator_label"])
            valid_matched.append((row, task_ref, operation_ref, value, number, supplement_ref))

        resources = (
            self._resource_index(
                machine_terms,
                operator_terms,
                display_out=None if preview is None else preview.resource_display,
            )
            if (machine_terms or operator_terms)
            else None
        )
        items: List[Dict[str, Any]] = []
        supplement_targets: List[Optional[str]] = []
        task_operation_refs: Dict[str, str] = {}
        for row, task_ref, operation_ref, value, number, supplement_ref in valid_matched:
            try:
                payload: Dict[str, Any] = {key: value[key] for key in _FILLED_FIELDS if value[key] not in (None, "")}
                for kind in ("machine", "operator"):
                    selected = self._resource(resources, kind, value[kind + "_label"])
                    if selected is not None:
                        payload["actual_" + kind + "_ref"] = selected
            except WorkbenchCommandRejected as exc:
                row["result"] = "rejected"
                row["errors"].append({"row": row["row"], "message": str(exc), "code": exc.code})
                continue
            payload["report_no"] = number
            items.append({"action": "create", "ref": task_ref, "payload": payload})
            task_operation_refs[task_ref] = operation_ref
            if preview is not None:
                preview.positions.append(row["row"])
                row["result"] = "pending"
            supplement_targets.append(supplement_ref)
        return PreparedReportItems(
            rows=classified.rows,
            items=items,
            task_operation_refs=task_operation_refs,
            supplement_targets=tuple(supplement_targets),
        )

    def _read_batch(
        self, ledger_scope: ExecutionLedgerReadScope, classified: ClassifiedReportRows, prepared: PreparedReportItems
    ) -> ReadReportFileBatch:
        return self.production.read_file_batch(
            ledger_scope,
            prepared.items,
            task_operation_refs=prepared.task_operation_refs,
            supplement_targets=prepared.supplement_targets,
            parsed_times=classified.parsed_times,
        )

    def read_preview(
        self,
        ledger_scope: ExecutionLedgerReadScope,
        classified: ClassifiedReportRows,
        targets: FieldFileTargets,
    ) -> FilePreviewReads:
        """仅文件预检路径，在读快照内：共用行准入，额外收集资源展示名与 Excel 行号；没有拒绝行时读齐这批报工核对要读的事实。"""
        presentation = PreviewPresentation()
        prepared = self._items_from_classified(targets, classified, preview=presentation)
        read = None
        if prepared.items and not any(row["errors"] for row in prepared.rows):
            try:
                read = self._read_batch(ledger_scope, classified, prepared)
            except WorkbenchCommandRejected as exc:
                # 没有行号的是整批拒绝（如报工历史超过读取上限），原样作为这次请求的错误返回。
                if exc.row_number is None:
                    raise
                self._preview_error(exc, prepared.rows, presentation.positions)
        return FilePreviewReads(prepared, presentation, read)

    def check_preview(self, reads: FilePreviewReads) -> Dict[str, Any]:
        """读快照结束后：状态模拟并构造行级写入差量与公开预检行。"""
        presentation, rows = reads.presentation, reads.prepared.rows
        check, deltas_by_row = None, {}
        if reads.read is not None:
            try:
                check, deltas_by_row = self._preview_checked_rows(reads.read, rows, presentation.positions)
            except WorkbenchCommandRejected as exc:
                # 没有行号的是整批拒绝（如工艺前后关系核对不了），原样作为这次请求的错误返回。
                if exc.row_number is None:
                    raise
                self._preview_error(exc, rows, presentation.positions)
        rejected = sum(bool(row["errors"]) for row in rows)
        summary = {
            "total": len(rows),
            "blank": sum(row["result"] == "blank" for row in rows),
            "rejected": rejected,
            "changed": check["changed"] if check else 0,
            "unchanged": check["unchanged"] if check else 0,
        }
        public = [
            {
                "row": row["row"],
                "result": row["result"],
                "delta": _build_row_delta(
                    row["result"],
                    deltas_by_row[row["row"]] if row["result"] in ("create", "supplement") else {},
                    presentation.resource_display,
                ),
                "errors": row["errors"],
            }
            for row in rows
        ]
        return {
            "rows": public,
            "summary": summary,
            "can_confirm": not rejected and bool(reads.prepared.items),
        }

    def read_confirm(
        self,
        ledger_scope: ExecutionLedgerReadScope,
        classified: ClassifiedReportRows,
        targets: FieldFileTargets,
    ) -> ReadReportFileBatch:
        """文件确认路径，在读快照内：共用行准入并读齐这批报工核对要读的事实，不构造资源展示名与 Excel positions。"""
        prepared = self._items_from_classified(targets, classified)
        if any(row["errors"] for row in prepared.rows) or not prepared.items:
            raise WorkbenchCommandRejected("stale_write", _CONFIRM_STALE)
        with _row_rejections_stale():
            return self._read_batch(ledger_scope, classified, prepared)

    def check_confirm(self, read: ReadReportFileBatch) -> PreparedReportBatch:
        """读快照结束后：状态模拟与整批核对，直接产出写入用的报工批，不构造差量摘要与公开预检行。"""
        with _row_rejections_stale():
            return self.production.prepare_file_batch(read)

    def _preview_checked_rows(self, read: ReadReportFileBatch, rows, positions):
        preparation = self.production.prepare_file_batch(read, collect_preview_deltas=True)
        checked = preparation.rows
        deltas_by_rev = preparation.preview_deltas
        changed = len(preparation.appended)
        mapped = dict(zip(positions, checked))
        deltas_by_row: Dict[int, Dict[str, Any]] = {}
        for row in rows:
            if row["row"] in mapped:
                item = mapped[row["row"]]
                row["result"] = item["result"] if item["result"] == "unchanged" else item["action"]
                if item["result"] == "committed":
                    deltas_by_row[row["row"]] = deltas_by_rev[item["revision_ref"]]
        return {"changed": changed, "unchanged": len(checked) - changed}, deltas_by_row

    @staticmethod
    def _preview_error(exc, rows, positions):
        """把落在第 ``exc.row_number`` 条报工上的拒绝挂到它的 Excel 行。"""
        original = positions[exc.row_number - 1]
        target = next(row for row in rows if row["row"] == original)
        target["result"] = "rejected"
        target["errors"].append({"row": original, "message": str(exc), "code": exc.code, "conflicts": exc.conflicts})

    @staticmethod
    def _export_row(report: Optional[ProductionReport], task, codes):
        # 计划设备、计划人员统一写在末尾只读参考列供核对；新开的空白模板行「实际设备」「实际人员」默认留空，
        # 已有报工（含模板带出的未补齐报工与导出）一律带真实已存的实际设备、实际人员。
        planned = {
            "planned_machine_label": codes.get(task["planned_machine_ref"]),
            "planned_operator_label": codes.get(task["planned_operator_ref"]),
        }
        if report is None:
            return {
                "report_no": allocate_template_report_no(task["operation_ref"]),
                "batch_id": task["batch_id"],
                "operation_label": task["operation_label"],
                "completed_quantity": None,
                "actual_start": None,
                "actual_end": None,
                "effective_processing_hours": None,
                "machine_label": None,
                "operator_label": None,
                "remark": "",
                **identity_values(task),
                **planned,
            }
        return {
            "report_no": report.report_no,
            "batch_id": task["batch_id"],
            "operation_label": task["operation_label"],
            "completed_quantity": report.completed_quantity,
            # 回导按解析后的时刻比较（空格与 T 都认，解析成同一个已存值），所以写成和页面一样的空格写法原样导回仍是“未改”。
            "actual_start": local_time_text(report.actual_start),
            "actual_end": local_time_text(report.actual_end),
            "effective_processing_hours": report.effective_processing_hours,
            "machine_label": codes.get(report.actual_machine_ref),
            "operator_label": codes.get(report.actual_operator_ref),
            "remark": report.remark,
            **identity_values(task),
            **planned,
        }

    @staticmethod
    def download(cohort, template, *, resource_codes):
        if template:
            rows = [
                FieldReportFileService._export_row(report, task, resource_codes)
                for task in cohort["tasks"]
                for report in task["template_reports"]
            ]
            return encode_reports(rows, summaries=(), metadata=()), len(rows)
        rows = []
        summaries: List[List[Optional[Union[str, int, float]]]] = [
            ["批次号", "分件编号", "工序", "计划应做", "累计完成", "剩余数量", "工序状态", "资料完整性"]
        ]
        metadata: List[List[Optional[Union[str, int, float]]]] = [
            ["报工单号", "登记时间", "报工来源", "补齐及更正次数"]
        ]
        for task in cohort["tasks"]:
            p = task["execution"]
            summaries.append(
                [
                    task["batch_id"],
                    task["piece_id"],
                    task["operation_label"],
                    p.target_quantity,
                    p.known_completed_quantity,
                    p.remaining_quantity,
                    EXECUTION_STATE_TEXT[p.execution_state],
                    DATA_QUALITY_TEXT[p.data_quality],
                ]
            )
            rows.extend(FieldReportFileService._export_row(report, task, resource_codes) for report in p.reports)
            for report in p.reports:
                corrections = report.revision_count - 1
                metadata.append(
                    [
                        report.report_no,
                        local_time_text(report.recorded_at),
                        REPORT_SOURCE_LABELS[report.source],
                        corrections,
                    ]
                )
        # 模板和导出都带说明表，两者的差别只剩要不要另外附汇总与录入信息。
        return encode_reports(rows, summaries=summaries, metadata=metadata), len(rows)
