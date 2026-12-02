"""One-pass process file downloads; no import row cap or implicit row selection."""

import codecs
import csv
from tempfile import SpooledTemporaryFile

from core.models.workbench_action_values import FileDownload
from core.models.workbench_process_file import (
    LABELS,
    file_columns,
    file_error,
    table_descriptor,
)
from core.models.workbench_table_descriptor import cell_notes
from core.services.common.excel_instruction_sheet import (
    add_enum_dropdowns,
    append_instruction_sheet,
    close_write_only_sheets,
)
from core.services.common.excel_templates import XLSX_MAX_ROWS, mark_xlsx_text_cell
from core.services.workbench.facts.bounded_export_stream import save_workbook_bytes
from core.services.workbench.facts.process_file_xml import preserve_carriage_returns

from .file_values import export_value


def encode_export_row(columns, row, number, file_format):
    if file_format == "xlsx" and number > XLSX_MAX_ROWS:
        raise file_error("行数超过 XLSX 单表 1048576 行上限（算上表头）。请改用 CSV 导出。", number)
    # An empty string is a blank cell, just as it is in an uploaded template.
    return [
        export_value(row[field], field, number, file_format)
        if field in row and row[field] != ""
        else None
        for field in columns
    ]


def write_csv(kind, rows):
    columns = file_columns(kind)
    count = 0
    with SpooledTemporaryFile(max_size=4 * 1024 * 1024, mode="w+b") as buffer:
        text = codecs.getwriter("utf-8-sig")(buffer)
        writer = csv.writer(text, lineterminator="\r\n")
        writer.writerow([LABELS[field] for field in columns])
        for count, row in enumerate(rows, 1):
            values = encode_export_row(columns, row, count + 1, "csv")
            writer.writerow(["'" + value if value is not None else None for value in values])
        text.flush()
        buffer.seek(0)
        return FileDownload(_filename(kind, "csv"), "text/csv; charset=utf-8", buffer.read(), count)


def _filename(kind, file_format):
    return table_descriptor(kind)["file_stem"] + "." + file_format


def write_xlsx(kind, rows, template):
    import openpyxl
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.comments import Comment
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    descriptor = table_descriptor(kind)
    columns = file_columns(kind)
    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet(descriptor["sheet_name"])
    notes, count = cell_notes(descriptor), 0
    try:
        ws.freeze_panes = "A2"
        headers = []
        for index, field in enumerate(columns, 1):
            cell = WriteOnlyCell(ws, value=LABELS[field])
            cell.font = Font(bold=True)
            if template:
                cell.comment = Comment(notes[index - 1], "APS")
            headers.append(cell)
            ws.column_dimensions[get_column_letter(index)].width = 44 if field in ("route_raw", "remark") else 24
        ws.append(headers)
        for count, row in enumerate(rows, 1):
            cells = [
                mark_xlsx_text_cell(WriteOnlyCell(ws, value=value), value)
                for value in encode_export_row(columns, row, count + 1, "xlsx")
            ]
            ws.append(cells)
        ws.auto_filter.ref = "A1:" + get_column_letter(len(headers)) + str(count + 1)
        add_enum_dropdowns(ws, descriptor, count, write_only=True)
        # 这一步会关掉数据表并改写它的临时 XML，说明表要在它之后再建，各写各的。
        preserve_carriage_returns(ws)
        append_instruction_sheet(wb, descriptor)
        return FileDownload(
            _filename(kind, "xlsx"),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            save_workbook_bytes(wb),
            count,
        )
    finally:
        # Pinned openpyxl 3.0.10 needs explicit sheet cleanup when export aborts.
        close_write_only_sheets(wb.worksheets)
        wb.close()
