"""Strict explicit-task XLSX contract derived from HEADERS."""

import math
import re
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from typing import Dict, NoReturn, Optional, cast

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_field_report_file import (
    BYTE_LIMIT,
    FIELDS,
    HEADERS,
    table_descriptor,
)
from core.models.workbench_table_descriptor import INSTRUCTION_SHEET
from core.services.common.excel_cell_values import (
    cell_number_format,
    excel_serial_second_tolerance,
    is_formula_or_error,
    is_invalid_excel_date_serial,
    open_readonly_xlsx_workbook,
    serial_datetime_kind,
    xlsx_read_errors,
)
from core.services.common.excel_instruction_sheet import append_instruction_sheet
from core.services.common.excel_templates import (
    XLSX_MAX_CELL_CHARS,
    has_invalid_xlsx_text,
    mark_xlsx_text_cell,
    preserve_xlsx_archive_carriage_returns,
)
from core.services.workbench.facts.export_cells import local_time_text
from core.services.workbench.facts.table_cells import number_text
from core.shared.stored_dates import stored_local_iso_datetime
from core.shared.strict_parse import ILLEGAL_XML_CHARS_RE, decimal_integral_span, scaled_decimal

from .field_report_files_xml import check_package

MIME = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
_NUMBER_FIELDS = ('completed_quantity', 'effective_processing_hours')


def reject(message: str) -> NoReturn:
    raise WorkbenchCommandRejected('invalid_input', message, 422)


_TIME_FORMAT_MESSAGE = '实际时间请按 2026-09-13 08:30 这样填，需要时可以带秒，例如 08:30:15。'
_DATE_ONLY_MESSAGE = '实际时间不能只有日期，请填写时分。'
_INVALID_SERIAL_MESSAGE = 'Excel 里的日期时间填得不对。'


def _require_datetime_display(number_format, numeric_value):
    """格子按实际生效的那段格式要同时显示年月日和时分：只显示日期的读出来是午夜零点，不能当成填了 00:00。"""
    kind = serial_datetime_kind(number_format, numeric_value)
    if kind == 'date':
        reject(_DATE_ONLY_MESSAGE)
    if kind != 'datetime':
        reject(_TIME_FORMAT_MESSAGE)


def _serial_timestamp(raw_cell, number_format, epoch, parsed_times: Optional[Dict[str, datetime]]):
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
        reject('实际时间最多填到秒，例如 2026-09-13 08:30 或 2026-09-13 08:30:15。')
    if epoch == WINDOWS_EPOCH and day_part < 60:
        day_part += 1
    try:
        converted = epoch + timedelta(days=day_part, seconds=nearest_second)
    except OverflowError:
        reject(_INVALID_SERIAL_MESSAGE)
    iso_text = converted.isoformat(timespec='seconds')
    if parsed_times is not None:
        parsed_times[iso_text] = converted
    return iso_text


def _local_timestamp(text, pattern, *, allow_space):
    """按原文认工厂本地时间（年月日加时分，可带秒），不带时区。"""
    if not re.fullmatch(pattern, text, re.ASCII):
        reject(_TIME_FORMAT_MESSAGE)
    parsed = stored_local_iso_datetime(text, allow_space=allow_space, allow_minutes_only=True)
    if parsed is None:
        reject('实际时间不是有效的日期时间。')
    return parsed


class _CorruptXlsxError(Exception):
    """openpyxl 读取物理单元格或样式表失败，必须作为整文件 422 拒绝而非单行格级错误。"""


