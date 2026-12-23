"""One-pass offline downloads; identifiers and formula-like text stay text."""

import codecs
import csv
from tempfile import SpooledTemporaryFile

from core.models.enums import OP_TYPE_CATEGORY_LABELS
from core.models.workbench_action_values import FileDownload
from core.models.workbench_resource_file import (
    ENUM_CODES,
    ENUM_LABELS,
    MULTI_CODES,
    NUMERIC_FIELDS,
    READONLY,
    table_descriptor,
)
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
from .file_codec import file_error
from .file_lists import encode_code_list
from .process_file_xml import preserve_carriage_returns
from .table_cells import number_text


def check_capacity(count, fmt):
    if fmt == "xlsx" and count + 1 > XLSX_MAX_ROWS:
        raise file_error("行数超过 XLSX 能放的 1048576 行（含表头），请改用 CSV。", count + 1)


def export_cell_value(value, field, row, fmt, kind=None):
    if kind is not None and field in READONLY[kind]:
        # 只读参考列组行时已写成页面同一格的写法（resource/file_projection.file_resource），导入时不读值，不做回导编码；
        # 人员“技能已声明（只读）”在“技能工种编号”填“清除”且该列存在时参与解释（resource/file_input.ResourceFileInput._field_changed）。
        return _checked_text(value, field, row, fmt) if type(value) is str else value
    if kind == "operator" and field == "skill_codes" and value is None:
        # 未声明技能的人员导出为真正空格子（不写成 \N，也不写成“清除”），原样回导与删后重建均保持未声明。
        return None
    if value is None:
        return r"\N"
    if field in MULTI_CODES:
        try:
            value = encode_code_list(value)
        except ValueError as exc:
            raise file_error("工种编号列表里有无效内容，没有导出。请到资料总览核对。", row, field) from exc
    elif field in NUMERIC_FIELDS:
        if not is_exact_finite_number(value):
            raise file_error(
                "这个格子里存的数字不合法，没有导出，系统也没有替你改成 0。请到资料总览修正后重试。", row, field
            )
        return value
    elif type(value) is not str:
        raise file_error("这个格子里存的内容不是文字，没有导出。请到资料总览修正后重试。", row, field)
    if kind is not None and field in ENUM_CODES[kind]:
        value = ENUM_LABELS[field][value]
    return _escaped_text(value, field, row, fmt)


def export_row_values(values, row_number, fmt):
    """只读导出（正式计划、候选方案）的一行，每格按它的实际类型走 ``export_cell_value`` 同一套回导编码：数按数值列
    （``default_days``）校验、仍是数（XLSX 数值格，CSV 写最短十进制）；文字按文字列校验，开头的反斜杠转义一次；
    空写 ``\\N``。CSV 里文字一律加一撇。"""
    cells = [
        export_cell_value(value, "default_days" if type(value) in (int, float) else "text", row_number, fmt)
        for value in values
    ]
    return [_csv_text(cell) for cell in cells] if fmt == "csv" else cells


def _csv_text(value):
    """CSV 格：文字前加一撇防公式和自动转换；数字不加，回导和打开时照样认作数字。"""
    return "'" + value if type(value) is str else _cell_text(value)


def _cell_text(value):
    """数字写成和页面一样的最短十进制文本：openpyxl 的数字格只留 16 位有效数字，
    3.3000000000000003 回导会变成 3.3，被当成改动；CSV 也不再写成 7.0、1e-07。"""
    return number_text(value) if type(value) in (int, float) else value


def _escaped_text(value, field, row, fmt):
    """Keep literal backslashes reversible and validate the selected file format."""
    if value.startswith("\\"):
        value = "\\" + value
    return _checked_text(value, field, row, fmt)


def _checked_text(value, field, row, fmt):
    if fmt == "xlsx" and has_invalid_xlsx_text(value):
        raise file_error(
            "这个格子里有 XLSX 放不下的字符，或者超过 32767 个字，没有导出，内容也没有被截断。请改用 CSV。", row, field
        )
    if fmt == "csv" and "\x00" in value:
        raise file_error(
            "这个格子里有 CSV 处理不了的空字符，没有导出，原内容也没有被删。请到资料总览修正后重试。", row, field
        )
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
