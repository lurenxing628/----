"""Batch XLSX codec admission through shared source_rows physical checks."""

from __future__ import annotations

from io import BytesIO
from zipfile import ZipFile

import pytest

from core.errors import ValidationError
from core.services.workbench.batch.file_codec import read_batch_file, write_batch_file


def test_batch_xlsx_codec_rejects_duplicate_physical_rows_and_duplicate_cell_coordinates():
    valid_xlsx = write_batch_file(
        [
            ["B1", None, "P1", 10, "2026-10-15", "普通", "齐套", "", "first", "未开工", "齐套"],
            ["B2", None, "P1", 20, "2026-10-16", "急件", "齐套", "", "second", "未开工", "齐套"],
        ]
    )
    rows, warnings = read_batch_file(valid_xlsx)
    assert [row["values"]["批次号"] for row in rows] == ["B1", "B2"]
    assert [item["code"] for item in warnings] == [
        "first_sheet_only",
        "reference_column_ignored",
        "reference_column_ignored",
    ]

    def _tamper_sheet_xml(transform):
        buf = BytesIO()
        with ZipFile(BytesIO(valid_xlsx)) as src, ZipFile(buf, "w") as dst:
            for item in src.infolist():
                data = src.read(item.filename)
                if item.filename == "xl/worksheets/sheet1.xml":
                    data = transform(data.decode("utf-8")).encode("utf-8")
                dst.writestr(item, data)
        return buf.getvalue()

    dup_row_xlsx = _tamper_sheet_xml(
        lambda xml: xml.replace('<row r="3"', '<row r="2"').replace('r="A3"', 'r="A2"').replace('r="C3"', 'r="C2"')
    )
    with pytest.raises(ValidationError, match="行号有重复、倒序或不合法"):
        read_batch_file(dup_row_xlsx)

    dup_cell_xlsx = _tamper_sheet_xml(lambda xml: xml.replace('r="C2"', 'r="A2"', 1))
    with pytest.raises(ValidationError, match="有重复、倒序或错位的单元格"):
        read_batch_file(dup_cell_xlsx)


def test_batch_xlsx_codec_writes_text_cells_with_native_string_format_and_rejects_control_characters():
    import openpyxl

    raw = write_batch_file(
        [
            ["=1+1", None, "-10A", 10, "2026-10-15", "普通", "齐套", "", "'A100", "未开工", "齐套"],
        ]
    )
    wb = openpyxl.load_workbook(BytesIO(raw), data_only=False)
    try:
        sheet = wb["批次信息"]
        assert sheet["A1"].data_type == "s" and sheet["A1"].number_format == "@"
        for coord, expected in (("A2", "=1+1"), ("C2", "-10A"), ("I2", "'A100")):
            assert sheet[coord].value == expected
            assert sheet[coord].data_type == "s"
            assert sheet[coord].number_format == "@"
    finally:
        wb.close()

    rows, _warnings = read_batch_file(raw)
    assert rows[0]["values"]["批次号"] == "=1+1"
    assert rows[0]["values"]["图号"] == "-10A"
    assert rows[0]["values"]["备注"] == "'A100"

    for bad in ("\x00", "\x07", "x" * 32768):
        with pytest.raises(ValidationError, match="Excel 放不了的字符，或者太长"):
            write_batch_file([["B1", None, "P1", 10, "2026-10-15", "普通", "齐套", "", bad, "未开工", "齐套"]])


def test_batch_xlsx_codec_preserves_cr_and_crlf_with_comments_dropdowns_and_instructions():
    import openpyxl

    from core.services.common.excel_templates import preserve_xlsx_archive_carriage_returns

    plain = write_batch_file([["B0", None, "P1", 5, "2026-10-15", "普通", "齐套", "", "无回车备注", "未开工", "齐套"]])
    assert preserve_xlsx_archive_carriage_returns(plain) is plain

    mixed_remark = "正常\r\n换行\r单回车\r末尾"
    raw = write_batch_file([["B1", None, "P1", 10, "2026-10-15", "急件", "齐套", "", mixed_remark, "未开工", "齐套"]])
    rows, warnings = read_batch_file(raw)
    assert len(rows) == 1 and rows[0]["errors"] == []
    assert rows[0]["values"]["备注"] == mixed_remark
    assert any(item["code"] == "first_sheet_only" for item in warnings)

    wb = openpyxl.load_workbook(BytesIO(raw), data_only=False)
    try:
        assert [ws.title for ws in wb.worksheets] == ["批次信息", "填写说明"]
        sheet = wb["批次信息"]
        assert sheet["A1"].comment is not None and "填写说明" in sheet["A1"].comment.text
        assert len(sheet.data_validations.dataValidation) >= 2
        assert sheet["I2"].value == mixed_remark
        assert sheet["I2"].data_type == "s" and sheet["I2"].number_format == "@"
    finally:
        wb.close()

    # 直接构造含裸 \r 的 XLSX XML 归档字节，覆盖 preserve_xlsx_archive_carriage_returns 的 XML 改写分支与幂等快路。
    bare_buf = BytesIO()
    replaced_parts = []
    with ZipFile(BytesIO(raw), "r") as src, ZipFile(bare_buf, "w") as dst:
        for item in src.infolist():
            part_bytes = src.read(item.filename)
            if item.filename in ("xl/sharedStrings.xml", "xl/worksheets/sheet1.xml"):
                swapped = part_bytes.replace(b"_x000D_", b"\r").replace(b"&#13;", b"\r").replace(b"&#xD;", b"\r")
                if swapped == part_bytes and item.filename == "xl/worksheets/sheet1.xml":
                    # 若字符串存在 sharedStrings 而 sheet1 无回车，额外确认 sharedStrings 已注入裸 \r；反之一样。
                    pass
                if b"\r" in swapped:
                    replaced_parts.append(item.filename)
                part_bytes = swapped
            dst.writestr(item, part_bytes)
    assert replaced_parts, "至少一个 XML 文本部件应包含裸 CR 以覆盖改写分支"
    bare_archive = bare_buf.getvalue()
    rewritten = preserve_xlsx_archive_carriage_returns(bare_archive)
    assert rewritten is not bare_archive
    assert preserve_xlsx_archive_carriage_returns(rewritten) is rewritten
    with ZipFile(BytesIO(rewritten), "r") as checked:
        for name in replaced_parts:
            xml_data = checked.read(name)
            assert b"\r" not in xml_data and b"&#13;" in xml_data
    rewritten_rows, _ = read_batch_file(rewritten)
    assert rewritten_rows[0]["values"]["备注"] == mixed_remark



