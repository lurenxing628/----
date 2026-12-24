"""One-pass offline downloads; identifiers and formula-like text stay text."""

import codecs
import csv
from tempfile import SpooledTemporaryFile
from typing import Optional, overload

from core.models.enums import OP_TYPE_CATEGORY_LABELS
from core.models.workbench_action_values import FileDownload
from core.models.workbench_resource_file import (
    ENUM_CODES,
    ENUM_LABELS,
    MULTI_CODES,
    NULLABLE,
    NUMERIC_FIELDS,
    READONLY,
    table_descriptor,
)
from core.models.workbench_resource_status import table_status_label
from core.models.workbench_table_descriptor import cell_notes
from core.services.common.excel_instruction_sheet import (
    add_enum_dropdowns,
    append_instruction_sheet,
    close_write_only_sheets,
)
from core.services.common.excel_templates import (
    XLSX_MAX_ROWS,
    configure_export_sheet,
    filter_export_rows,
    has_invalid_xlsx_text,
    mark_xlsx_text_cell,
)
from core.shared.strict_parse import (
    is_exact_finite_number,
)

from .bounded_export_stream import save_workbook_bytes
from .file_codec import CLEAR_TOKEN, file_error, needs_clear_escape
from .file_lists import encode_code_list
from .process_file_xml import preserve_carriage_returns
from .table_cells import number_text


def check_capacity(count, fmt):
    if fmt == "xlsx" and count + 1 > XLSX_MAX_ROWS:
        raise file_error("行数超过 XLSX 能放的 1048576 行（含表头），请改用 CSV。", count + 1)


@overload
def encode_clear_or_text(value: str, *, clearable: bool) -> str: ...


@overload
def encode_clear_or_text(value: Optional[str], *, clearable: bool) -> Optional[str]: ...


def encode_clear_or_text(value: Optional[str], *, clearable: bool) -> Optional[str]:
    """统一编码 A 类可回导文件的空值与“清除”冲突族转义：
    - value is None：可清空列写 "清除"，不可清空列返回 None（空白格）；
    - value 属于“清除”冲突族（"清除"、"\\清除"……）：前置一个反斜杠；
    - 其余文本原样返回。
    """
    if value is None:
        return CLEAR_TOKEN if clearable else None
    return "\\" + value if needs_clear_escape(value) else value


def export_cell_value(value, field, row, fmt, kind):
    if field in READONLY[kind]:
        # 只读参考列组行时已写成页面同一格的写法（resource/file_projection.file_resource），导入时不读值，不做回导编码。
        return _checked_text(value, field, row, fmt) if type(value) is str else value
    if value is None:
        return CLEAR_TOKEN if field in NULLABLE else None
    if field in MULTI_CODES:
        if value == []:
            return CLEAR_TOKEN
        try:
            encoded = encode_code_list(value)
        except ValueError as exc:
            raise file_error("工种编号列表里有无效内容，没有导出。请到资料总览核对。", row, field) from exc
        return _escaped_text(encoded, field, row, fmt)
    if field in NUMERIC_FIELDS:
        if not is_exact_finite_number(value):
            raise file_error("这个格子里存的数字不合法，无法导出。请到资料总览修正后重试。", row, field)
        return value
    if type(value) is not str:
        raise file_error("这个格子里存的内容不是文字，没有导出。请到资料总览修正后重试。", row, field)
    if field in ENUM_CODES[kind]:
        value = table_status_label(kind, value) if field == "status" else ENUM_LABELS[field][value]
    return _escaped_text(value, field, row, fmt)


def _csv_text(value):
    """CSV 格：文字前加一撇防公式和自动转换；数字不加，回导和打开时照样认作数字。"""
    return "'" + value if type(value) is str else _cell_text(value)


def _cell_text(value):
    """数字写成和页面一样的最短十进制文本：openpyxl 的数字格只留 16 位有效数字，
    3.3000000000000003 回导会变成 3.3，被当成改动；CSV 也不再写成 7.0、1e-07。"""
    return number_text(value) if type(value) in (int, float) else value


def _escaped_text(value, field, row, fmt):
    """Keep literal backslashes and clear tokens reversible and validate the selected file format."""
    return _checked_text(encode_clear_or_text(value, clearable=False), field, row, fmt)


def _checked_text(value, field, row, fmt):
    if fmt == "xlsx" and has_invalid_xlsx_text(value):
        raise file_error("这个格子里有 XLSX 放不下的字符，或超过 32767 个字，请改用 CSV 导出。", row, field)
    if fmt == "csv" and "\x00" in value:
        raise file_error("这个格子里有 CSV 处理不了的空字符，无法导出。请到资料总览修正后重试。", row, field)
    return value


def write_resource_file(kind, rows, fmt, *, template=False, category=None):
    descriptor = table_descriptor(kind, category=category)
    # 下载文件名按界面上的叫法写，不用内部代号；工种还要分自制与外协。
    filename = (
        (OP_TYPE_CATEGORY_LABELS[category] if category else "")
        + descriptor["file_stem"]
        + ("导入模板" if template else "清单")
    )
    if fmt == "csv":
        return _csv(kind, rows, filename, descriptor)
    return write_template_xlsx(
        rows,
        filename,
        template,
        descriptor,
        cell_value=lambda raw, field, row_no: _cell_text(export_cell_value(raw, field, row_no, "xlsx", kind)),
        min_width=24,
    )


def _csv(kind, rows, filename, descriptor):
    columns = descriptor["columns"]
    fields = [item["key"] for item in columns]
    count = 0
    with SpooledTemporaryFile(max_size=4 * 1024 * 1024, mode="w+b") as buffer:
        text = codecs.getwriter("utf-8-sig")(buffer)
        writer = csv.writer(text, lineterminator="\r\n")
        writer.writerow([item["label"] for item in columns])
        for count, row in enumerate(rows, 1):
            writer.writerow(
                [_csv_text(export_cell_value(row[field], field, count + 1, "csv", kind)) for field in fields]
            )
        text.flush()
        buffer.seek(0)
        return FileDownload(filename + ".csv", "text/csv; charset=utf-8", buffer.read(), count)


def _headers(ws, template, descriptor):
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.comments import Comment
    from openpyxl.styles import Font

    columns = descriptor["columns"]
    cells, notes = [], cell_notes(descriptor)
    for index, item in enumerate(columns):
        cell = WriteOnlyCell(ws, value=item["label"])
        cell.font = Font(bold=True)
        if template:
            cell.comment = Comment(notes[index], "APS")
        cells.append(cell)
    return cells


def write_template_xlsx(rows, filename, template, descriptor, *, cell_value, min_width=18):
    import openpyxl
    from openpyxl.cell import WriteOnlyCell

    columns = descriptor["columns"]
    fields = [item["key"] for item in columns]
    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet(descriptor["sheet_name"])
    count = 0
    try:
        configure_export_sheet(ws, (max(min_width, len(column["label"]) * 2 + 4) for column in columns))
        ws.append(_headers(ws, template, descriptor))
        for count, row in enumerate(rows, 1):
            cells = []
            for field in fields:
                value = cell_value(row[field], field, count + 1)
                cells.append(mark_xlsx_text_cell(WriteOnlyCell(ws, value=value), value))
            ws.append(cells)
        filter_export_rows(ws, len(fields), count)
        add_enum_dropdowns(ws, descriptor, count, write_only=True)
        preserve_carriage_returns(ws)
        append_instruction_sheet(wb, descriptor)
        return FileDownload(
            filename + ".xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            save_workbook_bytes(wb),
            count,
        )
    finally:
        close_write_only_sheets(wb.worksheets)
        wb.close()
