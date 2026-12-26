"""Strict explicit-task XLSX contract derived from HEADERS."""

import math
import re
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from itertools import islice
from typing import Dict, NoReturn

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_field_report_file import (
    EXPORT_FIELDS,
    EXPORT_HEADERS,
    FIELDS,
    HEADERS,
    READONLY_FIELDS,
    ROW_LIMIT,
    table_descriptor,
)
from core.services.common.excel_cell_values import (
    ExcelCellDecodeError,
    cell_number_format,
    code_cell_text,
    excel_serial_second_tolerance,
    is_error_value,
    is_invalid_excel_date_serial,
    open_readonly_xlsx_workbook,
    serial_datetime_kind,
    xlsx_read_errors,
)
from core.services.common.excel_instruction_sheet import append_instruction_sheet, close_write_only_sheets
from core.services.common.excel_templates import (
    XLSX_MAX_CELL_CHARS,
    configure_export_sheet,
    filter_export_rows,
    has_invalid_xlsx_text,
    mark_xlsx_text_cell,
)
from core.services.workbench.facts.bounded_export_stream import save_workbook_bytes
from core.services.workbench.facts.file_headers import match_headers
from core.services.workbench.facts.file_source import CODE_CELL_MESSAGE, UNCACHED_FORMULA_MESSAGE
from core.services.workbench.facts.process_file_xml import preserve_carriage_returns
from core.services.workbench.facts.table_cells import number_text
from core.shared.stored_dates import stored_local_iso_datetime
from core.shared.strict_parse import ILLEGAL_XML_CHARS_RE, decimal_integral_span, scaled_decimal

from .field_report_files_xml import check_package

MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_NUMBER_FIELDS = ("completed_quantity", "effective_processing_hours")
# 编号列：数字格按编号原语转成文字（Excel 常把纯数字批号、单号、设备人员编号存成数字），之后只见到文字。
_CODE_FIELDS = ("report_no", "batch_id", "machine_label", "operator_label")


def reject(message: str) -> NoReturn:
    raise WorkbenchCommandRejected("invalid_input", message, 422)


_TIME_FORMAT_MESSAGE = "实际时间请按 2026-09-13 08:30 这样填，需要时可以带秒，例如 08:30:15。"
_DATE_ONLY_MESSAGE = "实际时间不能只有日期，请填写时分。"
_INVALID_SERIAL_MESSAGE = "Excel 里的日期时间填得不对。"


def _require_datetime_display(number_format, numeric_value):
    """格子按实际生效的那段格式要同时显示年月日和时分：只显示日期的读出来是午夜零点，不能当成填了 00:00。"""
    kind = serial_datetime_kind(number_format, numeric_value)
    if kind == "date":
        reject(_DATE_ONLY_MESSAGE)
    if kind != "datetime":
        reject(_TIME_FORMAT_MESSAGE)


def _serial_timestamp(raw_cell, number_format, epoch, parsed_times: Dict[str, datetime]):
    """数字格存的是 Excel 序列值，直接按原始十进制换算到秒。

    openpyxl 的 from_excel 换算先舍入到毫秒，23:59:59.9996 会进位成次日零点，所以按 XML 原文和工作簿的纪元自己换算。
    """
    from openpyxl.utils.datetime import WINDOWS_EPOCH

    _require_datetime_display(number_format, float(raw_cell))
    if raw_cell < 1 or raw_cell >= 4000000:
        reject(_INVALID_SERIAL_MESSAGE)
    day_part = int(raw_cell)
    # 1900 纪元沿用 Excel 把 1900 年当闰年的旧错：序列 60（含 60.9999999998）是无效的 1900-02-29，舍入前直接拒绝。
    if epoch == WINDOWS_EPOCH and day_part == 60:
        reject(_INVALID_SERIAL_MESSAGE)
    exact_seconds = (raw_cell - day_part) * 86400
    nearest_second = int(exact_seconds.to_integral_value(rounding=ROUND_HALF_UP))
    # 按 IEEE-754 双精度与 openpyxl %.16g 写出误差动态定界：整秒放行，超出容差或接近次日零点的小数秒一律拒收。
    if nearest_second >= 86400 or abs(exact_seconds - nearest_second) > excel_serial_second_tolerance(float(raw_cell)):
        reject("实际时间最多填到秒，例如 2026-09-13 08:30 或 2026-09-13 08:30:15。")
    if epoch == WINDOWS_EPOCH and day_part < 60:
        day_part += 1
    try:
        converted = epoch + timedelta(days=day_part, seconds=nearest_second)
    except OverflowError:
        reject(_INVALID_SERIAL_MESSAGE)
    iso_text = converted.isoformat(timespec="seconds")
    parsed_times[iso_text] = converted
    return iso_text


