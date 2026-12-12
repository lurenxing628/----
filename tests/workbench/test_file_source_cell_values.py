"""XLSX 格子经 source_rows 读回的值：按 Excel 实际生效的那段数字格式和工作簿自己的日期纪元还原。

openpyxl 只看第一段格式决定要不要把数字转成日期：首段不是日期的多段条件格式读出来是数字，
首段是日期而实际显示数字的格式会被硬转成日期，转不了就伪报成 #VALUE! 错误格。
"""

from datetime import date, datetime, time, timedelta
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

import openpyxl
import pytest
from openpyxl.utils.datetime import MAC_EPOCH, WINDOWS_EPOCH

from core.errors import ValidationError
from core.models.workbench_batch_file import FILE_HEADERS
from core.services.workbench.batch.file_codec import read_batch_file
from core.services.workbench.facts.file_codec import read_resource_file
from core.services.workbench.facts.file_source import source_rows
from core.services.workbench.material.file_codec import read_material_file
from core.services.workbench.resource.calendar_files.file_codec import read_calendar_file, read_clock, read_date
from core.services.workbench.resource.relation_files.file_codec import read_relation_file
from tests.workbench.batch_support import BASE, batch_database, list_data

_batch_fixture = batch_database

_SERIAL_2026_01_01 = {WINDOWS_EPOCH: 46023, MAC_EPOCH: 44561}


def _error(message, row=1, field="file"):
    return ValidationError(message, field=field, details={"row": row})


def _read_cell(value, number_format, *, epoch=WINDOWS_EPOCH):
    """生成只有一个格子的真实 XLSX，经 source_rows 读回这个格子的值和格子错误。

    ``number_format`` 是整数时按 Excel 内置格式编号写进样式、不带格式代码，和中文版 Excel 保存“年月日”“时分”一样。
    """
    book = openpyxl.Workbook()
    book.epoch = epoch
    cell = book.worksheets[0].cell(1, 1, value)
    if type(number_format) is int:
        # openpyxl 写不出它不认识的内置编号：先让格子有样式，再直接记上编号。
        cell.number_format = "General"
        cell._style.numFmtId = number_format
    else:
        cell.number_format = number_format
    content = BytesIO()
    book.save(content)
    [(_number, [read], errors)] = source_rows(content.getvalue(), "xlsx", {}, error=_error)
    return read, errors


@pytest.mark.parametrize("value, expected", [
    (46023, datetime(2026, 1, 1)),
    (0, 0),
], ids=["date-section", "dash-section"])
def test_multisection_format_whose_first_section_is_not_a_date_reads_the_displayed_date(value, expected):
    """[=0]"-";yyyy-mm-dd：零显示成横杠，其余显示日期。日期格读出午夜零点，日历按年月日认。"""
    read, errors = _read_cell(value, '[=0]"-";yyyy-mm-dd')
    assert (read, errors) == (expected, {})
    if type(expected) is datetime:
        assert read_date(read) == date(2026, 1, 1)


@pytest.mark.parametrize("value, expected", [
    (3000000, 3000000),
    (2000, 2000),
    (12, datetime(1900, 1, 12)),
], ids=["large-number-not-a-fake-error", "number-section", "date-section"])
def test_conditional_format_whose_first_section_is_a_date_reads_numbers_as_numbers(value, expected):
    """[<=1000]yyyy-mm-dd;0：大于 1000 的数显示成普通数字，原样读回，不会被硬转成日期或伪报 #VALUE!。"""
    assert _read_cell(value, "[<=1000]yyyy-mm-dd;0") == (expected, {})


@pytest.mark.parametrize("epoch", [WINDOWS_EPOCH, MAC_EPOCH], ids=["1900", "1904"])
@pytest.mark.parametrize("number_format", ["yyyy-mm-dd", '[=0]"-";yyyy-mm-dd'], ids=["plain", "multisection"])
def test_serial_date_is_converted_by_the_workbook_epoch(epoch, number_format):
    assert _read_cell(_SERIAL_2026_01_01[epoch], number_format, epoch=epoch) == (datetime(2026, 1, 1), {})