def _timestamp(value, cell, raw_cell, epoch, read_errors, parsed_times: Optional[Dict[str, datetime]]):
    # 和页面报工（factory_time）一样认到秒：页面新增报工默认填带秒的当前时间，导出和分次报工模板
    # 都会原样带出秒，回导不能因此整份被拒。比秒更细的写法页面也不收，这里同样拒绝。
    if isinstance(raw_cell, Decimal):
        return _serial_timestamp(raw_cell, _read_cell_number_format(cell, read_errors), epoch, parsed_times)
    if type(raw_cell) is str:
        # <c t="d"> 原生日期时间格按原文核对：工厂本地时间不带时区，带 Z、+08:00、小数秒或时长的都不收。
        text = raw_cell.strip()
        if re.fullmatch(r'\d{4}-\d\d-\d\d', text, re.ASCII):
            reject(_DATE_ONLY_MESSAGE)
        parsed = _local_timestamp(text, r'\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d)?', allow_space=False)
        from openpyxl.utils.datetime import to_excel

        serial = to_excel(parsed, epoch)
        if is_invalid_excel_date_serial(serial, epoch):
            reject(_INVALID_SERIAL_MESSAGE)
        number_format = _read_cell_number_format(cell, read_errors)
        if number_format and number_format.strip().lower() not in ('general', '@'):
            # 显式设了样式的原生格，Excel 按样式显示：设成 yyyy-mm-dd 的格子看不到时分，和数字格一样拒绝。
            _require_datetime_display(number_format, serial)
        iso_text = parsed.isoformat(timespec='seconds')
        if parsed_times is not None:
            parsed_times[iso_text] = parsed
        return iso_text
    if type(value) is not str:
        reject(_TIME_FORMAT_MESSAGE)
    parsed = _local_timestamp(value.strip(), r'\d{4}-\d\d-\d\d[ T]\d\d:\d\d(?::\d\d)?', allow_space=True)
    iso_text = parsed.isoformat(timespec='seconds')
    if parsed_times is not None:
        parsed_times[iso_text] = parsed
    return iso_text


def _corrupt_xlsx(exc: BaseException) -> NoReturn:
    raise WorkbenchCommandRejected('invalid_input', '这个 XLSX 文件读不开，请确认文件没有损坏。', 422) from exc


def _read_cell_raw(cell, read_errors):
    """只把 openpyxl 格子的公式/错误标记与原始值读取包在 read_errors 内，不触碰样式表。"""
    try:
        return is_formula_or_error(cell), cell.value
    except read_errors as exc:
        raise _CorruptXlsxError() from exc


def _read_cell_number_format(cell, read_errors):
    """按需读取 openpyxl 格子的生效数字格式，仅在数值/原生日期格确实需要样式判定时调用。"""
    try:
        return cell_number_format(cell)
    except read_errors as exc:
        raise _CorruptXlsxError() from exc


def _value(cell, field, raw_cell, epoch, read_errors, parsed_times: Optional[Dict[str, datetime]]):
    formula_or_error, raw_value = _read_cell_raw(cell, read_errors)
    if formula_or_error or type(raw_value) is bool:
        reject('这一格不能填公式，也不能是 Excel 的错误值或「是/否」，请直接填实际值。')
    if raw_value is None or (type(raw_value) is str and not raw_value.strip()):
        return None if field in FIELDS[3:7] else ''
    if field in _NUMBER_FIELDS:
        return _numeric(raw_value, cell, field, raw_cell, read_errors)
    if field in ('actual_start', 'actual_end'):
        return _timestamp(raw_value, cell, raw_cell, epoch, read_errors, parsed_times)
    if type(raw_value) is not str:
        reject('编号、批次、工序、设备人员和备注都要填文字。')
    if len(raw_value) > XLSX_MAX_CELL_CHARS:
        reject('这一格的文字超过了 Excel 单元格能放的长度。')
    if ILLEGAL_XML_CHARS_RE.search(raw_value) is not None:
        reject('这一格含有 Excel 不支持的隐藏字符，请改掉后重新导入。')
    return raw_value.strip() if field in ('operation_scope', 'report_no') else raw_value


def _exact_decimal_quantity(decimal: Decimal, *, scale10: int = 0) -> int:
    if decimal.is_zero():
        return 0
    if decimal.is_signed():
        reject('数量和工时要填 0 或大于 0 的有效数字。')
    span = decimal_integral_span(decimal, scale10=scale10)
    if span is None or span > 16:
        reject('本次完成数量要填 0 或正整数。')
    integer = int(scaled_decimal(decimal, scale10))
    if integer > (1 << 53) - 1:
        reject('本次完成数量要填 0 或正整数。')
    return integer


