from __future__ import annotations

import io
import os
import sys
import tempfile
from contextlib import suppress
from functools import lru_cache
from typing import Any, BinaryIO, Dict, List, Optional, Sequence, cast

from core.models.workbench_terms import DELAY_DIAGNOSIS_EXPORT_HEADERS
from core.services.common.excel_templates import (
    mark_xlsx_text_cell,
    preserve_xlsx_archive_carriage_returns,
    validate_xlsx_cell,
)
from core.services.workbench.facts.bounded_export_stream import save_workbook_archive
from core.services.workbench.facts.process_file_xml import preserve_carriage_returns


@lru_cache(maxsize=None)
def _cell_styles():
    """表头加粗字体、表头对齐和正文对齐；样式按值登记进工作簿，所有单元格共用这三个对象。"""
    from openpyxl.styles import Alignment, Font

    return Font(bold=True), Alignment(horizontal="center", vertical="center"), Alignment(vertical="top", wrap_text=True)


def _auto_width(ws) -> None:
    from openpyxl.utils import get_column_letter

    widths: Dict[int, int] = {}
    for row in ws.iter_rows():
        for cell in row:
            text = "" if cell.value is None else str(cell.value)
            widths[cell.column] = max(widths.get(cell.column, 0), len(text))
    for col_idx, content_width in widths.items():
        ws.column_dimensions[get_column_letter(col_idx)].width = min(max(content_width + 2, 12), 36)


def _append_row(ws, values: List[Any]) -> None:
    checked = [validate_xlsx_cell(v) for v in values]
    ws.append(checked)
    row_idx = ws.max_row
    for col_idx, value in enumerate(checked, 1):
        mark_xlsx_text_cell(ws.cell(row_idx, col_idx), value)


def append_write_only_row(ws, values: Sequence[Any], *, is_header: bool = False) -> None:
    from openpyxl.cell import WriteOnlyCell

    bold, header_alignment, body_alignment = _cell_styles()
    row_cells: List[Any] = []
    for value in values:
        checked = validate_xlsx_cell(value)
        cell = mark_xlsx_text_cell(WriteOnlyCell(ws, value=checked), checked)
        if is_header:
            cell.font = bold
            cell.alignment = header_alignment
        else:
            cell.alignment = body_alignment
        row_cells.append(cell)
    ws.append(row_cells)


def _format_sheet(ws) -> None:
    bold, header_alignment, body_alignment = _cell_styles()
    ws.freeze_panes = "A2"
    for cell in ws[1]:
        cell.font = bold
        cell.alignment = header_alignment
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = body_alignment
    _auto_width(ws)


def _save_workbook_buffer(wb, *, write_only: bool) -> BinaryIO:
    if write_only:
        for sheet in wb.worksheets:
            preserve_carriage_returns(sheet)
        buf = cast(BinaryIO, tempfile.SpooledTemporaryFile(max_size=4 * 1024 * 1024, mode="w+b"))
        try:
            save_workbook_archive(wb, buf)
        except BaseException:
            with suppress(OSError):
                buf.close()
            raise
        buf.seek(0)
        return buf
    buf = io.BytesIO()
    wb.save(buf)
    raw = buf.getvalue()
    patched = preserve_xlsx_archive_carriage_returns(raw)
    if patched is not raw:
        return io.BytesIO(patched)
    buf.seek(0)
    return buf


def close_workbook(wb, *, saved: bool = False) -> None:
    active_exc = sys.exc_info()[1]
    cleanup_error: Optional[Exception] = None
    if wb.write_only and not saved:
        for sheet in wb._sheets:
            writer = sheet._writer
            if writer is not None:
                if not sheet.closed:
                    if sheet._rows is not None:
                        try:
                            sheet._rows.close()
                        except Exception as exc:
                            if cleanup_error is None:
                                cleanup_error = exc
                    try:
                        writer.close()
                    except Exception as exc:
                        if cleanup_error is None:
                            cleanup_error = exc
                try:
                    if os.path.exists(writer.out):
                        writer.cleanup()
                except Exception as exc:
                    if cleanup_error is None:
                        cleanup_error = exc
    try:
        wb.close()
    except Exception as exc:
        if cleanup_error is None:
            cleanup_error = exc
    if cleanup_error is not None and active_exc is None:
        raise cleanup_error


_OVERDUE_HEADERS = [
    "类别",
    "批次号",
    "图号",
    "名称",
    "数量",
    "交期",
    "完工/截至时间",
    "超期(天)",
    "超期(小时)",
    *DELAY_DIAGNOSIS_EXPORT_HEADERS,
]
_EXECUTION_REVIEW_HEADERS = [
    "批次",
    "工序",
    "计划开始",
    "实际开始",
    "开工偏差",
    "计划结束",
    "实际结束",
    "完工偏差",
    "计划资源",
    "实际资源",
    "现场反馈状态",
]


def _append_summary_sheet(wb, summary_rows: List[List[Any]], *, write_only: bool) -> None:
    if write_only:
        ws = wb.create_sheet("查询摘要")
        append_write_only_row(ws, ["项目", "内容"], is_header=True)
        for row in summary_rows:
            append_write_only_row(ws, row)
        return

    ws = wb.worksheets[0]
    ws.title = "查询摘要"
    _append_row(ws, ["项目", "内容"])
    for row in summary_rows:
        _append_row(ws, row)
    ws.freeze_panes = "A2"
    ws.column_dimensions["A"].width = 18
    ws.column_dimensions["B"].width = 42
    bold, _header_alignment, body_alignment = _cell_styles()
    for row in ws.iter_rows():
        row[0].font = bold
        for cell in row:
            cell.alignment = body_alignment


