"""Physical CSV/XLSX rows; schema, limits and value policies stay in the codecs.

CSV is read as UTF-8 (optional BOM), or strictly as GB18030 when it is not
valid UTF-8; row numbers identify the first physical line, including quoted
multiline records. XLSX reads the first sheet without trusting cached dimensions. Formula
cells read as the results Excel saved; error values and formulas without a saved
result stay visible to each domain as cell errors at their physical coordinates.
Closing the generator releases the workbook even when a caller rejects the header
or stops at its row limit.
"""

import csv
import posixpath
from dataclasses import dataclass
from datetime import date, datetime, time
from io import BytesIO, StringIO
from typing import Any, Optional, Set, Tuple
from xml.etree import ElementTree
from zipfile import ZipFile

from core.errors import ValidationError
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_table_descriptor import DEFAULT_IMPORT_BYTE_LIMIT
from core.services.common.excel_cell_values import (
    ExcelCellDecodeError,
    cell_number_format,
    cell_value,
    code_cell_text,
    is_error_value,
    open_readonly_xlsx_workbook,
    xlsx_read_errors,
)
from core.services.workbench.facts.process_file_xml import check_sheet_order, uncached_formula_cells

XLSX_EXPANDED_BYTE_LIMIT = 64 * 1024 * 1024
_WORKBOOK_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
_MAIN_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_SHEET_REL_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
_PACKAGE_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship"
csv.field_size_limit(max(csv.field_size_limit(), DEFAULT_IMPORT_BYTE_LIMIT))


@dataclass(frozen=True)
class FileReadMessages:
    csv_encoding: str
    csv_format: str
    xlsx_empty: str
    xlsx_read: str
    xlsx_error: str


_CSV_ERROR = "这个 CSV 的文字编码认不出来，或者引号不成对。请用 Excel 另存为 CSV 后重新上传。"
DEFAULT_READ_MESSAGES = FileReadMessages(
    csv_encoding=_CSV_ERROR,
    csv_format=_CSV_ERROR,
    xlsx_empty="这个 XLSX 里没有工作表，没有导入。请确认文件完整后重新上传。",
    xlsx_read="这个 XLSX 打不开，没有导入。请确认文件完整后重新上传。",
    xlsx_error="这个格子显示为错误值，没有导入。请改成实际的值后重新上传。",
)
#: 公式格读 Excel 保存的计算结果；没保存结果的（别的工具写的公式、没算过就存的文件）走同一个格级错误通道。
UNCACHED_FORMULA_MESSAGE = "这个公式格没有保存计算结果，请用 Excel 打开保存后重新上传，或改成纯数值。"
#: 编号格转文字失败时各表共用的一句（``code_cell_text``）。
CODE_CELL_MESSAGE = "编号请填文字或整数。"


def code_text(value, field):
    """编号格的文字（``code_cell_text``）；转不成文字时按这一列的格错误拒收，提示各表同一句。"""
    try:
        return code_cell_text(value)
    except ExcelCellDecodeError as exc:
        raise ValidationError(CODE_CELL_MESSAGE, field=field) from exc


def cell_filled(values, errors, index: int) -> bool:
    """这一格是否实际填过内容：有非空值，或这一格坐标上有格级错误（错误值、没保存结果的公式、超界/非法日期时间）。"""
    return index in errors or (index < len(values) and values[index] is not None and values[index] != "")


def has_extra_columns(values, errors, header_count: int) -> bool:
    """数据行在表头范围之外是否还有非空单元格或格级错误（错误值、没保存结果的公式、超界/非法日期时间）。"""
    return any(v is not None and v != "" for v in values[header_count:]) or any(
        index >= header_count for index in errors
    )


def _cell_decode_message(exc: ExcelCellDecodeError) -> str:
    if exc.reason == "weekday_or_era":
        return "这个格子只显示星期或纪元，没有导入。请改成完整的日期或时刻格式后重新上传。"
    if exc.reason == "invalid_serial_date":
        return f"日期格式单元格的值“{exc.raw_value}”不是有效日期，请核对单元格格式与内容。"
    return f"日期或时间格式单元格的值“{exc.raw_value}”超出有效范围，请核对单元格格式与内容。"


def source_rows(content, fmt, state, *, error, messages=DEFAULT_READ_MESSAGES):
    if fmt == "csv":
        yield from _csv_rows(content, error, messages)
    else:
        yield from _xlsx_rows(content, state, error, messages)


def _csv_text(content):
    """先按 UTF-8（可带 BOM）读；读不出再严格按 GB18030 读（中文版 Excel 另存的普通 CSV）。两种都读不出照旧抛
    UnicodeDecodeError，不忽略、不替换任何字节。"""
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return content.decode("gb18030")


def _csv_rows(content, error, messages):
    reader = None
    try:
        reader = csv.reader(StringIO(_csv_text(content), newline=""), strict=True)
        while True:
            number = reader.line_num + 1
            row = next(reader, None)
            if row is None:
                return
            # Python 3.8's CSV reader rejects NUL; newer host Pythons accept it.
            # Keep identical file admission on the host and the Win7 runtime.
            if any("\x00" in value for value in row):
                raise csv.Error("line contains NUL")
            yield number, row, {}
    except UnicodeDecodeError as exc:
        raise error(messages.csv_encoding) from exc
    except csv.Error as exc:
        raise error(messages.csv_format, reader.line_num if reader is not None else 1) from exc


