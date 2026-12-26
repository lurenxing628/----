"""Download the entire snapshot cohort: CSV is encoded row by row while it is sent, XLSX uses a spooled write-only stream."""

from __future__ import annotations

import codecs
import csv
import io

from core.models.report_export import ReportExport
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_resource_file import DISPLAY_NAMES
from core.models.workbench_terms import (
    REPORT_ACTION_LABELS,
    REPORT_CATALOG_SELECTION_LABELS,
    REPORT_FOCUS_LABELS,
    REPORT_REVISION_FIELD_LABELS,
    REPORT_SCOPE_LABELS,
    REPORT_SOURCE_LABELS,
    UTILIZATION_METRIC_SOURCE_LABELS,
)
from core.services.report.exporters.xlsx import append_write_only_row, close_workbook
from core.services.report.report_engine import ReportEngine
from core.services.workbench.facts.bounded_export_stream import save_workbook_stream
from core.services.workbench.facts.execution_projection import DATA_QUALITY_TEXT
from core.services.workbench.facts.export_cells import boolean_text, csv_cell, detail_text, local_time_text
from core.services.workbench.facts.export_names import export_stamp
from core.services.workbench.facts.process_file_xml import preserve_carriage_returns
from core.services.workbench.facts.table_cells import number_text, percent_number

from .columns import SUMMARY_FIELDS, export_title

# 更正前后各项里的时刻与数；其余一项（备注）是文本。
_REVISION_TIMES = ("actual_start", "actual_end")
_REVISION_NUMBERS = ("completed_quantity", "effective_processing_hours")
# 更正前后的实际设备编码与人员工号（均在同一读快照内批量解析，不输出 48 位内部编号）。
_REVISION_RESOURCES = (
    ("actual_machine_ref", "machine", "原设备编码", "新设备编码"),
    ("actual_operator_ref", "operator", "原人员工号", "新人员工号"),
)
# 交付与逐次报工专题的行按工序来源决定有效工时是否适用；其余专题（设备/人员工时已排除外协，质量与目录报表无工时列）恒适用。
_HOURS_APPLICABILITY_TOPICS = frozenset(("delivery", "records"))
_APPLICABLE_HOUR_COLUMNS = frozenset(("effective_processing_hours", "known_effective_processing_hours"))


def _revision_value(key, value, *, hours_applicable):
    """更正前后的一项：外协工时写“不适用”；时刻写空格写法，数写最短十进制，没有值写“未知”，与报工详情页同一格一致。"""
    if key == "effective_processing_hours" and not hours_applicable:
        return "不适用"
    if value is None:
        return "未知"
    if key in _REVISION_TIMES:
        return local_time_text(value)
    if key in _REVISION_NUMBERS:
        return number_text(value)
    return value


def _declared_operator_text(value: str) -> str:
    return value or "未填写"


def correction_history_text(history, *, hours_applicable, resource_codes):
    """完整更正记录：每次更正一条，列动作、登记时间、原因、记录人、经办人、更正前后各项、临时顶班与可读原/新设备编码及人员工号。"""
    entries = []
    prev_cover = None
    for revision in history:
        before, after = revision["before"], revision["after"]
        current_cover = revision["temporary_cover"]
        items = [
            ("动作", REPORT_ACTION_LABELS[revision["action"]]),
            ("登记时间", local_time_text(revision["recorded_at"])),
            ("原因", revision["reason"] or "无"),
            ("记录人", revision["local_operator"]),
            ("经办人", _declared_operator_text(revision["declared_operator"])),
        ]
        if before is None:
            items.append(("更正前", "新增，无原值"))
            items += [
                (label, _revision_value(key, after[key], hours_applicable=hours_applicable))
                for key, label in REPORT_REVISION_FIELD_LABELS.items()
            ]
            cover_text = boolean_text(current_cover) if hours_applicable else "不适用"
        else:
            items += [
                (
                    label,
                    f"{_revision_value(key, before[key], hours_applicable=hours_applicable)}"
                    f" → {_revision_value(key, after[key], hours_applicable=hours_applicable)}",
                )
                for key, label in REPORT_REVISION_FIELD_LABELS.items()
            ]
            cover_text = f"{boolean_text(prev_cover)} → {boolean_text(current_cover)}" if hours_applicable else "不适用"
        items.append(("临时顶班", cover_text))
        prev_cover = current_cover
        resource_items = []
        for key, kind, old_label, new_label in _REVISION_RESOURCES:
            codes = resource_codes[kind]
            old_ref = None if before is None else before[key]
            new_ref = after[key]
            if before is None:
                if new_ref is not None:
                    resource_items.append((new_label, codes[new_ref]))
            elif old_ref is not None or new_ref is not None:
                resource_items.append((old_label, "未填写" if old_ref is None else codes[old_ref]))
                resource_items.append((new_label, "未填写" if new_ref is None else codes[new_ref]))
        entries.append(items + resource_items)
    return detail_text(entries)