def _local_timestamp(text, pattern, *, allow_space):
    """按原文认工厂本地时间（年月日加时分，可带秒），不带时区。"""
    if not re.fullmatch(pattern, text, re.ASCII):
        reject(_TIME_FORMAT_MESSAGE)
    parsed = stored_local_iso_datetime(text, allow_space=allow_space, allow_minutes_only=True)
    if parsed is None:
        reject("实际时间不是有效的日期时间。")
    return parsed


class _CorruptXlsxError(Exception):
    """openpyxl 读取物理单元格或样式表失败，必须作为整文件 422 拒绝而非单行格级错误。"""


def _timestamp(value, cell, raw_cell, epoch, read_errors, parsed_times: Dict[str, datetime]):
    # 和页面报工（factory_time）一样认到秒：页面新增报工默认填带秒的当前时间，导出和分次报工模板
    # 都会原样带出秒，回导不能因此整份被拒。比秒更细的写法页面也不收，这里同样拒绝。
    if isinstance(raw_cell, Decimal):
        return _serial_timestamp(raw_cell, _read_cell_number_format(cell, read_errors), epoch, parsed_times)
    if type(raw_cell) is str:
        # <c t="d"> 原生日期时间格按原文核对：工厂本地时间不带时区，带 Z、+08:00、小数秒或时长的都不收。
        text = raw_cell.strip()
        if re.fullmatch(r"\d{4}-\d\d-\d\d", text, re.ASCII):
            reject(_DATE_ONLY_MESSAGE)
        parsed = _local_timestamp(text, r"\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d)?", allow_space=False)
        from openpyxl.utils.datetime import to_excel

        serial = to_excel(parsed, epoch)
        if is_invalid_excel_date_serial(serial, epoch):
            reject(_INVALID_SERIAL_MESSAGE)
        number_format = _read_cell_number_format(cell, read_errors)
        if number_format and number_format.strip().lower() not in ("general", "@"):
            # 显式设了样式的原生格，Excel 按样式显示：设成 yyyy-mm-dd 的格子看不到时分，和数字格一样拒绝。
            _require_datetime_display(number_format, serial)
        iso_text = parsed.isoformat(timespec="seconds")
        parsed_times[iso_text] = parsed
        return iso_text
    if type(value) is not str:
        reject(_TIME_FORMAT_MESSAGE)
    parsed = _local_timestamp(value.strip(), r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d(?::\d\d)?", allow_space=True)
    iso_text = parsed.isoformat(timespec="seconds")
    parsed_times[iso_text] = parsed
    return iso_text


def _corrupt_xlsx(exc: BaseException) -> NoReturn:
    raise WorkbenchCommandRejected("invalid_input", "这个 XLSX 文件读不开，请确认文件没有损坏。", 422) from exc


def _read_cell_raw(cell, read_errors):
    """只把 openpyxl 格子的公式/错误标记与原始值读取包在 read_errors 内，不触碰样式表。"""
    try:
        return is_error_value(cell), cell.value
    except read_errors as exc:
        raise _CorruptXlsxError() from exc


def _read_cell_number_format(cell, read_errors):
    """按需读取 openpyxl 格子的生效数字格式，仅在数值/原生日期格确实需要样式判定时调用。"""
    try:
        return cell_number_format(cell)
    except read_errors as exc:
        raise _CorruptXlsxError() from exc


def _value(cell, field, raw_cell, epoch, read_errors, parsed_times: Dict[str, datetime]):
    """公式格读 Excel 保存的计算结果，和直接填的值走同一套核对；没保存结果的公式格已在读格前按坐标报错。"""
    is_error, raw_value = _read_cell_raw(cell, read_errors)
    if is_error or type(raw_value) is bool:
        reject("这一格不能是 Excel 的错误值或「是/否」，请直接填实际值。")
    if raw_value is None or (type(raw_value) is str and not raw_value.strip()):
        return None if field in FIELDS[3:7] else ""
    if field in _NUMBER_FIELDS:
        return _numeric(raw_value, cell, field, raw_cell, read_errors)
    if field in ("actual_start", "actual_end"):
        return _timestamp(raw_value, cell, raw_cell, epoch, read_errors, parsed_times)
    if field in _CODE_FIELDS:
        if (
            isinstance(raw_cell, Decimal)
            and serial_datetime_kind(_read_cell_number_format(cell, read_errors), float(raw_cell)) != "other"
        ):
            reject(CODE_CELL_MESSAGE)
        try:
            raw_value = code_cell_text(raw_value)
        except ExcelCellDecodeError:
            reject(CODE_CELL_MESSAGE)
    elif type(raw_value) is not str:
        reject("这一格要填文字，不能填数字或日期。")
    if len(raw_value) > XLSX_MAX_CELL_CHARS:
        reject("这一格的文字超过了 Excel 单元格能放的长度。")
    if ILLEGAL_XML_CHARS_RE.search(raw_value) is not None:
        reject("这一格含有 Excel 不支持的隐藏字符，请改掉后重新导入。")
    return raw_value.strip() if field == "operation_scope" else raw_value


def _exact_decimal_quantity(decimal: Decimal, *, scale10: int = 0) -> int:
    if decimal.is_zero():
        return 0
    if decimal.is_signed():
        reject("数量和工时要填 0 或大于 0 的有效数字。")
    span = decimal_integral_span(decimal, scale10=scale10)
    if span is None or span > 16:
        reject("本次完成数量要填 0 或正整数。")
    integer = int(scaled_decimal(decimal, scale10))
    if integer > (1 << 53) - 1:
        reject("本次完成数量要填 0 或正整数。")
    return integer


def _numeric(raw_value, cell, field, raw_cell, read_errors):
    if isinstance(raw_cell, Decimal):
        # 数字格按实际生效的那段格式认：显示成日期、时刻或累计时长的不是数量工时（openpyxl 只看第一段格式，
        # [=0]"-";yyyy-mm-dd hh:mm 填的日期读出来是一个大数）；[=0]yyyy-mm-dd;0.00 填的 2 显示的就是数字 2。
        number_format = _read_cell_number_format(cell, read_errors)
        numeric_value = float(raw_cell)
        kind = serial_datetime_kind(number_format, numeric_value)
        if kind not in ("other", "percent"):
            reject("数量和工时要填 0 或大于 0 的数字。")
        scale10 = 2 if kind == "percent" else 0
        if field == "completed_quantity":
            return _exact_decimal_quantity(raw_cell, scale10=scale10)
        if raw_cell.is_zero():
            return 0.0
        if raw_cell.is_signed():
            reject("数量和工时要填 0 或大于 0 的有效数字。")
        number = round(float(scaled_decimal(raw_cell, scale10)), 10) if scale10 else numeric_value
        if not math.isfinite(number) or number <= 0:
            reject("数量和工时要填 0 或大于 0 的有效数字。")
        return number
    if type(raw_value) is not str or not re.fullmatch(r"\d+(?:\.\d+)?", raw_value.strip()):
        reject("数量和工时要填 0 或大于 0 的数字。")
    decimal = Decimal(raw_value.strip())
    if field == "completed_quantity":
        return _exact_decimal_quantity(decimal)
    if decimal.is_zero():
        return 0.0
    number = float(decimal)
    if not math.isfinite(number) or number <= 0:
        reject("数量和工时要填 0 或大于 0 的有效数字。")
    return number


def _header_error(message, _row, _field):
    return WorkbenchCommandRejected("invalid_input", message, 422)


def _column_fields(header_values):
    """第一行每一列的字段（``match_headers``）：原 14 列都要有，末尾 2 个只读参考列可带可省，列的先后不限。"""
    names: Dict[str, str] = dict(zip(EXPORT_HEADERS, EXPORT_FIELDS))
    return match_headers(header_values, names, dict(zip(FIELDS, HEADERS)), error=_header_error)


def _read_header_values(cells, uncached_cols, read_errors):
    """先消费表头行的格级错误（无缓存公式、Excel 错误值），再交给共同表头匹配器处理空尾与列名识别。"""
    values = []
    for index, cell in enumerate(cells):
        if index in uncached_cols:
            reject(f"表头第 {index + 1} 列：{UNCACHED_FORMULA_MESSAGE}")
        is_error, raw_value = _read_cell_raw(cell, read_errors)
        if is_error:
            reject(f"表头第 {index + 1} 列是 Excel 错误值，没有导入。请照模板里的列名填写。")
        values.append(raw_value)
    return values


def _has_extra_column_content(cells, header_count, uncached_cols, read_errors) -> bool:
    """表头之外的尾列是否填了实际内容或存在格级错误（纯格式空格放行）。"""
    if any(col >= header_count for col in uncached_cols):
        return True
    for cell in islice(cells, header_count, None):
        is_error, raw_value = _read_cell_raw(cell, read_errors)
        if is_error:
            return True
        if raw_value is not None and not (type(raw_value) is str and not raw_value.strip()):
            return True
    return False


def _decode_row(cells, number, fields, raw_cells, uncached_cols, epoch, read_errors, parsed_times: Dict[str, datetime]):
    """一行的各项取值、格错误与是否实际有内容或格错：读不出的格不给取值，问题记在 ``errors``；没写到的列取值为 None。"""
    row = {"row": number, "values": {}, "errors": []}
    for index, field in enumerate(fields):
        if field in READONLY_FIELDS:
            continue
        if index in uncached_cols:
            row["errors"].append({"row": number, "field": field, "message": UNCACHED_FORMULA_MESSAGE})
            continue
        if index >= len(cells):
            row["values"][field] = None
            continue
        try:
            row["values"][field] = _value(
                cells[index], field, raw_cells.get((number, index)), epoch, read_errors, parsed_times
            )
        except WorkbenchCommandRejected as exc:
            row["errors"].append({"row": number, "field": field, "message": str(exc)})
    if _has_extra_column_content(cells, len(fields), uncached_cols, read_errors):
        row["errors"].append(
            {"row": number, "field": "columns", "message": "这一行有表头之外的多余列，没有导入。请删掉多余的列。"}
        )
    has_content = bool(row["errors"]) or any(value not in (None, "") for value in row["values"].values())
    return row, has_content


def decode_reports(content, *, parsed_times: Dict[str, datetime]):
    if not content:
        reject("请选择有效的 XLSX 文件。")
    raw_cells, uncached_by_row, last_payload_row = check_package(content)
    read_errors = xlsx_read_errors()
    try:
        book = open_readonly_xlsx_workbook(content)
    except read_errors as exc:
        _corrupt_xlsx(exc)
    try:
        try:
            sheet = book.worksheets[0]
            # Do not trust a forged/undersized dimension to truncate physical rows.
            sheet.reset_dimensions()
            epoch = book.epoch
            source = sheet.iter_rows(max_row=last_payload_row)
            header_cells = next(source, ())
        except read_errors as exc:
            _corrupt_xlsx(exc)
        try:
            header_values = _read_header_values(header_cells, uncached_by_row.get(1, ()), read_errors)
        except _CorruptXlsxError as exc:
            _corrupt_xlsx(exc.__cause__ or exc)
        fields = _column_fields(header_values)
        rows = []
        last_content_len = 0
        number = 2
        while True:
            try:
                cells = next(source)
            except StopIteration:
                break
            except read_errors as exc:
                _corrupt_xlsx(exc)
            try:
                row, has_content = _decode_row(
                    cells, number, fields, raw_cells, uncached_by_row.get(number, ()), epoch, read_errors, parsed_times
                )
            except _CorruptXlsxError as exc:
                _corrupt_xlsx(exc.__cause__ or exc)
            if has_content:
                if number > ROW_LIMIT + 1:
                    reject(f"最多允许 {ROW_LIMIT} 行，且原始行号不能重复或倒序。")
                rows.append(row)
                last_content_len = len(rows)
            elif number <= ROW_LIMIT + 1:
                rows.append(row)
            number += 1
        del rows[last_content_len:]
        return rows
    finally:
        book.close()


def _check_export_cell(value):
    if has_invalid_xlsx_text(value):
        reject("导出内容含有 Excel 不支持的隐藏字符，或超过单元格 32767 字上限，没有导出。")
    return value


def _export_value(value, field):
    """数量和工时写成最短十进制文本，与工艺文件同一做法：openpyxl 的数字格只留 16 位有效数字，
    1.6666666666666667 回导会变成 1.666666666666667，被当成改过的报工整份拒掉。"""
    if field in _NUMBER_FIELDS and type(value) in (int, float):
        return number_text(value)
    return _check_export_cell(value)


def _write_styled_sheet(book, title, header_values, body_rows, *, is_report: bool, styles):
    from openpyxl.cell import WriteOnlyCell

    header_font, header_fill, body_alignment = styles
    ws = book.create_sheet(title)
    widths = [48 if is_report and idx == 10 else (26 if is_report else 32) for idx in range(1, len(header_values) + 1)]
    configure_export_sheet(ws, widths)
    header_cells = []
    for value in header_values:
        cell = mark_xlsx_text_cell(WriteOnlyCell(ws, value=value), value)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = body_alignment
        header_cells.append(cell)
    ws.append(header_cells)
    data_count = 0
    for row in body_rows:
        data_count += 1
        cells = []
        for value in row:
            cell = mark_xlsx_text_cell(WriteOnlyCell(ws, value=value), value)
            cell.alignment = body_alignment
            cells.append(cell)
        ws.append(cells)
    filter_export_rows(ws, len(header_values), data_count)
    preserve_carriage_returns(ws)


def encode_reports(rows, *, summaries, metadata):
    import openpyxl
    from openpyxl.styles import Alignment, Color, Font, PatternFill

    styles = (
        Font(bold=True, color="FFFFFF"),
        PatternFill("solid", fgColor=Color(rgb="38625A")),
        Alignment(vertical="top", wrap_text=True),
    )
    book = openpyxl.Workbook(write_only=True)
    try:
        _write_styled_sheet(
            book,
            "报工记录",
            EXPORT_HEADERS,
            ([_export_value(row[field], field) for field in EXPORT_FIELDS] for row in rows),
            is_report=True,
            styles=styles,
        )
        # 模板和导出都带说明表，位置固定在数据表后面；回导时它会被当成多余的表忽略。
        append_instruction_sheet(book, table_descriptor())
        for title, values in [("工序汇总", summaries), ("录入信息", metadata)]:
            it = iter(values)
            first = next(it, None)
            if first is not None:
                _write_styled_sheet(
                    book,
                    title,
                    [_check_export_cell(item) for item in first],
                    ([_check_export_cell(item) for item in row] for row in it),
                    is_report=False,
                    styles=styles,
                )
        return save_workbook_bytes(book)
    finally:
        close_write_only_sheets(book.worksheets)
        book.close()