def _first_worksheet(archive, workbook_part) -> Optional[Tuple[str, str]]:
    """导入读的那张表：按 workbook.xml 顺序结合 .rels 关系类型选第一张 /worksheet（跳过 /chartsheet 等），
    一次交出 ``(sheet_name, xml_part_path)``；没有工作表时是 None。"""
    folder, name = posixpath.split(workbook_part)
    sheets = ElementTree.fromstring(archive.read(workbook_part)).findall(_MAIN_NS + "sheets/" + _MAIN_NS + "sheet")
    if not sheets:
        return None
    relations = ElementTree.fromstring(archive.read(posixpath.join(folder, "_rels", name + ".rels")))
    rel_by_id = {rel.attrib["Id"]: rel for rel in relations.iter(_PACKAGE_REL)}
    for sheet in sheets:
        rel = rel_by_id.get(sheet.attrib[_SHEET_REL_ID])
        if rel is None or not rel.attrib.get("Type", "").endswith("/worksheet"):
            continue
        target = rel.attrib["Target"]
        part = posixpath.normpath(target[1:] if target.startswith("/") else posixpath.join(folder, target))
        return sheet.attrib["name"], part
    return None


def _check_xlsx_package(content, error) -> Tuple[Optional[str], Set[Tuple[int, int]]]:
    """包结构检查；返回导入的第一张工作表名称与其中没保存计算结果的公式格坐标 {(行号, 从 0 起的列序)}。"""
    with ZipFile(BytesIO(content)) as archive:
        entries = archive.infolist()
        if len({item.filename for item in entries}) != len(entries):
            raise error("这个 XLSX 内部有重复内容，认不出原始数据。请用 Excel 另存一份后重新上传。")
        if sum(item.file_size for item in entries) > XLSX_EXPANDED_BYTE_LIMIT:
            raise error("XLSX 展开后超过 64 MB 上限。请拆分文件后重新上传。")
        if any(item.flag_bits & 1 for item in entries):
            raise error("加了密码的 XLSX 读不了。请去掉密码后重新上传。")
        if archive.testzip() is not None:
            raise error("这个 XLSX 的完整性检查没通过，文件可能已损坏。请用 Excel 另存一份后重新上传。")
        types = ElementTree.fromstring(archive.read("[Content_Types].xml"))
        workbooks = [
            item
            for item in types
            if "spreadsheetml" in item.attrib.get("ContentType", "")
            and "main+xml" in item.attrib.get("ContentType", "")
            or "macroEnabled.main+xml" in item.attrib.get("ContentType", "")
        ]
        if [item.attrib.get("ContentType", "") for item in workbooks] != [_WORKBOOK_TYPE]:
            raise error(
                "这个文件不是标准 XLSX 工作簿，只改扩展名或带宏的模板都不行。请用 Excel 另存为 xlsx 后重新上传。"
            )
        first_sheet = _first_worksheet(archive, workbooks[0].attrib["PartName"].lstrip("/"))
        sheet_name, data_part = first_sheet if first_sheet is not None else (None, None)
        uncached: Set[Tuple[int, int]] = set()
        scanned_data_part = False
        for item in types:
            if item.attrib.get("ContentType", "").endswith("spreadsheetml.worksheet+xml"):
                part = posixpath.normpath(item.attrib["PartName"].lstrip("/"))
                with archive.open(part) as stream:
                    if part == data_part:
                        uncached = uncached_formula_cells(stream, error=error)
                        scanned_data_part = True
                    else:
                        check_sheet_order(stream, error=error)
        if data_part is not None and not scanned_data_part:
            with archive.open(data_part) as stream:
                uncached = uncached_formula_cells(stream, error=error)
        return sheet_name, uncached


def _read_raw_cell(cell: Any) -> Tuple[bool, Any, Any]:
    """在 openpyxl 读取边界内提取原始值与生效数字格式，把惰性样式表的损坏隔离在文件读取层。"""
    if is_error_value(cell):
        return True, cell.value, None
    raw_value = cell.value
    if isinstance(raw_value, (datetime, date, time)) or type(raw_value) in (int, float):
        return False, raw_value, cell_number_format(cell)
    return False, raw_value, None


def _xlsx_rows(content, state, error, messages):
    read_errors = xlsx_read_errors()
    wb: Any = None
    try:
        try:
            sheet_name, uncached = _check_xlsx_package(content, error)
            if sheet_name is None:
                raise error(messages.xlsx_empty)
            wb = open_readonly_xlsx_workbook(content)
            if not wb.worksheets or sheet_name not in wb.sheetnames:
                raise error(messages.xlsx_empty)
            # Templates include an instruction sheet; import only their first worksheet.
            state["sheets"] = len(wb.worksheets)
            ws = wb[sheet_name]
            ws.reset_dimensions()
            epoch = wb.epoch
            row_iter = ws.iter_rows()
        except (ValidationError, WorkbenchCommandRejected):
            raise
        except read_errors as exc:
            raise error(messages.xlsx_read) from exc

        number = 0
        while True:
            try:
                cells = next(row_iter, None)
                if cells is None:
                    return
                raw_cells = [_read_raw_cell(cell) for cell in cells]
            except read_errors as exc:
                raise error(messages.xlsx_read) from exc
            number += 1
            errors = {}
            values = []
            for index, (is_error, raw_value, number_format) in enumerate(raw_cells):
                if (number, index) in uncached:
                    errors[index] = UNCACHED_FORMULA_MESSAGE
                    values.append(None)
                elif is_error:
                    errors[index] = messages.xlsx_error
                    values.append(raw_value)
                else:
                    try:
                        values.append(cell_value(raw_value, number_format, epoch=epoch))
                    except ExcelCellDecodeError as exc:
                        errors[index] = _cell_decode_message(exc)
                        values.append(None)
            yield number, values, errors
    finally:
        if wb is not None:
            wb.close()