# 每列按它是什么写：代号换成中文、时刻写空格写法、是否写“是 / 否”、更正记录写成逐次明细；其余列是文本或数，
# 照原值（资料待补取行里已写好的 ``data_gaps_text``；还没有报工时它是空串，文件里留空格子，不写“未知”）。代号本身留在接口里不动。
_CELL_WRITERS = {
    "data_quality": DATA_QUALITY_TEXT.__getitem__,
    "source": REPORT_SOURCE_LABELS.__getitem__,
    **dict.fromkeys(
        ("planned_start", "planned_end", "actual_start", "confirmed_finish", "event_time", "actual_end", "recorded_at"),
        local_time_text,
    ),
    "records_complete": boolean_text,
    "declared_operator": _declared_operator_text,
}


def _cell(column_key, value, *, hours_applicable, resource_codes):
    if column_key in _APPLICABLE_HOUR_COLUMNS and not hours_applicable:
        return "不适用"
    if column_key == "correction_history":
        return correction_history_text(value, hours_applicable=hours_applicable, resource_codes=resource_codes)
    if value is None:
        return "未知"
    writer = _CELL_WRITERS.get(column_key)
    return value if writer is None else writer(value)


def _summary_value(key, value, unit, *, hours_applicable):
    """摘要按规格的单位写：纯外协范围的工时项写“不适用”；完成率写成百分数（0.5 写 50，0.57 写 57），
    换算同分析类导出的 ``percent_number``；分母为空的完成率与其余空值一样写未知。"""
    if key in _APPLICABLE_HOUR_COLUMNS and hours_applicable is False:
        return "不适用"
    if value is None:
        return "未知"
    if unit == "%":
        return percent_number(value)
    return value


def _analysis_scope_items(scope, selected):
    """现场分析：页面已选条件摘要里出现的项，按筛选栏的顺序；选中的批次、资源写 ``selected`` 里的名称。"""
    items = []
    if scope["plan_finish_date_from"] is not None:
        items += [
            (REPORT_SCOPE_LABELS["plan_finish_date_from"], scope["plan_finish_date_from"]),
            (REPORT_SCOPE_LABELS["plan_finish_date_to"], scope["plan_finish_date_to"]),
        ]
    if scope["batch_ref"] is not None:
        items.append((REPORT_SCOPE_LABELS["batch_ref"], selected["batch_ref"]))
    if scope["query"]:
        items.append((REPORT_SCOPE_LABELS["query"], scope["query"]))
    if scope["resource_type"] is not None:
        items.append((REPORT_SCOPE_LABELS["resource_type"], DISPLAY_NAMES[scope["resource_type"]]))
    if scope["resource_ref"] is not None:
        items.append((REPORT_SCOPE_LABELS["resource_ref"], selected["resource_ref"]))
    if scope["actual_machine_ref"] is not None:
        items.append((REPORT_SCOPE_LABELS["actual_machine_ref"], selected["actual_machine_ref"]))
    if scope["actual_operator_ref"] is not None:
        items.append((REPORT_SCOPE_LABELS["actual_operator_ref"], selected["actual_operator_ref"]))
    if scope["focus"] != "all":
        items.append((REPORT_SCOPE_LABELS["focus"], REPORT_FOCUS_LABELS[scope["focus"]]))
    return items


def _catalog_scope_items(scope):
    """目录报表：统计起止日、搜索词；资源负荷另写占用来源。"""
    items = []
    if scope["window_date_from"] is not None:
        items += [("统计起日", scope["window_date_from"]), ("统计止日", scope["window_date_to"])]
    if scope["query"]:
        items.append(("搜索", scope["query"]))
    if scope["kind"] == "utilization":
        items.append(("占用来源", UTILIZATION_METRIC_SOURCE_LABELS[scope["metric_source"]]))
    return items


def _plan_label(plan):
    return f"正式计划第 {plan['version']} 版"


def _notes_text(notes):
    """顺次拼接统计说明与待补资料：句末已有句号的说明不再追加分号。"""
    parts = [note.rstrip("；") for note in notes if note]
    return "".join(part if part.endswith("。") else part + "；" for part in parts).rstrip("；")


def scope_text(data):
    """筛选范围写成“项目：值”：项目名与取值用页面上的叫法，计划显示为正式计划版本号；没选的条件（空、“全部”）不写。"""
    scope = data["scope"]
    plan_label = _plan_label(data["plan"])
    if scope["kind"] == "execution_analysis":
        items = [("计划", plan_label)] + _analysis_scope_items(scope, data["scope_labels"])
    else:
        items = [
            ("统计范围", REPORT_CATALOG_SELECTION_LABELS[scope["selection"]]),
            ("计划", plan_label),
        ]
        items += _catalog_scope_items(scope)
    return detail_text([items])


