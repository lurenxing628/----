"""Bytes-only first-sheet XLSX read through the shared cell-value source, and typed output text."""

from io import BytesIO
from typing import cast

from core.errors import ValidationError
from core.models.workbench_batch_file import (
    CODE_HEADERS,
    EFFECTIVE_READY_HEADER,
    FILE_HEADERS,
    HEADERS,
    MAX_BYTES,
    MAX_ROWS,
    READONLY_HEADERS,
    STATUS_HEADER,
    table_descriptor,
)
from core.models.workbench_table_descriptor import cell_notes, extra_sheet_notice
from core.services.common.excel_instruction_sheet import add_enum_dropdowns, append_instruction_sheet
from core.services.common.excel_templates import (
    has_invalid_xlsx_text,
    mark_xlsx_text_cell,
    preserve_xlsx_archive_carriage_returns,
)
from core.services.workbench.facts.file_headers import match_headers
from core.services.workbench.facts.file_source import FileReadMessages, code_text, has_extra_columns, source_rows

# 这里原本拿旧模板清单（excel_template_defaults）交叉校验一遍表头。那份清单 2026-09-21
# 随旧资料转换一起退役了，而表头本来就同源：表描述的列标签直接取自 HEADERS
# （core/models/workbench_batch_file.py 的 table_descriptor），用户下载到的模板由表描述现生成，
# 再比一次旧清单只是在校验一份没人再用的数据。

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
    if not isinstance(content, bytes) or not content or len(content) > MAX_BYTES:
        raise ValidationError("请选择不超过10MB的有效批次XLSX文件。", field="file")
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
            if not cell_errors and all(v is None for v in values):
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
        if key not in HEADERS:
            continue
        value = values[index] if index < len(values) else None
        if key in CODE_HEADERS and value is not None and index not in cell_errors:
            # 编号格只认出两件事：真正的空格子（别的工具存下的空文字也是空格子）记 None，不是文字或整数的格子报格错误；
            # 只填空白、首尾空白交给预检按批次号、计划号、图号各自的规则判断。
            try:
                text = code_text(value, key)
            except ValidationError as exc:
                errors.append(f"“{key}”不合法：{exc.message}")
                value = None
            else:
                value = None if text == "" else text
        parsed[key] = value
    return {"row": line, "values": parsed, "errors": errors}


def write_batch_file(rows):
    import openpyxl
    from openpyxl.comments import Comment
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.worksheet import Worksheet

    # 导出行数由导出预检在签票时按 MAX_ROWS 把关（web/routes/workbench/batch_files.py），票里的范围写成文件前不再数。
    descriptor = table_descriptor()
    notes = cell_notes(descriptor)
    workbook = openpyxl.Workbook()
    sheet = cast(Worksheet, workbook.worksheets[0])
    sheet.title = descriptor["sheet_name"]
    sheet.freeze_panes = "A2"
    headers = FILE_HEADERS
    for index, header in enumerate(headers, 1):
        cell = sheet.cell(1, index, header)
        mark_xlsx_text_cell(cell, header)
        cell.font = Font(bold=True)
        if index <= len(notes):
            cell.comment = Comment(notes[index - 1], "APS")
        sheet.column_dimensions[get_column_letter(index)].width = _COLUMN_WIDTHS.get(header, 16)
    for number, row in enumerate(rows, 2):
        for index, value in enumerate(row, 1):
            if has_invalid_xlsx_text(value):
                raise ValidationError(
                    "这段文字里有 Excel 放不了的字符，或者太长；系统没有删除或截断内容。", field="file"
                )
            cell = sheet.cell(number, index, value)
            mark_xlsx_text_cell(cell, value)
    sheet.auto_filter.ref = "A1:" + get_column_letter(len(headers)) + str(max(1, len(rows) + 1))
    add_enum_dropdowns(sheet, descriptor, len(rows), write_only=False)
    append_instruction_sheet(workbook, descriptor)
    try:
        buffer = BytesIO()
        workbook.save(buffer)
        return preserve_xlsx_archive_carriage_returns(buffer.getvalue())
    finally:
        workbook.close()
