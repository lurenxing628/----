from __future__ import annotations

import os
import sys
from functools import lru_cache
from typing import Any, BinaryIO, Dict, Iterable, List, Optional, Sequence

from core.services.common.excel_templates import (
    configure_export_sheet,
    mark_xlsx_text_cell,
    validate_xlsx_cell,
)
from core.services.workbench.facts.bounded_export_stream import save_workbook_stream
from core.services.workbench.facts.process_file_xml import preserve_carriage_returns


@lru_cache(maxsize=None)
def _cell_styles():
    """表头加粗字体、表头对齐和正文对齐；样式按值登记进工作簿，所有单元格共用这三个对象。"""
    from openpyxl.styles import Alignment, Font

    return Font(bold=True), Alignment(horizontal="center", vertical="center"), Alignment(vertical="top", wrap_text=True)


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


def _save_workbook_buffer(wb) -> BinaryIO:
    for sheet in wb.worksheets:
        preserve_carriage_returns(sheet)
    return save_workbook_stream(wb)


def close_workbook(wb, *, saved: bool = False) -> None:
    active_exc = sys.exc_info()[1]
    cleanup_error: Optional[Exception] = None
    if not saved:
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


def _append_summary_sheet(wb, summary_rows: Sequence[Sequence[Any]]) -> None:
    ws = wb.create_sheet("查询摘要")
    configure_export_sheet(ws, (18, 42))
    append_write_only_row(ws, ["项目", "内容"], is_header=True)
    for row in summary_rows:
        append_write_only_row(ws, row)


def export_report_table_xlsx(
    sheet_title: str,
    headers: Sequence[str],
    rows: Iterable[Sequence[Any]],
    *,
    summary_rows: Sequence[Sequence[Any]],
) -> BinaryIO:
    import openpyxl

    wb = openpyxl.Workbook(write_only=True)
    saved = False
    try:
        _append_summary_sheet(wb, summary_rows)
        ws = wb.create_sheet(sheet_title)
        configure_export_sheet(ws)
        append_write_only_row(ws, headers, is_header=True)
        for row in rows:
            append_write_only_row(ws, row)
        buf = _save_workbook_buffer(wb)
        saved = True
        return buf
    finally:
        close_workbook(wb, saved=saved)


def export_execution_review_xlsx(
    rows: Iterable[Dict[str, Any]],
    *,
    summary_rows: Sequence[Sequence[Any]],
) -> BinaryIO:
    return export_report_table_xlsx(
        "计划和现场实际",
        _EXECUTION_REVIEW_HEADERS,
        (_execution_review_values(row) for row in rows),
        summary_rows=summary_rows,
    )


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