@pytest.mark.parametrize("format_id", [27, 28, 29, 30, 31, 36, 50, 51, 52, 53, 54, 57, 58])
def test_chinese_builtin_date_format_id_reads_a_date(format_id):
    """中文版 Excel 的内置“年月日”“月日”格式在文件里只记编号，openpyxl 不认识、读成 General；按编号还原成日期。"""
    assert _read_cell(46023, format_id) == (datetime(2026, 1, 1), {})


@pytest.mark.parametrize("format_id", [32, 33, 34, 35, 55, 56])
def test_chinese_builtin_time_format_id_reads_a_clock_time(format_id):
    assert _read_cell(0.5, format_id) == (time(12, 0), {})


@pytest.mark.parametrize("value, number_format, expected", [
    (0.5, '[=0]"-";[h]:mm', timedelta(hours=12)),
    (1.25, "[h]:mm:ss", timedelta(hours=30)),
    (0.01, "[mm]:ss", timedelta(minutes=14, seconds=24)),
    (0.5, "[Red][H]:MM", timedelta(hours=12)),
    (0.5, 46, timedelta(hours=12)),
    (0.5, "h:mm", time(12, 0)),
    (0.5, '[=0]"-";h:mm', time(12, 0)),
    (0.5, "[Red]h:mm", time(12, 0)),
    (0.5, "[$-409]h:mm AM/PM", time(12, 0)),
], ids=["conditional-elapsed-hours", "elapsed-hours-over-a-day", "elapsed-minutes", "colored-uppercase-elapsed",
        "builtin-elapsed-id", "clock-time", "conditional-clock-time", "colored-clock-time", "locale-clock-time"])
def test_elapsed_duration_reads_as_a_duration_not_a_clock_time(value, number_format, expected):
    """[h]/[mm]/[ss] 显示的是累计时长：[h]:mm 显示 12:00 的 0.5 是 12 小时，读成 timedelta，不当中午 12 点、
    也不当 0.5 小时；条件 [=0]、颜色 [Red]、区域 [$-409] 这些方括号标签不是累计时长，h:mm 照旧读成时刻。"""
    assert _read_cell(value, number_format) == (expected, {})


@pytest.mark.parametrize("value, number_format, expected", [
    (1, "0;0%", 1),
    (-0.5, "0;0%", -50.0),
    (0, "0;0%;0.0", 0),
    (0.25, "[<=1]0%;0.00", 25.0),
    (5, "[<=1]0%;0.00", 5),
    (0.25, r'0\"%\"', 25.0),
    (0.25, '0"%"', 0.25),
    (0.25, 67, 25.0),
], ids=["positive-number", "negative-percent", "zero-section", "conditional-percent", "conditional-number",
        "escaped-percent", "quoted-literal-percent", "builtin-percent-id"])
def test_percent_is_read_from_the_active_section(value, number_format, expected):
    """百分比只看实际生效的那一段：显示成 25% 的读成 25；引号里的 % 是字面量，不放大。"""
    assert _read_cell(value, number_format) == (expected, {})