def export_overdue_xlsx(
    items: List[Dict[str, Any]],
    *,
    summary_rows: List[List[Any]],
    write_only: bool = False,
) -> BinaryIO:
    import openpyxl

    wb = openpyxl.Workbook(write_only=write_only)
    saved = False
    try:
        _append_summary_sheet(wb, summary_rows, write_only=write_only)
        ws = wb.create_sheet("超期清单")
        if write_only:
            append_write_only_row(ws, _OVERDUE_HEADERS, is_header=True)
        else:
            _append_row(ws, _OVERDUE_HEADERS)
        append = append_write_only_row if write_only else _append_row
        for item in items:
            append(
                ws,
                [
                    item["bucket_label"],
                    item["batch_id"],
                    item["part_no"],
                    item["part_name"],
                    item["quantity"],
                    item["due_date"],
                    item["finish_time"] or item["as_of_time"],
                    item["delay_days"],
                    item["delay_hours"],
                    item["delay_summary"],
                    item["delay_explanation"],
                    item["delay_gap_text"],
                    item["delay_suggestion"],
                ],
            )
        if not write_only:
            _format_sheet(ws)

        buf = _save_workbook_buffer(wb, write_only=write_only)
        saved = True
        return buf
    finally:
        close_workbook(wb, saved=saved)


def export_utilization_xlsx(
    machines: List[Dict[str, Any]],
    operators: List[Dict[str, Any]],
    *,
    summary_rows: List[List[Any]],
    write_only: bool = False,
) -> BinaryIO:
    import openpyxl

    wb = openpyxl.Workbook(write_only=write_only)
    saved = False
    try:
        _append_summary_sheet(wb, summary_rows, write_only=write_only)
        for kind, title, labels, rows in (
            ("machine", "设备负荷", ["设备编号", "设备名称"], machines),
            ("operator", "人员负荷", ["工号", "姓名"], operators),
        ):
            sheet = wb.create_sheet(title)
            header = labels + [
                "班表内占用(小时)",
                "任务数",
                "可用工时(小时)",
                "整窗占用率(%)",
                "累计负荷(小时)",
                "重叠负荷(小时)",
                "班表外占用(小时)",
                "计算方式版本",
                "计算说明",
            ]
            if write_only:
                append_write_only_row(sheet, header, is_header=True)
            else:
                _append_row(sheet, header)
            for row in rows:
                values = [
                    row[kind + "_id"],
                    row[kind + "_name"],
                    row["hours"],
                    row["task_count"],
                    row["capacity_hours"],
                    row["utilization_percent"],
                    row["summed_load_hours"],
                    row["overlap_hours"],
                    row["outside_calendar_hours"],
                    row["metric_version"],
                    row["availability_note"],
                ]
                if write_only:
                    append_write_only_row(sheet, values)
                else:
                    _append_row(sheet, values)
            if not write_only:
                _format_sheet(sheet)
        buf = _save_workbook_buffer(wb, write_only=write_only)
        saved = True
        return buf
    finally:
        close_workbook(wb, saved=saved)


def export_downtime_impact_xlsx(
    machines: List[Dict[str, Any]],
    *,
    summary_rows: List[List[Any]],
    write_only: bool = False,
) -> BinaryIO:
    import openpyxl

    wb = openpyxl.Workbook(write_only=write_only)
    saved = False
    try:
        _append_summary_sheet(wb, summary_rows, write_only=write_only)
        ws = wb.create_sheet("停机影响")
        header = ["设备编号", "设备名称", "停机时长(小时)", "停机次数", "与排程重叠(小时)", "重叠次数"]
        if write_only:
            append_write_only_row(ws, header, is_header=True)
        else:
            _append_row(ws, header)
        append = append_write_only_row if write_only else _append_row
        for row in machines:
            append(
                ws,
                [
                    row["machine_id"],
                    row["machine_name"],
                    row["downtime_hours"],
                    row["downtime_count"],
                    row["schedule_overlap_hours"],
                    row["schedule_overlap_count"],
                ],
            )
        if not write_only:
            _format_sheet(ws)

        buf = _save_workbook_buffer(wb, write_only=write_only)
        saved = True
        return buf
    finally:
        close_workbook(wb, saved=saved)


def export_execution_review_xlsx(
    rows: List[Dict[str, Any]],
    *,
    summary_rows: List[List[Any]],
    write_only: bool = False,
) -> BinaryIO:
    import openpyxl

    wb = openpyxl.Workbook(write_only=write_only)
    saved = False
    try:
        _append_summary_sheet(wb, summary_rows, write_only=write_only)
        ws = wb.create_sheet("计划和现场实际")
        if not write_only:
            _append_row(ws, _EXECUTION_REVIEW_HEADERS)
            for row in rows:
                _append_row(ws, _execution_review_values(row))
            _format_sheet(ws)
        else:
            append_write_only_row(ws, _EXECUTION_REVIEW_HEADERS, is_header=True)
            for row in rows:
                append_write_only_row(ws, _execution_review_values(row))

        buf = _save_workbook_buffer(wb, write_only=write_only)
        saved = True
        return buf
    finally:
        close_workbook(wb, saved=saved)


def _execution_review_values(row: Dict[str, Any]) -> List[Any]:
    return [
        row["batch_id_label"],
        row["operation_label"],
        row["planned_start_time_label"],
        row["actual_start_time_label"],
        row["start_deviation_label"],
        row["planned_end_time_label"],
        row["actual_end_time_label"],
        row["end_deviation_label"],
        row["planned_resource_label"],
        row["actual_resource_label"],
        row["feedback_status_label"],
    ]
