"""Complete filtered suggestions, with shared spreadsheet injection escaping."""

import csv
import io

from core.models.report_export import ReportExport
from core.models.workbench_calibration import EXPORT_TOO_LARGE_MESSAGE, MAX_EXPORT_BYTES
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_terms import (
    CALIBRATION_COLUMN_LABELS,
    CALIBRATION_DEVIATION_FILTER_LABELS,
    CALIBRATION_SORT_LABELS,
    CALIBRATION_STATUS_FILTER_LABELS,
    COLUMN_FILTER_MODE_LABELS,
    SORT_DIRECTION_LABELS,
)
from core.services.common.excel_templates import configure_export_sheet
from core.services.report.exporters.xlsx import append_write_only_row, close_workbook
from core.services.workbench.calibration.table import MISSING_LABELS, SOURCE_LABELS, filter_value_label
from core.services.workbench.facts.export_cells import csv_cell, detail_text, local_time_text, messages_text
from core.services.workbench.facts.export_names import export_stamp
from core.services.workbench.facts.process_file_xml import preserve_carriage_returns

HEADERS = (
    "图号",
    "零件名称",
    "工序号",
    "工序名称",
    "工序来源",
    "原定额（小时/件）",
    "建议定额（小时/件）",
    "偏差百分比",
    "偏差计算状态",
    "可用完工记录数",
    "待核对完工记录数",
    "剔除原因",
    "数据截至",
    "筛选范围",
)


# 偏差计算状态的中文写法；接口仍返回这四个代码。
_DEVIATION_BASIS_LABELS = {
    "old_unknown": "原定额未填写",
    "old_zero": "原定额为 0",
    "suggestion_unavailable": "暂无建议",
    "relative": "按原定额计算相对偏差",
}


def _exclusion_text(reasons):
    """剔除原因按校准详情的写法：每类原因后注条数。"""
    if not reasons:
        return "无"
    return "；".join(f"{reason.message}（{reason.count} 条记录）" for reason in reasons)


def _optional_value(key, value):
    return MISSING_LABELS[key] if value is None else value


def _row_values(row, as_of_text, scope):
    """工序来源、偏差计算状态和剔除原因写中文，时刻写空格写法，其余列照原值写出（偏差照写带正负的数）。
    会缺值的只有原定额、建议定额与偏差三列，缺值词与页面表格同一份。"""
    return [
        row.part_no,
        row.part_name,
        row.sequence,
        row.operation_label,
        SOURCE_LABELS[row.source],
        _optional_value("old_unit_hours", row.old_unit_hours),
        _optional_value("suggested_unit_hours", row.suggested_unit_hours),
        _optional_value("absolute_deviation_percent", row.deviation_percent),
        _DEVIATION_BASIS_LABELS[row.deviation_basis],
        row.sample_count,
        row.candidate_count,
        _exclusion_text(row.exclusion_reasons),
        as_of_text,
        scope,
    ]


def _column_filter_text(column, rule):
    return (
        COLUMN_FILTER_MODE_LABELS[rule["mode"]]
        + " "
        + "、".join(filter_value_label(column, key) for key in rule["values"])
    )


def scope_text(query_scope, rows):
    """筛选范围写成“项目：值”，项目名与取值同页面筛选栏与表头；没选的条件（空、“全部”）不写。搜索词照原值；
    限定零件写它的图号与零件名（导出行都属于这个零件）；列筛选只写生效的列（只显示勾选的值，或不显示取消勾选的值），
    每个所选值写页面筛选框里的字。每页条数不影响导出内容，不写。"""
    items = []
    if query_scope["query"]:
        items.append(("搜索", query_scope["query"]))
    if query_scope["part_ref"] is not None:
        items.append(("限定零件", rows[0].part_no + " · " + rows[0].part_name))
    if query_scope["source"] is not None:
        items.append(("工序来源", SOURCE_LABELS[query_scope["source"]]))
    if query_scope["status"] != "all":
        items.append(("状态", CALIBRATION_STATUS_FILTER_LABELS[query_scope["status"]]))
    if query_scope["deviation"] != "all":
        items.append(("偏差", CALIBRATION_DEVIATION_FILTER_LABELS[query_scope["deviation"]]))
    items += [
        ("排序", CALIBRATION_SORT_LABELS[query_scope["sort"]]),
        ("顺序", SORT_DIRECTION_LABELS[query_scope["direction"]]),
    ]
    # 没有列筛选时范围里不带这个键；“全选”存成不显示、没有值，页面也不当作已筛选。
    for column, rule in query_scope.get("column_filters", {}).items():
        if rule["mode"] == "include" or rule["values"]:
            items.append(("筛选" + CALIBRATION_COLUMN_LABELS[column], _column_filter_text(column, rule)))
    return detail_text([items])


def _export_values(rows, as_of_text, scope):
    values = [_row_values(row, as_of_text, scope) for row in rows]
    if sum(len(str(value).encode("utf-8")) for row in values for value in row) > MAX_EXPORT_BYTES:
        raise WorkbenchCommandRejected("export_too_large", EXPORT_TOO_LARGE_MESSAGE, 413)
    return values


def _csv(values, headers, output):
    text = io.StringIO(newline="")
    writer = csv.writer(text)
    writer.writerow(headers)
    for row in values:
        writer.writerow([csv_cell(value) for value in row])
    output.write(text.getvalue().encode("utf-8-sig"))
    return "text/csv;charset=utf-8"


def _xlsx(values, headers, output, metadata_rows):
    import openpyxl

    workbook = openpyxl.Workbook(write_only=True)
    saved = False
    try:
        sheet = workbook.create_sheet("校准建议")
        configure_export_sheet(sheet)
        append_write_only_row(sheet, headers, is_header=True)
        for row in values:
            append_write_only_row(sheet, row)
        metadata = workbook.create_sheet("范围与计算方式")
        for row in metadata_rows:
            append_write_only_row(metadata, row)
        for ws in workbook.worksheets:
            preserve_carriage_returns(ws)
        workbook.save(output)
        saved = True
    finally:
        close_workbook(workbook, saved=saved)
    return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def export_calibration(query_scope, source_constraints, rows, snapshot, format_name):
    """``rows`` are the non-empty filtered ``CalibrationSuggestion`` records admitted by ``export_suggestions``."""
    scope = scope_text(query_scope, rows)
    as_of_text = local_time_text(snapshot["as_of"])
    values = _export_values(rows, as_of_text, scope)
    headers = list(HEADERS)
    output = io.BytesIO()
    if format_name == "csv":
        mime = _csv(values, headers, output)
    else:
        metadata_rows = (
            ("数据来源", "生产库"),
            ("数据截至", as_of_text),
            ("筛选范围", scope),
            ("来源限制", messages_text([item["message"] for item in source_constraints])),
            ("采用与修改", "请在工时校准页面预检并采用；模板定额以后还可以修改，已有批次和历史计划保留原值。"),
        )
        mime = _xlsx(values, headers, output, metadata_rows)
    if output.tell() > MAX_EXPORT_BYTES:
        raise WorkbenchCommandRejected("export_too_large", EXPORT_TOO_LARGE_MESSAGE, 413)
    output.seek(0)
    filename = "工时校准明细-" + export_stamp(snapshot["as_of"]) + "." + format_name
    return ReportExport(filename, mime, output, estimated_rows=len(rows))
