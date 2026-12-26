"""Bytes-only first-sheet XLSX read through the shared cell-value source, and typed output text."""

from core.errors import ValidationError
from core.models.workbench_batch_file import (
    CLEARABLE_HEADERS,
    CODE_HEADERS,
    EFFECTIVE_READY_HEADER,
    FILE_HEADERS,
    HEADERS,
    MAX_ROWS,
    READONLY_HEADERS,
    STATUS_HEADER,
    table_descriptor,
)
from core.models.workbench_table_descriptor import cell_notes, extra_sheet_notice
from core.services.common.excel_instruction_sheet import (
    add_enum_dropdowns,
    append_instruction_sheet,
    close_write_only_sheets,
)
from core.services.common.excel_templates import (
    configure_export_sheet,
    filter_export_rows,
    has_invalid_xlsx_text,
    mark_xlsx_text_cell,
)
from core.services.workbench.facts.bounded_export_stream import save_workbook_bytes
from core.services.workbench.facts.file_codec import decode_clear_or_text
from core.services.workbench.facts.file_headers import match_headers
from core.services.workbench.facts.file_source import FileReadMessages, code_text, has_extra_columns, source_rows
from core.services.workbench.facts.process_file_xml import preserve_carriage_returns

# 列宽按列名：编号类三列放宽，备注最宽，其余一样宽。
_COLUMN_WIDTHS = {"批次号": 22, "计划号": 22, "图号": 22, "备注": 36}

_READ_MESSAGES = FileReadMessages(
    csv_encoding="",
    csv_format="",
    xlsx_empty="Excel没有数据工作表。",
    xlsx_read="XLSX文件读取失败，请核对文件格式。",
    xlsx_error="不能导入显示为错误值的单元格，请提供实际值。",
)


#: 批次的值按中文列名取（``values["批次号"]``），表头认出来的“字段”就是模板列名本身；只读参考列认得、不导入。
_HEADER_NAMES = {header: header for header in FILE_HEADERS}


def _file_error(message, row=1, field="file"):
    return ValidationError(message, field=field, details={"row": row})


def read_batch_file(content):
    if not content:
        raise ValidationError("请选择有效的批次XLSX文件。", field="file")
    state = {"sheets": 1}
    source = source_rows(content, "xlsx", state, error=_file_error, messages=_READ_MESSAGES)
    try:
        header = next(source, None)
        if header is None or header[2]:
            raise _file_error("文件第一行不是表头，没有导入。请照模板补上表头行。", field="headers")
        headers = match_headers(header[1], _HEADER_NAMES, {"批次号": "批次号"}, error=_file_error)
        reference_columns = [col for col in headers if col in READONLY_HEADERS]
        rows = []
        for line, values, cell_errors in source:
            if not cell_errors and all(v is None or v == "" for v in values):
                continue
            if len(rows) == MAX_ROWS:
                raise ValidationError("一次最多导入 5000 行，请拆成多个文件分批上传。", field="file")
            rows.append(_read_data_row(line, values, cell_errors, headers))
        # 多表提示与其余 11 张表同一句话，见 core/models/workbench_table_descriptor.py。
        warnings = extra_sheet_notice(state["sheets"])
        if STATUS_HEADER in reference_columns:
            warnings.append(
                {
                    "code": "reference_column_ignored",
                    "message": "文件中的“状态”仅供参考，不导入；批次状态按报工记录计算，新批次从未开工开始。",
                }
            )
        if EFFECTIVE_READY_HEADER in reference_columns:
            warnings.append(
                {
                    "code": "reference_column_ignored",
                    "message": "文件中的“当前有效齐套（只读）”仅供参考，不导入；“维护齐套标记”保留原维护值，不会被有效齐套覆盖。",
                }
            )
        return rows, warnings
    finally:
        source.close()


def _read_data_row(line, values, cell_errors, headers):
    errors = []
    for index in sorted(cell_errors):
        if index < len(headers) and headers[index] in HEADERS:
            raw_message = cell_errors[index]
            message = (
                raw_message if raw_message == _READ_MESSAGES.xlsx_error else f"“{headers[index]}”不合法：{raw_message}"
            )
            if message not in errors:
                errors.append(message)
    if has_extra_columns(values, cell_errors, len(headers)):
        errors.append("数据行里有表头之外的多余列。")
    parsed = {}
    for index, key in enumerate(headers):
        if key not in HEADERS or index in cell_errors:
            continue
        value = values[index] if index < len(values) else None
        if value is None or value == "":
            continue
        if key in CODE_HEADERS:
            try:
                value = code_text(value, key)
            except ValidationError as exc:
                errors.append(f"“{key}”不合法：{exc.message}")
                continue
        if type(value) is str:
            try:
                value = decode_clear_or_text(
                    value,
                    key,
                    "xlsx",
                    label=key,
                    clearable=key in CLEARABLE_HEADERS,
                    reject_whitespace=True,
                )
            except ValidationError as exc:
                errors.append(f"“{key}”：{exc.message}")
                continue
        # 省略键表示真空格（更新保原值、新建走默认）；键存在且值为 None 唯一表示可清空列填了“清除”。
        parsed[key] = value
    return {"row": line, "values": parsed, "errors": errors}


def write_batch_file(rows):
    import openpyxl
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.comments import Comment
    from openpyxl.styles import Font

    # 导出行数由导出预检在签票时按 MAX_ROWS 把关（web/routes/workbench/batch_files.py），票里的范围写成文件前不再数。
    descriptor = table_descriptor()
    notes = cell_notes(descriptor)
    workbook = openpyxl.Workbook(write_only=True)
    sheet = workbook.create_sheet(descriptor["sheet_name"])
    count = 0
    try:
        configure_export_sheet(sheet, (_COLUMN_WIDTHS.get(header, 16) for header in FILE_HEADERS))
        bold = Font(bold=True)
        header_cells = []
        for index, header in enumerate(FILE_HEADERS):
            cell = mark_xlsx_text_cell(WriteOnlyCell(sheet, value=header), header)
            cell.font = bold
            cell.comment = Comment(notes[index], "APS")
            header_cells.append(cell)
        sheet.append(header_cells)
        for row in rows:
            count += 1
            row_cells = []
            for value in row:
                if has_invalid_xlsx_text(value):
                    raise ValidationError(
                        "这段文字里有 Excel 放不了的字符，或者太长；系统没有删除或截断内容。", field="file"
                    )
                row_cells.append(mark_xlsx_text_cell(WriteOnlyCell(sheet, value=value), value))
            sheet.append(row_cells)
        filter_export_rows(sheet, len(FILE_HEADERS), count)
        add_enum_dropdowns(sheet, descriptor, count)
        preserve_carriage_returns(sheet)
        append_instruction_sheet(workbook, descriptor)
        return save_workbook_bytes(workbook)
    finally:
        close_write_only_sheets(workbook.worksheets)
        workbook.close()