def metadata(data, snapshot):
    return [
        ["数据来源", data["provenance"]],
        ["计划", _plan_label(data["plan"])],
        ["数据截至", local_time_text(snapshot["as_of"])],
        ["筛选范围", scope_text(data)],
        ["统计说明与待补资料", _notes_text(data["data_gaps"])],
    ]


def ensure_export_size(count: int) -> int:
    if count > ReportEngine.EXPORT_MAX_ROWS:
        raise WorkbenchCommandRejected(
            "export_too_large",
            "这次筛出来的条数超过一次能导出的上限，请缩小筛选范围后再点「导出」。",
            413,
        )
    return count


def iter_export_values(topic, columns, rows, *, resource_codes):
    """逐行生成导出格子，不先把整份结果展开成一张二维表。"""
    keys = [column["key"] for column in columns]
    check_hours = topic in _HOURS_APPLICABILITY_TOPICS
    return (
        [
            _cell(
                key,
                row[key],
                hours_applicable=row["processing_hours_applicable"] if check_hours else True,
                resource_codes=resource_codes,
            )
            for key in keys
        ]
        for row in rows
    )


def _csv_chunks(header, body):
    """首块是单个 UTF-8 BOM 加表头行，之后每块是一行数据，行尾都是 ``\\r\\n``。

    只编码调用方已取齐的内存行，生成时不连数据库：下载响应在读事务和读额度都释放后才逐块取它。"""
    text = io.StringIO()
    writer = csv.writer(text, lineterminator="\r\n")

    def take():
        value = text.getvalue()
        text.seek(0)
        text.truncate()
        return value.encode("utf-8")

    writer.writerow(header)
    yield codecs.BOM_UTF8 + take()
    for row in body:
        writer.writerow(row)
        yield take()


class _ChunkReader(io.RawIOBase):
    """把逐块生成的字节当成只读文件交给下载响应：响应按块读出、边生成边发送，整份文件不在内存里拼成一块。"""

    def __init__(self, chunks):
        super().__init__()
        self._chunks = chunks
        self._pending = memoryview(b"")

    def readable(self):
        return True

    def readinto(self, buffer):
        # 每块至少一个行尾，不会是空块：剩余的读完才取下一块。
        if not self._pending:
            chunk = next(self._chunks, None)
            if chunk is None:
                return 0
            self._pending = memoryview(chunk)
        target = memoryview(buffer)
        size = min(len(target), len(self._pending))
        target[:size] = self._pending[:size]
        self._pending = self._pending[size:]
        return size

    def close(self):
        """发完或对方断开时由下载响应关闭：立即结束逐行生成，放掉还没发出的块。"""
        self._pending = memoryview(b"")
        self._chunks.close()
        super().close()


def export_table(data, rows, snapshot, format_name, estimated_rows: int) -> ReportExport:
    if not rows:
        raise WorkbenchCommandRejected("empty_export", "当前筛选范围里没有可导出的结果，请放宽筛选条件后重试。", 422)
    topic = data["topic"]
    columns = data["columns"]
    resource_codes = data["resource_codes"] if topic == "records" else {}
    filename = export_title(topic) + "-" + export_stamp(snapshot["as_of"])
    if format_name == "csv":
        header = [column["label"] for column in columns] + [
            "数据截至",
            "筛选范围",
            "数据来源",
            "统计说明与待补资料",
        ]
        static_values = [
            csv_cell(value)
            for value in [
                local_time_text(snapshot["as_of"]),
                scope_text(data),
                data["provenance"],
                _notes_text(data["data_gaps"]),
            ]
        ]
        body = (
            [csv_cell(value) for value in row] + static_values
            for row in iter_export_values(topic, columns, rows, resource_codes=resource_codes)
        )
        stream = io.BufferedReader(_ChunkReader(_csv_chunks(header, body)))
        return ReportExport(filename + ".csv", "text/csv;charset=utf-8", stream, estimated_rows=estimated_rows)
    import openpyxl

    workbook = openpyxl.Workbook(write_only=True)
    saved = False
    try:
        sheet = workbook.create_sheet("范围与计算方式")
        for row in metadata(data, snapshot):
            append_write_only_row(sheet, row)
        summary = data["summary"]
        hours_applicable = summary["processing_hours_applicable"]
        for key, label, unit in SUMMARY_FIELDS:
            append_write_only_row(
                sheet,
                [
                    label + "（" + unit + "）",
                    _summary_value(key, summary[key], unit, hours_applicable=hours_applicable),
                ],
            )
        sheet = workbook.create_sheet("范围全部结果")
        append_write_only_row(sheet, [column["label"] for column in columns], is_header=True)
        for row in iter_export_values(topic, columns, rows, resource_codes=resource_codes):
            append_write_only_row(sheet, row)
        for ws in workbook.worksheets:
            preserve_carriage_returns(ws)
        output = save_workbook_stream(workbook)
        saved = True
    finally:
        close_workbook(workbook, saved=saved)
    return ReportExport(filename + ".xlsx", ReportEngine.XLSX_CONTENT_TYPE, output, estimated_rows=estimated_rows)