def test_batch_import_preview_rejects_non_string_code_cells_with_200_instead_of_500(batch_client):
    """累计时长 timedelta 与日期单元格填进批次号列时，读文件时就按编号格错误拒收，导入预检签票正常序列化返回 200 行级拒绝，
    不把非字符串塞进 business_code。"""
    book = openpyxl.Workbook()
    sheet = book.worksheets[0]
    sheet.append(list(FILE_HEADERS))
    for row_idx, (raw_val, fmt) in enumerate(((0.5, "[h]:mm"), (46023, "yyyy-mm-dd")), start=2):
        code_cell = sheet.cell(row_idx, 1, raw_val)
        code_cell.number_format = fmt
        sheet.cell(row_idx, 3, "P1")
        sheet.cell(row_idx, 4, 5)
    payload = BytesIO()
    book.save(payload)

    ticket = list_data(batch_client)["meta"]["snapshot_ref"]
    response = batch_client.post(
        BASE + "/import-preview",
        data={
            "mode": "append",
            "scope": "{}",
            "snapshot_ref": ticket,
            "file": (BytesIO(payload.getvalue()), "batches.xlsx"),
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    data = response.get_json()["data"]
    assert data["can_confirm"] is False
    assert [(row["row"], row["business_code"], row["action"]) for row in data["rows"]] == [
        (2, None, "rejected"),
        (3, None, "rejected"),
    ]
    assert [row["errors"] for row in data["rows"]] == [
        ["“批次号”不合法：编号请填文字或整数。"],
        ["“批次号”不合法：编号请填文字或整数。"],
    ]


def test_batch_import_preview_keeps_out_of_bounds_date_serial_as_row_error_instead_of_422(batch_client):
    """日期样式格误填 20261124 等超界数字时，cell_value 抛出格级错误并置 None，交期列与数量列均返回 200 单行拒绝且不入库。"""
    read, errors = _read_cell(20261124, "yyyy-mm-dd")
    assert read is None and list(errors) == [0] and "20261124" in errors[0]

    book = openpyxl.Workbook()
    sheet = book.worksheets[0]
    sheet.append(list(FILE_HEADERS))
    sheet.append(["OVERFLOW-DATE-B1", None, "P1", 5, 20261124, "普通", "齐套", "", ""])
    sheet.cell(2, 5).number_format = "yyyy-mm-dd"
    sheet.append(["OVERFLOW-QTY-B2", None, "P1", 20261124, "2026-10-20", "普通", "齐套", "", ""])
    sheet.cell(3, 4).number_format = "yyyy-mm-dd"
    sheet.append(["VALID-AFTER-OVERFLOW", None, "P1", 3, "2026-10-20", "普通", "齐套", "", ""])
    payload = BytesIO()
    book.save(payload)

    ticket = list_data(batch_client)["meta"]["snapshot_ref"]
    response = batch_client.post(
        BASE + "/import-preview",
        data={
            "mode": "append",
            "scope": "{}",
            "snapshot_ref": ticket,
            "file": (BytesIO(payload.getvalue()), "batches.xlsx"),
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    data = response.get_json()["data"]
    assert data["can_confirm"] is False
    bad_due_row, bad_qty_row, ok_row = data["rows"]
    assert (bad_due_row["row"], bad_due_row["business_code"], bad_due_row["action"]) == (2, "OVERFLOW-DATE-B1", "rejected")
    assert len(bad_due_row["errors"]) == 1 and "“交期”不合法" in bad_due_row["errors"][0] and "20261124" in bad_due_row["errors"][0]
    assert (bad_qty_row["row"], bad_qty_row["business_code"], bad_qty_row["action"]) == (3, "OVERFLOW-QTY-B2", "rejected")
    assert len(bad_qty_row["errors"]) == 1 and "“数量”不合法" in bad_qty_row["errors"][0] and "20261124" in bad_qty_row["errors"][0]
    assert (ok_row["row"], ok_row["business_code"], ok_row["action"]) == (4, "VALID-AFTER-OVERFLOW", "create")


def test_batch_import_preview_rejects_temporal_clock_and_datetime_with_time_in_date_column(batch_client):
    """条件时刻格式 [=0]"-";h:mm 带隐藏日期序列值时还原为时刻；交期列拒绝所有时刻与非零时刻 datetime，仅接受午夜日期。"""
    assert _read_cell(46350.5, '[=0]"-";h:mm') == (time(12, 0), {})
    assert _read_cell(46350.0, '[=0]"-";h:mm') == (time(0, 0), {})
    assert _read_cell(46350.5, "yyyy-mm-dd hh:mm") == (datetime(2026, 11, 24, 12, 0), {})

    book = openpyxl.Workbook()
    sheet = book.worksheets[0]
    sheet.append(list(FILE_HEADERS))
    sheet.append(["CLOCK-NOON-B1", None, "P1", 5, 46350.5, "普通", "齐套", "", ""])
    sheet.cell(2, 5).number_format = '[=0]"-";h:mm'
    sheet.append(["CLOCK-ZERO-B2", None, "P1", 5, 46350.0, "普通", "齐套", "", ""])
    sheet.cell(3, 5).number_format = '[=0]"-";h:mm'
    sheet.append(["DT-TIME-B3", None, "P1", 5, 46350.5, "普通", "齐套", "", ""])
    sheet.cell(4, 5).number_format = "yyyy-mm-dd hh:mm"
    sheet.append(["DATE-OK-B4", None, "P1", 5, 46350, "普通", "齐套", "", ""])
    sheet.cell(5, 5).number_format = "yyyy-mm-dd"
    payload = BytesIO()
    book.save(payload)

    ticket = list_data(batch_client)["meta"]["snapshot_ref"]
    response = batch_client.post(
        BASE + "/import-preview",
        data={
            "mode": "append",
            "scope": "{}",
            "snapshot_ref": ticket,
            "file": (BytesIO(payload.getvalue()), "batches.xlsx"),
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    data = response.get_json()["data"]
    assert data["can_confirm"] is False
    noon_row, zero_row, dt_row, ok_row = data["rows"]
    for rejected in (noon_row, zero_row, dt_row):
        assert rejected["action"] == "rejected"
        assert len(rejected["errors"]) == 1 and "日期字段不允许包含时间" in rejected["errors"][0]
    assert ok_row["action"] == "create" and ok_row["input"]["fields"]["due_date"] == "2026-11-24"


@pytest.mark.parametrize("number_format", ["ddd", "dddd", "aaa", "aaaa", "g", "ddd h:mm"])
def test_weekday_or_era_only_format_is_rejected_as_cell_error(number_format):
    """只显示星期或纪元（或星期配时刻）而隐藏年月日的格式，一律作为格级错误拒绝，不当日期、时刻或数字放行。"""
    read, errors = _read_cell(46350.5, number_format)
    assert read is None and list(errors) == [0] and "星期或纪元" in errors[0]


def test_partial_datetime_format_never_leaks_as_clock_time_and_rejects_zero_day_serial():
    """m/d h:mm 等含月日与时刻的格式：46350.0 读成 datetime（班次时刻列拒绝、日期列按午夜接受）；
    [0, 1) 序列值（如 0.5）被 openpyxl 还原成无日期的 time，直接报格级日期无效错误，不漏入班次时刻列。"""
    read_dt, errors_dt = _read_cell(46350.0, "m/d h:mm")
    assert (read_dt, errors_dt) == (datetime(2026, 11, 24, 0, 0), {})
    assert read_date(read_dt) == date(2026, 11, 24)
    with pytest.raises(ValidationError, match="带了日期"):
        read_clock(read_dt)

    for fmt in ("m/d h:mm", "yyyy-mm-dd"):
        read_zero, errors_zero = _read_cell(0.5, fmt)
        assert read_zero is None and list(errors_zero) == [0] and "不是有效日期" in errors_zero[0]


def test_native_iso_cell_obeys_explicit_display_format():
    """原生 <c t="d"> ISO 日期时间格套用纯时刻样式还原为 time，套用纯星期样式报格级错误。"""
    def _iso_cell(iso_text: str, number_format: str):
        book = openpyxl.Workbook()
        cell = book.worksheets[0].cell(1, 1, datetime(2026, 11, 24, 8, 30))
        cell.number_format = number_format
        buf = BytesIO()
        book.save(buf)
        book.close()
        out = BytesIO()
        with ZipFile(BytesIO(buf.getvalue()), "r") as zin, ZipFile(out, "w", ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "xl/worksheets/sheet1.xml":
                    xml = data.decode("utf-8")
                    start = xml.index('<c r="A1"')
                    end = xml.index("</c>", start) + 4
                    style_idx = xml[start:end].split('s="')[1].split('"')[0]
                    xml = xml[:start] + f'<c r="A1" s="{style_idx}" t="d"><v>{iso_text}</v></c>' + xml[end:]
                    data = xml.encode("utf-8")
                zout.writestr(item, data)
        [(_num, [val], errs)] = source_rows(out.getvalue(), "xlsx", {}, error=_error)
        return val, errs

    assert _iso_cell("2026-11-24T08:30:00", "h:mm") == (time(8, 30), {})
    bad_val, bad_errs = _iso_cell("2026-11-24T08:30:00", "dddd")
    assert bad_val is None and list(bad_errs) == [0] and "星期或纪元" in bad_errs[0]
    sub_day_val, sub_day_errs = _iso_cell("1899-12-31T12:00:00", "yyyy-mm-dd")
    assert sub_day_val is None and list(sub_day_errs) == [0] and "不是有效日期" in sub_day_errs[0]


def test_all_five_file_codecs_reject_error_cell_in_extra_column():
    """五个表头多余列读取器共用 has_extra_columns：即使多余列放的是超界日期（读成 None + 格级错误），也统一判为多余列。"""
    def _xlsx_with_extra_error(headers, row_values):
        book = openpyxl.Workbook()
        sheet = book.worksheets[0]
        sheet.append(list(headers))
        sheet.append([*row_values, 20261124])
        sheet.cell(2, len(headers) + 1).number_format = "yyyy-mm-dd"
        buf = BytesIO()
        book.save(buf)
        book.close()
        return buf.getvalue()

    res_rows, _ = read_resource_file("machine", _xlsx_with_extra_error(["编号"], ["M1"]), "xlsx")
    assert any(err["field"] == "columns" for err in res_rows[0]["errors"])

    rel_rows, _ = read_relation_file(
        "operator_machine", _xlsx_with_extra_error(["工号", "设备编号"], ["O1", "M1"]), "xlsx"
    )
    assert any(err["field"] == "columns" for err in rel_rows[0]["errors"])

    cal_rows, _ = read_calendar_file("work_calendar", _xlsx_with_extra_error(["日期"], ["2026-10-01"]), "xlsx")
    assert any(err["field"] == "columns" for err in cal_rows[0]["errors"])

    mat_rows, _ = read_material_file(_xlsx_with_extra_error(["物料编号"], ["MAT1"]), "xlsx")
    assert any(err["field"] == "columns" for err in mat_rows[0]["errors"])

    batch_rows, _ = read_batch_file(_xlsx_with_extra_error(["批次号"], ["B1"]))
    assert any("多余列" in msg for msg in batch_rows[0]["errors"])


def test_serial_domain_guards_and_submillisecond_rounding_never_forge_midnight_or_valid_dates():
    """统一序列值域：日期拒绝 <1 与 1900 序列 60，时刻与累计时长拒绝 <0；亚毫秒序列绝不进位成次日纯日期或 00:00。"""
    for bad_serial in (-5, 0, 0.5, 0.99999999537, 60, 60.5):
        val, errs = _read_cell(bad_serial, "yyyy-mm-dd")
        assert val is None and list(errs) == [0] and "不是有效日期" in errs[0], (bad_serial, val, errs)
    assert _read_cell(59, "yyyy-mm-dd") == (datetime(1900, 2, 28), {})
    assert _read_cell(61, "yyyy-mm-dd") == (datetime(1900, 3, 1), {})

    for fmt in ("h:mm", "[h]:mm"):
        val, errs = _read_cell(-0.5, fmt)
        assert val is None and list(errs) == [0] and "超出有效范围" in errs[0], (fmt, val, errs)

    late_dt, late_errs = _read_cell(46350.99999999537, "yyyy-mm-dd")
    assert late_errs == {} and late_dt == datetime(2026, 11, 24, 23, 59, 59, 999600)
    with pytest.raises(ValidationError, match="不能带时间"):
        read_date(late_dt)

    early_dt, early_errs = _read_cell(46350.00000000463, "yyyy-mm-dd")
    assert early_errs == {} and early_dt == datetime(2026, 11, 24, 0, 0, 0, 400)
    with pytest.raises(ValidationError, match="不能带时间"):
        read_date(early_dt)

    late_clock, clock_errs = _read_cell(0.99999999537, "h:mm")
    assert clock_errs == {} and late_clock == time(23, 59, 59, 999600)
    with pytest.raises(ValidationError, match="只到分钟"):
        read_clock(late_clock)


def test_field_report_native_iso_cell_rejects_pre_epoch_serial():
    """报工文件原生 <c t="d"> ISO 日期时间格与数字格统一核验 serial >= 1。"""
    from core.models.workbench_field_report_file import HEADERS
    from core.services.workbench.execution.field_report_files_codec import decode_reports

    book = openpyxl.Workbook()
    sheet = book.worksheets[0]
    sheet.append(list(HEADERS))
    sheet.append(["", "B1", "1", 1, "2026-10-01 08:00", "2026-10-01 09:00", 1.0, "M1", "O1", "", "", "整批", ""])
    buf = BytesIO()
    book.save(buf)
    book.close()
    out = BytesIO()
    with ZipFile(BytesIO(buf.getvalue()), "r") as zin, ZipFile(out, "w", ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                xml = data.decode("utf-8")
                start = xml.index('<c r="E2"')
                end = xml.index("</c>", start) + 4
                xml = xml[:start] + '<c r="E2" t="d"><v>1899-12-31T08:00:00</v></c>' + xml[end:]
                data = xml.encode("utf-8")
            zout.writestr(item, data)
    [decoded] = decode_reports(out.getvalue(), parsed_times={})
    assert any(err["field"] == "actual_start" and "日期时间填得不对" in err["message"] for err in decoded["errors"])


def test_excel_serial_second_tolerance_keeps_all_1440_minutes_and_rejects_submillisecond_fractions():
    """全天 1440 个整分（含 02:52）经 openpyxl 写出再读回零误杀；08:30:00.000040 与 23:59:59.999960 保留微秒并被拒绝。"""
    book = openpyxl.Workbook()
    sheet = book.worksheets[0]
    for minute_idx in range(1440):
        hour, minute = divmod(minute_idx, 60)
        cell = sheet.cell(minute_idx + 1, 1, time(hour, minute))
        cell.number_format = "h:mm"
    buf = BytesIO()
    book.save(buf)
    book.close()
    rows = list(source_rows(buf.getvalue(), "xlsx", {}, error=_error))
    assert len(rows) == 1440
    for minute_idx, (_row_no, [val], errs) in enumerate(rows):
        hour, minute = divmod(minute_idx, 60)
        assert errs == {} and val == time(hour, minute), (minute_idx, val, errs)

    # 08:30:00.000040：纯时刻下容差约 1.4e-11 秒，不得归回 08:30:00
    bad_clock_serial = (8 * 3600 + 30 * 60 + 0.000040) / 86400
    bad_clock, clock_errs = _read_cell(bad_clock_serial, "h:mm")
    assert clock_errs == {} and bad_clock != time(8, 30) and bad_clock.microsecond > 0
    with pytest.raises(ValidationError, match="只到分钟"):
        read_clock(bad_clock)

    # 2026-11-25 23:59:59.999960：不得进位成次日 00:00:00 或抹成整秒
    bad_dt_serial = 46351 + 86399.999960 / 86400
    bad_dt, dt_errs = _read_cell(bad_dt_serial, "yyyy-mm-dd")
    assert dt_errs == {} and bad_dt.date() == datetime(2026, 11, 25).date() and bad_dt.microsecond > 0
    with pytest.raises(ValidationError, match="不能带时间"):
        read_date(bad_dt)


def test_xlsx_read_boundary_wraps_corrupt_cell_style_without_swallowing_internal_errors(monkeypatch):
    """损坏样式索引（ReadOnlyCell.number_format 惰性抛 IndexError）按打不开 XLSX 拒绝；cell_value 内部非预期异常不吞。"""
    from core.services.common import excel_cell_values

    book = openpyxl.Workbook()
    cell = book.worksheets[0].cell(1, 1, 46023)
    cell.number_format = "yyyy-mm-dd"
    buf = BytesIO()
    book.save(buf)
    book.close()

    corrupt = BytesIO()
    with ZipFile(BytesIO(buf.getvalue()), "r") as zin, ZipFile(corrupt, "w", ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                data = data.decode("utf-8").replace('s="1"', 's="99"').encode("utf-8")
            zout.writestr(item, data)

    with pytest.raises(ValidationError, match="打不开"):
        list(source_rows(corrupt.getvalue(), "xlsx", {}, error=_error))

    monkeypatch.setattr(
        excel_cell_values,
        "serial_datetime_kind",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("internal-decode-bug")),
    )
    with pytest.raises(RuntimeError, match="internal-decode-bug"):
        list(source_rows(buf.getvalue(), "xlsx", {}, error=_error))


def test_clock_formatted_cells_with_hidden_dates_type_as_clock_with_hidden_date():
    """MINOR-2：时刻格式底层带日期（含 1.0、46296.5、原生 <c t="d">）定型为 ClockWithHiddenDate(time)；
    班次列 read_clock 拒绝、日期列 read_date 拒绝、文本备注按 str(time) 保真；纯时刻 0.0 / 08:00 仍是普通 time。"""
    from core.services.common.excel_cell_values import ClockWithHiddenDate

    # 1. 数字序列含整日部分（1.0 与 2026-10-01 12:00）
    for raw_val, expected_str in ((1.0, "00:00:00"), (datetime(2026, 10, 1, 12, 0), "12:00:00"), (46350.0, "00:00:00")):
        val, errs = _read_cell(raw_val, "h:mm")
        assert errs == {} and isinstance(val, ClockWithHiddenDate) and isinstance(val, time)
        assert str(val) == expected_str
        with pytest.raises(ValidationError, match="带了日期"):
            read_clock(val)
        with pytest.raises(ValidationError, match="年月日"):
            read_date(val)

    # 2. 原生 <c t="d"> ISO 日期/日期时刻套 h:mm 样式
    for iso_literal, expected_str in (("2026-10-01T12:00:00", "12:00:00"), ("2026-10-01", "00:00:00")):
        book = openpyxl.Workbook()
        cell = book.worksheets[0].cell(1, 1, time(8, 0))
        cell.number_format = "h:mm"
        buf = BytesIO()
        book.save(buf)
        book.close()
        patched = BytesIO()
        with ZipFile(BytesIO(buf.getvalue()), "r") as zin, ZipFile(patched, "w", ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "xl/worksheets/sheet1.xml":
                    xml = data.decode("utf-8")
                    start = xml.index('<c r="A1"')
                    end = xml.index("</c>", start) + 4
                    style_part = xml[start : xml.index(">", start)]
                    s_attr = next(part for part in style_part.split() if part.startswith('s="'))
                    xml = xml[:start] + f'<c r="A1" {s_attr} t="d"><v>{iso_literal}</v></c>' + xml[end:]
                    data = xml.encode("utf-8")
                zout.writestr(item, data)
        [(_no, [val], errs)] = source_rows(patched.getvalue(), "xlsx", {}, error=_error)
        assert errs == {} and isinstance(val, ClockWithHiddenDate) and str(val) == expected_str
        with pytest.raises(ValidationError, match="带了日期"):
            read_clock(val)
        with pytest.raises(ValidationError, match="年月日"):
            read_date(val)

    # 3. 纯时刻（0.0 与 08:00）仍为普通 time，班次列放行
    for raw_val, expected in ((0.0, "00:00"), (time(8, 0), "08:00")):
        val, errs = _read_cell(raw_val, "h:mm")
        assert errs == {} and type(val) is time
        assert read_clock(val) == expected


def test_partial_clock_formats_type_as_partial_clock_and_hidden_date_takes_precedence():
    """MINOR-5：隐藏小时或分钟的纯时刻格式（如 mm:ss / hh / ss / 内置 78）定型为 PartialClock(time)，
    班次列 read_clock 明确拒绝、日期列拒绝、备注列按 str(time) 保真；若同时含隐藏日期仍优先定型为 ClockWithHiddenDate。"""
    from core.services.common.excel_cell_values import ClockWithHiddenDate, PartialClock, serial_datetime_kind

    for fmt in ("mm:ss", "hh", "ss", "AM/PM"):
        assert serial_datetime_kind(fmt, 0.3333333333333333) == "partial_clock"
        val, errs = _read_cell(time(8, 0), fmt)
        assert errs == {} and isinstance(val, PartialClock) and isinstance(val, time)
        assert str(val) == "08:00:00"
        with pytest.raises(ValidationError, match="同时显示小时和分钟"):
            read_clock(val)
        with pytest.raises(ValidationError, match="年月日"):
            read_date(val)

    # 内置格式 78（mm:ss）与 80（mm:ss.0）同样定型为 PartialClock
    for fmt_id in (78, 80):
        val, errs = _read_cell(time(8, 0), fmt_id)
        assert errs == {} and isinstance(val, PartialClock) and str(val) == "08:00:00"
        with pytest.raises(ValidationError, match="同时显示小时和分钟"):
            read_clock(val)

    # 隐藏日期优先级高于残缺时刻格式
    hidden_val, hidden_errs = _read_cell(datetime(2026, 10, 1, 8, 0), "mm:ss")
    assert hidden_errs == {} and isinstance(hidden_val, ClockWithHiddenDate)
    with pytest.raises(ValidationError, match="带了日期"):
        read_clock(hidden_val)