def _numeric(raw_value, cell, field, raw_cell, read_errors):
    if isinstance(raw_cell, Decimal):
        # 数字格按实际生效的那段格式认：显示成日期、时刻或累计时长的不是数量工时（openpyxl 只看第一段格式，
        # [=0]"-";yyyy-mm-dd hh:mm 填的日期读出来是一个大数）；[=0]yyyy-mm-dd;0.00 填的 2 显示的就是数字 2。
        number_format = _read_cell_number_format(cell, read_errors)
        numeric_value = float(raw_cell)
        kind = serial_datetime_kind(number_format, numeric_value)
        if kind not in ('other', 'percent'):
            reject('数量和工时要填 0 或大于 0 的数字。')
        scale10 = 2 if kind == 'percent' else 0
        if field == 'completed_quantity':
            return _exact_decimal_quantity(raw_cell, scale10=scale10)
        if raw_cell.is_zero():
            return 0.0
        if raw_cell.is_signed():
            reject('数量和工时要填 0 或大于 0 的有效数字。')
        number = round(float(scaled_decimal(raw_cell, scale10)), 10) if scale10 else numeric_value
        if not math.isfinite(number) or number <= 0:
            reject('数量和工时要填 0 或大于 0 的有效数字。')
        return number
    if type(raw_value) is not str or not re.fullmatch(r'\d+(?:\.\d+)?', raw_value.strip()):
        reject('数量和工时要填 0 或大于 0 的数字。')
    decimal = Decimal(raw_value.strip())
    if field == 'completed_quantity':
        return _exact_decimal_quantity(decimal)
    if decimal.is_zero():
        return 0.0
    number = float(decimal)
    if not math.isfinite(number) or number <= 0:
        reject('数量和工时要填 0 或大于 0 的有效数字。')
    return number


def _column_order(header_values):
    headers = [value.strip() if type(value) is str else value for value in header_values]
    if len(headers) == len(HEADERS) and set(headers) == set(HEADERS):
        return [headers.index(label) for label in HEADERS]
    reject(f'第一张工作表的表头必须正好是导出文件里带任务编号、工序范围、单件编号的 {len(HEADERS)} 列。')


def _decode_row(cells, number, order, raw_cells, epoch, read_errors, parsed_times: Optional[Dict[str, datetime]]):
    row = {'row': number, 'values': {}, 'errors': []}
    for field, index in zip(FIELDS, order):
        if index >= len(cells):
            row['values'][field] = None
            continue
        raw_cell = raw_cells.get((number, index))
        try:
            row['values'][field] = _value(cells[index], field, raw_cell, epoch, read_errors, parsed_times)
        except WorkbenchCommandRejected as exc:
            row['errors'].append({'row': number, 'field': field, 'message': str(exc)})
    return row


def decode_reports(content, *, parsed_times: Optional[Dict[str, datetime]] = None):
    if type(content) is not bytes or not content or len(content) > BYTE_LIMIT:
        reject('请选择不超过 8 MB 的 XLSX 文件。')
    raw_cells = check_package(content)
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
            source = sheet.iter_rows()
            header_values = [cell.value for cell in next(source, ())]
        except read_errors as exc:
            _corrupt_xlsx(exc)
        order = _column_order(header_values)
        rows = []
        number = 2
        while True:
            try:
                cells = next(source)
            except StopIteration:
                break
            except read_errors as exc:
                _corrupt_xlsx(exc)
            try:
                rows.append(_decode_row(cells, number, order, raw_cells, epoch, read_errors, parsed_times))
            except _CorruptXlsxError as exc:
                _corrupt_xlsx(exc.__cause__ or exc)
            number += 1
        return rows
    finally:
        book.close()


def _check_export_cell(value):
    if has_invalid_xlsx_text(value):
        reject('导出内容含有 Excel 不支持的隐藏字符，或超过单元格 32767 字上限，没有导出。')
    return value


def _export_value(value, field):
    """数量和工时写成最短十进制文本，与工艺文件同一做法：openpyxl 的数字格只留 16 位有效数字，
    1.6666666666666667 回导会变成 1.666666666666667，被当成改过的报工整份拒掉。"""
    if field in _NUMBER_FIELDS and type(value) in (int, float):
        return number_text(value)
    return _check_export_cell(value)


def _append_report(sheet, row):
    sheet.append([_export_value(row[field], field) for field in FIELDS])


def _style(page, is_report):
    from openpyxl.styles import Alignment, Font, PatternFill

    header_font, header_fill = Font(bold=True, color='FFFFFF'), PatternFill('solid', fgColor='38625A')
    body_alignment = Alignment(vertical='top', wrap_text=True)
    # 每张表都从 A1 的表头写起，整张表就是 A1 到最后一行的最后一格。
    rows = tuple(page.iter_rows())
    page.freeze_panes = 'A2'
    page.auto_filter.ref = 'A1:' + rows[-1][-1].coordinate
    for cell in rows[0]:
        cell.font = header_font
        cell.fill = header_fill
        page.column_dimensions[cell.column_letter].width = 26 if is_report else 32
    for row in rows:
        for cell in row:
            mark_xlsx_text_cell(cell, cell.value)
            cell.alignment = body_alignment
    if is_report:
        page.column_dimensions['J'].width = 48


def encode_reports(rows, *, summaries, metadata):
    from openpyxl import Workbook
    from openpyxl.worksheet.worksheet import Worksheet

    book = Workbook()
    sheet = cast(Worksheet, book.active)
    sheet.title = '报工记录'
    sheet.append(HEADERS)
    for row in rows:
        _append_report(sheet, row)
    # 模板和导出都带说明表，位置固定在数据表后面；回导时它会被当成多余的表忽略。
    append_instruction_sheet(book, table_descriptor())
    for title, values in [('工序汇总', summaries), ('录入信息', metadata)]:
        if values:
            extra = book.create_sheet(title)
            for row in values:
                extra.append([_check_export_cell(item) for item in row])
    for page in book:
        if page.title != INSTRUCTION_SHEET:
            _style(page, page is sheet)
    output = BytesIO()
    book.save(output)
    book.close()
    return preserve_xlsx_archive_carriage_returns(output.getvalue())


def encode_issues(rows):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment
    from openpyxl.worksheet.worksheet import Worksheet

    book = Workbook()
    sheet = cast(Worksheet, book.active)
    sheet.title = '导入问题'
    sheet.append(['Excel 行号', '问题', '关联批次', '关联工序', '分件', '正式版本', '计划开始', '计划结束',
                  '工序编号', '安排编号', '正式计划编号', '约束编号'])
    for row in rows:
        for issue in row['errors']:
            sheet.append([_check_export_cell(row['row']), _check_export_cell(issue['message'])])
            for conflict in issue.get('conflicts', []):
                plan = conflict['plan']
                sheet.append([_check_export_cell(item) for item in (
                    row['row'], conflict['message'], conflict['batch_id'], conflict['operation_label'],
                    conflict['piece_id'], plan['version'] if plan else None,
                    local_time_text(plan['start']) if plan else None, local_time_text(plan['end']) if plan else None,
                    conflict['operation_ref'], plan['task_ref'] if plan else None,
                    plan['plan_ref'] if plan else None, conflict['code'])])
    sheet.column_dimensions['A'].width = 15
    sheet.column_dimensions['B'].width = 85
    for column, width in (('C', 22), ('D', 22), ('E', 16), ('F', 12), ('G', 23), ('H', 23),
                          ('I', 52), ('J', 52), ('K', 52), ('L', 34)):
        sheet.column_dimensions[column].width = width
    sheet.freeze_panes = 'A2'
    body_alignment = Alignment(vertical='top', wrap_text=True)
    for cells in sheet:
        for cell in cells:
            mark_xlsx_text_cell(cell, cell.value)
            cell.alignment = body_alignment
    output = BytesIO()
    book.save(output)
    book.close()
    return preserve_xlsx_archive_carriage_returns(output.getvalue())
