"""Strict XLSX numeric precision and XML character validation for field report files."""

import re
from io import BytesIO
from typing import Dict
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_execution_input import normalize_report_input
from core.models.workbench_field_report_file import FIELDS
from core.services.workbench.execution.field_report_files_codec import decode_reports, encode_reports
from tests.workbench.execution_ledger_support import END, START, publish_official_plan
from tests.workbench.field_workspace_support import BASE, _ledger_fixture, success  # noqa: F401
from tests.workbench.field_workspace_support import field_api as _field_api  # noqa: F401


def _sample_row(**overrides: object) -> Dict[str, object]:
    base: Dict[str, object] = dict.fromkeys(FIELDS, "")
    base.update(
        report_no="R-0001",
        batch_id="B1",
        operation_label="1 Turning",
        completed_quantity=1,
        actual_start="2026-09-13 08:30:00",
        actual_end="2026-09-13 10:30:00",
        effective_processing_hours=2.0,
        machine_label="M1",
        operator_label="O1",
        remark="normal",
        task_ref="a" * 48,
        operation_scope="共同",
        piece_id="",
    )
    base.update(overrides)
    return base


def _replace_d2_with_raw_number(xlsx_bytes: bytes, raw_literal: str) -> bytes:
    source = BytesIO(xlsx_bytes)
    target = BytesIO()
    with ZipFile(source, "r") as zin, ZipFile(target, "w", ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                xml_text = data.decode("utf-8")
                xml_text, count = re.subn(
                    r'<c r="D2"[^>]*>.*?</c>',
                    f'<c r="D2" t="n"><v>{raw_literal}</v></c>',
                    xml_text,
                     count=1,
                )
                assert count == 1
                data = xml_text.encode("utf-8")
            zout.writestr(item, data)
    return target.getvalue()


@pytest.mark.parametrize(
    "raw_literal",
    [
        "1.0000000000000001",
        "0.99999999999999999",
    ],
)
def test_decode_reports_rejects_non_integral_raw_xlsx_numbers_masked_by_float(raw_literal):
    xlsx = encode_reports([_sample_row()], summaries=[], metadata=[])
    patched = _replace_d2_with_raw_number(xlsx, raw_literal)
    rows = decode_reports(patched)
    assert len(rows) == 1
    assert rows[0]["errors"] == [
        {
            "row": 2,
            "field": "completed_quantity",
            "message": "本次完成数量要填 0 或正整数。",
        }
    ]


@pytest.mark.parametrize(("raw_qty", "expected_qty"), [(1, 100), (0.5, 50)])
def test_decode_reports_scales_percent_formatted_numeric_cells(raw_qty, expected_qty):
    from openpyxl import load_workbook

    xlsx = encode_reports([_sample_row()], summaries=[], metadata=[])
    book = load_workbook(BytesIO(xlsx))
    sheet = book.worksheets[0]
    sheet["D2"].value = raw_qty
    sheet["D2"].number_format = "0%"
    sheet["G2"].value = 0.07
    sheet["G2"].number_format = "0%"
    out = BytesIO()
    book.save(out)
    book.close()

    rows = decode_reports(out.getvalue())
    assert len(rows) == 1
    assert rows[0]["errors"] == []
    assert rows[0]["values"]["completed_quantity"] == expected_qty
    assert rows[0]["values"]["effective_processing_hours"] == 7.0


def test_conditional_format_quantity_with_a_date_first_section_passes_file_preview_and_confirm(field_api):
    """[<=1000]yyyy-mm-dd;0：大于 1000 的数显示成普通数字。openpyxl 只看第一段格式，会把 3000000 当日期硬转、
    超出日期范围就伪报成 #VALUE! 错误格；不做这一步预转，这一格按显示的数字认，预检和确认照常写入。"""
    from openpyxl import load_workbook

    api, case = field_api, field_api.case
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('BQ','P1',3000000)")
    op_id = case.op('BQ-OP1', batch='BQ')
    publish_official_plan(case.conn, 2, [
        {'op_id': case.op_id, 'machine_id': 'M1', 'operator_id': 'O1', 'start_time': START, 'end_time': END},
        {'op_id': op_id, 'machine_id': 'M1', 'operator_id': 'O1', 'start_time': END, 'end_time': '2026-09-09T12:00:00'},
    ])
    case.conn.commit()
    task_ref = case.task(2, op_id)
    reading = api.read()
    template = api.client.post(
        BASE + '/files/template',
        json={**reading['data']['scope'], 'snapshot_ref': reading['meta']['snapshot_ref']},
    )
    assert template.status_code == 200
    [row] = [row['values'] for row in decode_reports(template.data) if row['values']['task_ref'] == task_ref]
    filled = dict(row, actual_start='2026-09-09 10:00', actual_end='2026-09-09 12:00', effective_processing_hours=2.0)
    book = load_workbook(BytesIO(encode_reports([filled], summaries=(), metadata=())))
    book.worksheets[0]['D2'].value = 3000000
    book.worksheets[0]['D2'].number_format = '[<=1000]yyyy-mm-dd;0'
    content = BytesIO()
    book.save(content)
    book.close()

    preview = success(api.upload(content.getvalue(), reading))
    assert preview['data']['rows'] == [{'row': 2, 'result': 'create', 'errors': []}]
    assert preview['data']['can_confirm'] is True
    assert success(api.client.post(BASE + '/files/confirm', json=api.confirm_body(preview)))['result'] == 'committed'
    [task] = [task for task in api.read()['data']['tasks'] if task['task_ref'] == task_ref]
    assert task['execution']['known_completed_quantity'] == 3000000
    assert task['execution']['execution_state'] == 'complete'


def _percent_xlsx_with_raw_d2_and_g2(raw_d2: str, raw_g2: str) -> bytes:
    from openpyxl import load_workbook

    xlsx = encode_reports([_sample_row()], summaries=[], metadata=[])
    book = load_workbook(BytesIO(xlsx))
    sheet = book.worksheets[0]
    sheet["D2"].value = 1
    sheet["D2"].number_format = "0%"
    sheet["G2"].value = 0.07
    sheet["G2"].number_format = "0%"
    out = BytesIO()
    book.save(out)
    book.close()

    source = BytesIO(out.getvalue())
    target = BytesIO()
    with ZipFile(source, "r") as zin, ZipFile(target, "w", ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                xml_text = data.decode("utf-8")
                xml_text, c1 = re.subn(
                    r'(<c r="D2"[^>]*><v>).*?(</v></c>)',
                    rf"\g<1>{raw_d2}\g<2>",
                    xml_text,
                    count=1,
                )
                xml_text, c2 = re.subn(
                    r'(<c r="G2"[^>]*><v>).*?(</v></c>)',
                    rf"\g<1>{raw_g2}\g<2>",
                    xml_text,
                    count=1,
                )
                assert c1 == 1 and c2 == 1
                data = xml_text.encode("utf-8")
            zout.writestr(item, data)
    return target.getvalue()


@pytest.mark.parametrize(
    "cell_patch",
    [
        (r'<c r="D2"[^>]*>.*?</c>', '<c r="D2" t="n"><v>abc</v></c>'),
        (r'<c r="J2"[^>]*>.*?</c>', '<c r="J2" t="s"><v>999</v></c>'),
    ],
)
def test_decode_reports_rejects_corrupted_numeric_or_dangling_shared_string_cell(cell_patch):
    pattern, replacement = cell_patch
    xlsx = encode_reports([_sample_row()], summaries=[], metadata=[])
    source = BytesIO(xlsx)
    target = BytesIO()
    with ZipFile(source, "r") as zin, ZipFile(target, "w", ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                xml_text = data.decode("utf-8")
                xml_text, count = re.subn(pattern, replacement, xml_text, count=1)
                assert count == 1
                data = xml_text.encode("utf-8")
            zout.writestr(item, data)
    with pytest.raises(WorkbenchCommandRejected) as exc_info:
        decode_reports(target.getvalue())
    assert exc_info.value.code == "invalid_input"
    assert exc_info.value.status == 422


@pytest.mark.parametrize("key,value,accepted,message", [
    ("effective_processing_hours", 0, True, None),
    ("effective_processing_hours", 12.5, True, None),
    ("effective_processing_hours", -0.5, False, "有效加工小时请填 0 或正数；不填就留空。"),
    ("effective_processing_hours", True, False, "有效加工小时请填 0 或正数；不填就留空。"),
    ("effective_processing_hours", float("inf"), False, "有效加工小时请填 0 或正数；不填就留空。"),
    ("effective_processing_hours", float(1 << 53), False, "有效加工小时请填 0 或正数；不填就留空。"),
    ("completed_quantity", 0, True, None),
    ("completed_quantity", 120, True, None),
    ("completed_quantity", -1, False, "完成数量请填 0 或正整数；不填就留空。"),
    ("completed_quantity", 1.5, False, "完成数量请填 0 或正整数；不填就留空。"),
    ("completed_quantity", True, False, "完成数量请填 0 或正整数；不填就留空。"),
    ("completed_quantity", 1 << 53, False, "完成数量请填 0 或正整数；不填就留空。"),
])
def test_report_input_admits_the_same_number_domain_the_readers_accept(key, value, accepted, message):
    if accepted:
        assert normalize_report_input("create", {key: value})[key] == value
        return
    with pytest.raises(WorkbenchCommandRejected) as exc_info:
        normalize_report_input("create", {key: value})
    assert (exc_info.value.code, exc_info.value.status, str(exc_info.value)) == ("invalid_input", 422, message)


@pytest.mark.parametrize("bad_char", ["\x00", "\x07", "\x1f", "\ufffe", "\uffff"])
def test_report_input_and_xlsx_codec_reject_illegal_xml_characters(bad_char):
    with pytest.raises(WorkbenchCommandRejected):
        normalize_report_input(
            "create",
            {
                "completed_quantity": 1,
                "remark": f"bad{bad_char}text",
            },
        )
    with pytest.raises(WorkbenchCommandRejected):
        encode_reports([_sample_row(remark=f"bad{bad_char}text")], summaries=[], metadata=[])
    with pytest.raises(WorkbenchCommandRejected):
        encode_reports([_sample_row()], summaries=[[f"bad{bad_char}summary"]], metadata=[])
    with pytest.raises(WorkbenchCommandRejected):
        encode_reports([_sample_row()], summaries=[], metadata=[[f"bad{bad_char}meta"]])


def test_encode_reports_rejects_oversized_auxiliary_sheet_cells():
    oversized = "a" * 32768
    with pytest.raises(WorkbenchCommandRejected):
        encode_reports([_sample_row()], summaries=[[oversized]], metadata=[])
    with pytest.raises(WorkbenchCommandRejected):
        encode_reports([_sample_row()], summaries=[], metadata=[[oversized]])


def test_decode_reports_rejects_shared_strings_with_illegal_xml_char():
    xlsx = encode_reports([_sample_row()], summaries=[], metadata=[])
    source = BytesIO(xlsx)
    target = BytesIO()
    with ZipFile(source, "r") as zin, ZipFile(target, "w", ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            zout.writestr(item, zin.read(item.filename))
        zout.writestr(
            "xl/sharedStrings.xml",
            (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                "<si><t>bad\ufffetext</t></si></sst>"
            ).encode("utf-8"),
        )
    with pytest.raises(WorkbenchCommandRejected) as exc_info:
        decode_reports(target.getvalue())
    assert exc_info.value.code == "invalid_input"
    assert exc_info.value.status == 422


def test_decode_reports_rejects_alternate_workbook_part_in_content_types():
    xlsx = encode_reports([_sample_row()], summaries=[], metadata=[])
    source = BytesIO(xlsx)
    target = BytesIO()
    with ZipFile(source, "r") as zin, ZipFile(target, "w", ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "[Content_Types].xml":
                xml_text = data.decode("utf-8").replace(
                    'PartName="/xl/workbook.xml"',
                    'PartName="/xl/altWorkbook.xml"',
                )
                data = xml_text.encode("utf-8")
            zout.writestr(item, data)
        zout.writestr("xl/altWorkbook.xml", zin.read("xl/workbook.xml"))
    with pytest.raises(WorkbenchCommandRejected) as exc_info:
        decode_reports(target.getvalue())
    assert exc_info.value.code == "invalid_input"
    assert exc_info.value.status == 422


@pytest.mark.parametrize(
    "styles_xml",
    [
        (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<fills count="1"><fill/></fills>'
            "</styleSheet>"
        ),
        (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellStyles count="1"><cellStyle name="Normal" xfId="99" builtinId="0"/></cellStyles>'
            "</styleSheet>"
        ),
    ],
)
def test_decode_reports_rejects_malformed_stylesheet_xml(styles_xml):
    xlsx = encode_reports([_sample_row()], summaries=[], metadata=[])
    source = BytesIO(xlsx)
    target = BytesIO()
    with ZipFile(source, "r") as zin, ZipFile(target, "w", ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = styles_xml.encode("utf-8") if item.filename == "xl/styles.xml" else zin.read(item.filename)
            zout.writestr(item, data)
    with pytest.raises(WorkbenchCommandRejected) as exc_info:
        decode_reports(target.getvalue())
    assert exc_info.value.code == "invalid_input"
    assert exc_info.value.status == 422


@pytest.mark.parametrize("raw_zero", ["-0", "-0.0"])
def test_decode_reports_accepts_negative_raw_zeros(raw_zero):
    patched = _percent_xlsx_with_raw_d2_and_g2(raw_zero, raw_zero)
    rows = decode_reports(patched)
    assert len(rows) == 1
    assert rows[0]["errors"] == []
    assert rows[0]["values"]["completed_quantity"] == 0
    assert rows[0]["values"]["effective_processing_hours"] == 0.0


def test_decode_reports_rejects_duplicate_sheets_element_in_workbook():
    xlsx = encode_reports([_sample_row()], summaries=[], metadata=[])
    source = BytesIO(xlsx)
    target = BytesIO()
    with ZipFile(source, "r") as zin, ZipFile(target, "w", ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/workbook.xml":
                xml_text = data.decode("utf-8").replace(
                    "</sheets>",
                    '</sheets><sheets><sheet name="Alt" sheetId="99" r:id="rId2"/></sheets>',
                )
                data = xml_text.encode("utf-8")
            zout.writestr(item, data)
    with pytest.raises(WorkbenchCommandRejected) as exc_info:
        decode_reports(target.getvalue())
    assert exc_info.value.code == "invalid_input"
    assert exc_info.value.status == 422


@pytest.mark.parametrize(
    ("sheet_patch", "expected_message"),
    [
        (
            lambda xml_text: xml_text.replace(
                "</sheetData>",
                '</sheetData><mergeCells count="1"><mergeCell ref="A1:B1"/></mergeCells>',
                1,
            ),
            "第一张报工记录表里不能有合并单元格。",
        ),
        (
            lambda xml_text: xml_text.replace(
                "</sheetData>",
                '<row r="5002"><c r="A5002" t="inlineStr"><is><t>R-5002</t></is></c></row></sheetData>',
                1,
            ),
            "最多允许 5000 行，且原始行号不能重复或倒序。",
        ),
    ],
)
def test_decode_reports_validates_first_sheet_even_when_renamed_to_non_xml_extension(
    sheet_patch, expected_message
):
    xlsx = encode_reports([_sample_row()], summaries=[], metadata=[])
    source = BytesIO(xlsx)
    target = BytesIO()
    with ZipFile(source, "r") as zin, ZipFile(target, "w", ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "[Content_Types].xml":
                data = (
                    data.decode("utf-8")
                    .replace("/xl/worksheets/sheet1.xml", "/xl/worksheets/sheet1.bin")
                    .encode("utf-8")
                )
                zout.writestr(item, data)
            elif item.filename == "xl/_rels/workbook.xml.rels":
                data = (
                    data.decode("utf-8")
                    .replace("worksheets/sheet1.xml", "worksheets/sheet1.bin")
                    .encode("utf-8")
                )
                zout.writestr(item, data)
            elif item.filename == "xl/worksheets/sheet1.xml":
                patched_xml = sheet_patch(data.decode("utf-8"))
                zout.writestr("xl/worksheets/sheet1.bin", patched_xml.encode("utf-8"))
            else:
                zout.writestr(item, data)
    with pytest.raises(WorkbenchCommandRejected) as exc_info:
        decode_reports(target.getvalue())
    assert exc_info.value.code == "invalid_input"
    assert exc_info.value.status == 422
    assert str(exc_info.value) == expected_message


def test_decode_reports_enforces_exact_serial_second_tolerance_and_rejects_serial_60_fraction():
    """报工数字时间格：正常整分整秒（含 02:52）零误杀；08:30:00.000040、23:59:59.999960 与 60.9999999998 均报格级错误。"""
    from datetime import datetime
    from typing import Optional

    from openpyxl import load_workbook

    def _with_serial_e2(raw_literal: Optional[str]) -> bytes:
        xlsx = encode_reports([_sample_row()], summaries=[], metadata=[])
        book = load_workbook(BytesIO(xlsx))
        sheet = book.worksheets[0]
        sheet["E2"].value = datetime(2026, 11, 25, 2, 52, 0)
        sheet["E2"].number_format = "yyyy-mm-dd hh:mm:ss"
        out = BytesIO()
        book.save(out)
        book.close()
        if raw_literal is None:
            return out.getvalue()
        target = BytesIO()
        with ZipFile(BytesIO(out.getvalue()), "r") as zin, ZipFile(target, "w", ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "xl/worksheets/sheet1.xml":
                    xml_text = data.decode("utf-8")
                    xml_text, count = re.subn(
                        r'(<c r="E2"[^>]*><v>).*?(</v></c>)',
                        rf"\g<1>{raw_literal}\g<2>",
                        xml_text,
                        count=1,
                    )
                    assert count == 1
                    data = xml_text.encode("utf-8")
                zout.writestr(item, data)
        return target.getvalue()

    [ok_row] = decode_reports(_with_serial_e2(None))
    assert ok_row["errors"] == []
    assert ok_row["values"]["actual_start"] == "2026-11-25T02:52:00"

    # 2026-11-25 08:30:00.000040 与 2026-11-25 23:59:59.999960 均须报格级小数秒错误（绝不 return None）
    for literal in (
        f"{46351 + (8 * 3600 + 30 * 60 + 0.000040) / 86400:.16g}",
        f"{46351 + 86399.999960 / 86400:.16g}",
    ):
        [bad_row] = decode_reports(_with_serial_e2(literal))
        assert "actual_start" not in bad_row["values"]
        assert bad_row["errors"] == [
            {
                "row": 2,
                "field": "actual_start",
                "message": "实际时间最多填到秒，例如 2026-09-13 08:30 或 2026-09-13 08:30:15。",
            }
        ]

    # 1900 纪元下 60.9999999998 必须在舍入前拒绝，绝不进位成 1900-03-01
    [bad_60] = decode_reports(_with_serial_e2("60.9999999998"))
    assert "actual_start" not in bad_60["values"]
    assert bad_60["errors"] == [
        {
            "row": 2,
            "field": "actual_start",
            "message": "Excel 里的日期时间填得不对。",
        }
    ]


def test_hand_typed_bg_x_report_no_is_never_matched_by_blank_excel_import_and_keeps_18_public_keys(field_api):
    """MAJOR-4：用户手填形如 BG-X-<32hex>-2 的单号记录为 report_no_generated=0，后续空单号同内容导入必须新建报工，
    不误认回手填单号；自动生成的空单号导入记为 1 且再次空单号重传命中 unchanged；公开 DTO 仍保持 18 键。"""
    from core.models.workbench_execution import SNAPSHOT_KEYS, ProductionReport

    api, case = field_api, field_api.case
    task_ref = case.task(1, case.op_id)
    reading = api.read()
    template = api.client.post(
        BASE + "/files/template",
        json={**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]},
    )
    assert template.status_code == 200
    [tpl_row] = [r["values"] for r in decode_reports(template.data) if r["values"]["task_ref"] == task_ref]

    manual_bg_x = "BG-X-" + "a" * 32 + "-2"
    base_values = dict(
        tpl_row,
        completed_quantity=1,
        actual_start="2026-09-09 08:00:00",
        actual_end="2026-09-09 09:00:00",
        effective_processing_hours=1.0,
        remark="same-content",
    )
    # 1. 手填形如 BG-X-<32hex>-2 的单号导入
    first_bytes = encode_reports([dict(base_values, report_no=manual_bg_x)], summaries=(), metadata=())
    first_preview = success(api.upload(first_bytes, reading))
    assert first_preview["data"]["rows"] == [{"row": 2, "result": "create", "errors": []}]
    assert success(api.client.post(BASE + "/files/confirm", json=api.confirm_body(first_preview)))["result"] == "committed"

    stored = dict(
        case.conn.execute("SELECT report_no, report_no_generated FROM WorkbenchProductionReports").fetchall()
    )
    assert stored == {manual_bg_x: 0}

    # 2. 空单号上传同内容：因原记录是手填（report_no_generated=0），必须新建而非误判 unchanged
    reading2 = api.read()
    blank_bytes = encode_reports([dict(base_values, report_no="")], summaries=(), metadata=())
    second_preview = success(api.upload(blank_bytes, reading2))
    assert second_preview["data"]["rows"] == [{"row": 2, "result": "create", "errors": []}]
    assert success(api.client.post(BASE + "/files/confirm", json=api.confirm_body(second_preview)))["result"] == "committed"

    stored2 = dict(
        case.conn.execute("SELECT report_no, report_no_generated FROM WorkbenchProductionReports").fetchall()
    )
    assert len(stored2) == 2 and stored2[manual_bg_x] == 0
    generated_no = next(no for no in stored2 if no != manual_bg_x)
    assert stored2[generated_no] == 1

    # 3. 再次空单号上传同内容：只匹配到服务端生成的这一条 -> unchanged
    reading3 = api.read()
    third_preview = success(api.upload(blank_bytes, reading3))
    assert third_preview["data"]["rows"] == [{"row": 2, "result": "unchanged", "errors": []}]

    # 4. 表单自动分配单号与表单手填单号均记 0（仅 Excel 文件导入空单号生成通道记 1）；
    # 且公开 DTO 恒为 18 键、不含 report_no_generated、满足 to_dict 往返相等
    form_auto = case.command("create", task_ref, case.values(1))["data"]["rows"][0]
    form_manual = case.command("create", task_ref, case.values(1, report_no="MANUAL-001"))["data"]["rows"][0]
    flags = dict(
        case.conn.execute("SELECT report_no, report_no_generated FROM WorkbenchProductionReports").fetchall()
    )
    assert flags[form_auto["report_no"]] == 0 and flags[form_manual["report_no"]] == 0
    assert len(SNAPSHOT_KEYS[ProductionReport]) == 18 and "report_no_generated" not in SNAPSHOT_KEYS[ProductionReport]
    projection = case.task_projection(task_ref)
    for report in projection.reports:
        assert not hasattr(report, "report_no_generated")
        dumped = report.to_dict()
        assert set(dumped) == SNAPSHOT_KEYS[ProductionReport]
        assert ProductionReport(**dumped) == report


def test_public_post_excel_source_auto_number_never_matched_by_blank_xlsx_import(field_api):
    """MAJOR-1：公开 POST /reports 传 source='excel' 且不填单号自动生成 BG-00000001 时记 report_no_generated=0，
    后续上传同内容空单号 XLSX 必须预检为 create 并新建第 2 条报工，绝不误认回 BG-00000001。"""
    api, case = field_api, field_api.case
    task_ref = case.task(1, case.op_id)
    reading = api.read()
    template = api.client.post(
        BASE + "/files/template",
        json={**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]},
    )
    assert template.status_code == 200
    [tpl_row] = [r["values"] for r in decode_reports(template.data) if r["values"]["task_ref"] == task_ref]

    # 1. 通过公开 POST /tasks/<task_ref>/reports 传 source='excel' 且省略单号
    created = api.create(
        {
            "source": "excel",
            "completed_quantity": 1,
            "actual_start": "2026-09-09T08:00:00",
            "actual_end": "2026-09-09T09:00:00",
            "effective_processing_hours": 1.0,
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
            "remark": "same-content-post-excel",
            "declared_operator": "张三",
        }
    )
    post_report_no = created["data"]["rows"][0]["report_no"]
    assert post_report_no == "BG-00000001"

    # 2. 上传同内容空单号 XLSX：必须预检为 create，确认后库内 2 条且标志分别为 0 与 1
    reading2 = api.read()
    blank_row = dict(
        tpl_row,
        report_no="",
        completed_quantity=1,
        actual_start="2026-09-09 08:00:00",
        actual_end="2026-09-09 09:00:00",
        effective_processing_hours=1.0,
        remark="same-content-post-excel",
    )
    preview = success(api.upload(encode_reports([blank_row], summaries=(), metadata=()), reading2))
    assert preview["data"]["rows"] == [{"row": 2, "result": "create", "errors": []}]
    confirmed = success(api.client.post(BASE + "/files/confirm", json=api.confirm_body(preview)))
    assert confirmed["result"] == "committed"

    flags = dict(
        case.conn.execute("SELECT report_no, report_no_generated FROM WorkbenchProductionReports").fetchall()
    )
    assert len(flags) == 2
    assert flags[post_report_no] == 0
    xlsx_report_no = next(no for no in flags if no != post_report_no)
    assert flags[xlsx_report_no] == 1


def test_decode_reports_narrows_xlsx_read_errors_and_reads_styles_on_demand(monkeypatch):
    """OD-13：损坏样式索引按 422 读不开拒绝；内部业务解析抛出的 ValueError 原样上抛不被吞成 422；文本/表头格不读样式。"""
    from openpyxl import load_workbook

    from core.services.workbench.execution import field_report_files_codec as codec

    # 1. 纯文本行（导出格式）：绝不调用 cell_number_format
    plain_xlsx = encode_reports([_sample_row()], summaries=[], metadata=[])
    style_calls = []
    orig_fmt = codec.cell_number_format

    def tracked_fmt(cell):
        style_calls.append(cell.coordinate)
        return orig_fmt(cell)

    monkeypatch.setattr(codec, "cell_number_format", tracked_fmt)
    rows = decode_reports(plain_xlsx)
    assert len(rows) == 1 and rows[0]["errors"] == []
    assert style_calls == []

    # 2. 数字格样式索引损坏 -> 整文件 422 读不开
    monkeypatch.setattr(codec, "cell_number_format", orig_fmt)
    book = load_workbook(BytesIO(plain_xlsx))
    book.worksheets[0]["D2"].value = 2
    book.worksheets[0]["D2"].number_format = "0"
    numeric_buf = BytesIO()
    book.save(numeric_buf)
    book.close()

    corrupt_buf = BytesIO()
    with ZipFile(BytesIO(numeric_buf.getvalue()), "r") as zin, ZipFile(corrupt_buf, "w", ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                xml_text, count = re.subn(r'(<c r="D2"[^>]*\bs=")\d+(")', r"\g<1>999\g<2>", data.decode("utf-8"), count=1)
                assert count == 1
                data = xml_text.encode("utf-8")
            zout.writestr(item, data)

    with pytest.raises(WorkbenchCommandRejected) as corrupt_exc:
        decode_reports(corrupt_buf.getvalue())
    assert corrupt_exc.value.status == 422 and "读不开" in str(corrupt_exc.value)

    # 3. 内部解码函数抛出 ValueError 不被吞成 422“文件读不开”
    monkeypatch.setattr(
        codec,
        "serial_datetime_kind",
        lambda *_a, **_kw: (_ for _ in ()).throw(ValueError("internal-codec-bug")),
    )
    with pytest.raises(ValueError, match="internal-codec-bug"):
        decode_reports(numeric_buf.getvalue())


def test_field_report_mixed_explicit_and_blank_rows_scans_task_reports_once(field_api, monkeypatch):
    """OD 21/22/23：未入库模板空行在读快照预分类阶段直接判 blank；仅含空单号填写行的目标任务单次轻读交付内容索引，纯显式单号任务跳过。"""
    from core.services.workbench.execution import field_workspace as ws_mod

    api, case = field_api, field_api.case
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',10)")
    b2_op_id = case.op("B2-OP1", batch="B2")
    publish_official_plan(case.conn, 2, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": END},
        {"op_id": b2_op_id, "machine_id": "M1", "operator_id": "O1", "start_time": END, "end_time": "2026-09-09T12:00:00"},
    ])
    case.conn.commit()
    task_ref = case.task(2, case.op_id)
    b2_task_ref = case.task(2, b2_op_id)
    b1_op_ref = case.ledger.repo.task_headers([task_ref])[task_ref]["operation_ref"]
    reading = api.read()
    gen_calls = []
    orig_gen = ws_mod.generated_report_content_index

    def tracked_gen(facts, op_ref):
        gen_calls.append(op_ref)
        return orig_gen(facts, op_ref)

    monkeypatch.setattr(ws_mod, "generated_report_content_index", tracked_gen)

    # 模板下载与文件导出均跳过 generated_report_content_index 构造
    template = api.client.post(
        BASE + "/files/template",
        json={**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]},
    )
    assert template.status_code == 200 and gen_calls == []
    exported = api.client.post(
        BASE + "/files/export",
        json={**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]},
    )
    assert exported.status_code == 200 and gen_calls == []
    tpl_by_task = {r["values"]["task_ref"]: r["values"] for r in decode_reports(template.data)}
    tpl_row = tpl_by_task[task_ref]
    b2_tpl_row = tpl_by_task[b2_task_ref]

    # 先通过空单号导入建 1 条系统生成单号的报工
    first_row = dict(
        tpl_row,
        report_no="",
        completed_quantity=1,
        actual_start="2026-09-09 08:00:00",
        actual_end="2026-09-09 09:00:00",
        effective_processing_hours=1.0,
        remark="generated-row",
    )
    p1 = success(api.upload(encode_reports([first_row], summaries=(), metadata=()), reading))
    assert gen_calls == [b1_op_ref]
    assert success(api.client.post(BASE + "/files/confirm", json=api.confirm_body(p1)))["result"] == "committed"

    reading2 = api.read()
    number_only = dict(
        tpl_row,
        report_no="BG-NEW-EMPTY-ONLY",
        completed_quantity="",
        actual_start="",
        actual_end="",
        effective_processing_hours="",
        machine_label="",
        operator_label="",
        remark="",
    )
    b2_explicit = dict(
        b2_tpl_row,
        report_no="BG-B2-EXPLICIT-ONLY",
        completed_quantity=1,
        actual_start="2026-09-09 10:00:00",
        actual_end="2026-09-09 11:00:00",
        effective_processing_hours=1.0,
        remark="b2-explicit",
    )
    # 1. 跨任务混合文件：未入库单号空行在预分类直接判 blank；仅含空单号行的任务 B1 轻读 1 次，纯显式单号任务 B2 完全跳过
    gen_calls.clear()
    mixed_bytes = encode_reports([number_only, first_row, b2_explicit], summaries=(), metadata=())
    p2 = success(api.upload(mixed_bytes, reading2))
    assert p2["data"]["rows"] == [
        {"row": 2, "result": "blank", "errors": []},
        {"row": 3, "result": "unchanged", "errors": []},
        {"row": 4, "result": "create", "errors": []},
    ]
    assert gen_calls == [b1_op_ref]

    # 2. 纯空单号文件：仅对 B1 轻读 1 次
    gen_calls.clear()
    p_blank_only = success(api.upload(encode_reports([first_row], summaries=(), metadata=()), reading2))
    assert p_blank_only["data"]["rows"] == [{"row": 2, "result": "unchanged", "errors": []}]
    assert gen_calls == [b1_op_ref]

    # 3. 纯未入库单号空行 / 纯显式单号填写行：完全跳过 generated_report_content_index
    gen_calls.clear()
    p_num_only = success(api.upload(encode_reports([number_only], summaries=(), metadata=()), reading2))
    assert p_num_only["data"]["rows"] == [{"row": 2, "result": "blank", "errors": []}]
    assert gen_calls == []

    explicit_filled = dict(first_row, report_no="BG-EXPLICIT-SKIP-GEN")
    p_explicit = success(api.upload(encode_reports([explicit_filled], summaries=(), metadata=()), reading2))
    assert p_explicit["data"]["rows"] == [{"row": 2, "result": "create", "errors": []}]
    assert gen_calls == []


def test_out_of_scope_untouched_template_row_is_ignored_as_blank_and_allows_confirm(field_api):
    """MINOR-1：下载含 B1+B2 的模板后仅填 B1，界面筛选到 B1 上传时 B2 的未填模板行（带预填 BG-T-*）
    直接判为 blank 放行并可确认落库；若 B2 的单号已入库则仍按范围外拒绝。"""
    api, case = field_api, field_api.case
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',10)")
    b2_op_id = case.op("B2-OP1", batch="B2")
    publish_official_plan(case.conn, 2, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": END},
        {"op_id": b2_op_id, "machine_id": "M1", "operator_id": "O1", "start_time": END, "end_time": "2026-09-09T12:00:00"},
    ])
    case.conn.commit()
    b1_task_ref = case.task(2, case.op_id)
    b2_task_ref = case.task(2, b2_op_id)

    # 1. 在全范围下载模板（同时包含 B1 与 B2，均带预填 BG-T-* 与计划设备人员）
    all_reading = api.read()
    template = api.client.post(
        BASE + "/files/template",
        json={**all_reading["data"]["scope"], "snapshot_ref": all_reading["meta"]["snapshot_ref"]},
    )
    assert template.status_code == 200
    tpl_by_task = {row["values"]["task_ref"]: row["values"] for row in decode_reports(template.data)}
    assert set(tpl_by_task) == {b1_task_ref, b2_task_ref}
    assert tpl_by_task[b2_task_ref]["report_no"].startswith("BG-T-")

    # 2. 只填写 B1 行，B2 模板行原样留空（含预填 BG-T-* 与设备人员）
    filled_b1 = dict(
        tpl_by_task[b1_task_ref],
        completed_quantity=4,
        actual_start="2026-09-09 08:00:00",
        actual_end="2026-09-09 09:00:00",
        effective_processing_hours=1.0,
    )
    untouched_b2 = dict(tpl_by_task[b2_task_ref])
    upload_bytes = encode_reports([filled_b1, untouched_b2], summaries=(), metadata=())

    # 3. 界面筛选到 B1 范围上传预检与确认：B2 未填模板行直接标 blank，can_confirm=True 并落库
    b1_reading = api.read(batch_ids=["B1"])
    preview = success(api.upload(upload_bytes, b1_reading))
    assert preview["data"]["can_confirm"] is True
    assert preview["data"]["summary"] == {"total": 2, "blank": 1, "rejected": 0, "changed": 1, "unchanged": 0}
    assert preview["data"]["rows"] == [
        {"row": 2, "result": "create", "errors": []},
        {"row": 3, "result": "blank", "errors": []},
    ]
    confirmed = success(api.client.post(BASE + "/files/confirm", json=api.confirm_body(preview)))
    assert confirmed["result"] == "committed"

    tasks_after = {task["task_ref"]: task for task in api.read()["data"]["tasks"]}
    assert tasks_after[b1_task_ref]["execution"]["known_completed_quantity"] == 4
    assert tasks_after[b2_task_ref]["execution"]["reports"] == []

    # 4. 对照保护：若 B2 的显式单号在库内已存在（即使该行未填数量/时间/工时/备注），在 B1 范围下仍按范围外拒绝
    b2_saved = case.command("create", b2_task_ref, case.values(2))["data"]["rows"][0]
    b1_reading_after = api.read(batch_ids=["B1"])
    persisted_b2_blank_row = dict(untouched_b2, report_no=b2_saved["report_no"])
    rejected_preview = success(
        api.upload(encode_reports([persisted_b2_blank_row], summaries=(), metadata=()), b1_reading_after)
    )
    assert rejected_preview["data"]["can_confirm"] is False
    assert rejected_preview["data"]["rows"][0]["result"] == "rejected"
    assert rejected_preview["data"]["rows"][0]["errors"][0]["code"] == "invalid_input"

    # 5. 行序无关保护：未填行与已填行共用同一新单号时，无论未填行在前或在后，都双双进入准入而非静默吞为 blank
    shared_no = "BG-T-SHARED-DUP-ORDER"
    unfilled_same_no = dict(untouched_b2, report_no=shared_no)
    filled_same_no = dict(filled_b1, report_no=shared_no)
    all_reading_after = api.read()
    for rows_order, unfilled_idx in (
        ([unfilled_same_no, filled_same_no], 0),
        ([filled_same_no, unfilled_same_no], 1),
    ):
        dup_bytes = encode_reports(rows_order, summaries=(), metadata=())
        for scope_reading in (b1_reading_after, all_reading_after):
            dup_preview = success(api.upload(dup_bytes, scope_reading))
            assert dup_preview["data"]["can_confirm"] is False
            assert dup_preview["data"]["summary"]["blank"] == 0
            assert dup_preview["data"]["summary"]["rejected"] == 1
            assert dup_preview["data"]["rows"][unfilled_idx]["result"] == "rejected"
            assert dup_preview["data"]["rows"][unfilled_idx]["errors"]


def test_xlsx_voided_report_with_deleted_machine_still_rejects_report_voided(field_api):
    """M3：XLSX 行引用同工序已撤销单号且携带已被删除的旧设备名时，优先按 report_voided 拒绝而非 invalid_input。"""
    api, case = field_api, field_api.case
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M_DEL','旧车床')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M_DEL','T1')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M_DEL')")
    case.conn.commit()
    task_ref = case.task(1, case.op_id)

    created = case.command(
        "create",
        task_ref,
        case.values(
            2,
            source="excel",
            report_no="BG-VOID-XLSX-DEL-01",
            actual_machine_ref=case.ref("machine", "M_DEL"),
        ),
    )
    assert created["result"] == "committed"
    report_row = created["data"]["rows"][0]

    reading_before = api.read()
    exported = api.client.post(
        BASE + "/files/export",
        json={**reading_before["data"]["scope"], "snapshot_ref": reading_before["meta"]["snapshot_ref"]},
    )
    assert exported.status_code == 200
    exported_rows = [row["values"] for row in decode_reports(exported.data)]
    assert len(exported_rows) == 1 and exported_rows[0]["report_no"] == "BG-VOID-XLSX-DEL-01"

    voided = case.command(
        "report_void",
        report_row["report_ref"],
        {"original_revision_ref": report_row["revision_ref"], "reason": "撤销后删设备", "declared_operator": "张三"},
    )
    assert voided["result"] == "committed"
    case.conn.execute("DELETE FROM OperatorMachine WHERE machine_id='M_DEL'")
    case.conn.execute("DELETE FROM MachineOpTypes WHERE machine_id='M_DEL'")
    case.conn.execute("DELETE FROM Machines WHERE machine_id='M_DEL'")
    case.conn.commit()

    upload_bytes = encode_reports([dict(exported_rows[0], remark="重传已撤销行")], summaries=(), metadata=())
    reading_after = api.read()
    preview = success(api.upload(upload_bytes, reading_after))
    assert preview["data"]["can_confirm"] is False
    assert preview["data"]["rows"][0]["result"] == "rejected"
    assert preview["data"]["rows"][0]["errors"][0]["code"] == "report_voided"


def test_field_report_and_issue_xlsx_preserve_cr_and_crlf_without_false_conflict(field_api):
    """R1-MAJ-1 + R3-OD-5：报工导出与问题导出保留 CRLF 与单独 CR；裸 CR XML 归档经 preserve_xlsx_archive_carriage_returns 改写后回读一致。"""
    import openpyxl

    from core.services.common.excel_templates import preserve_xlsx_archive_carriage_returns
    from core.services.workbench.execution.field_report_files_codec import encode_issues

    api, case = field_api, field_api.case
    task_ref = case.task(1, case.op_id)
    cr_remark = "正常\r\n换行\r单回车"

    created = case.command(
        "create",
        task_ref,
        case.values(
            1,
            source="manual",
            report_no="BG-CR-KEEP-01",
            remark=cr_remark,
        ),
    )
    assert created["result"] == "committed"

    reading = api.read()
    exported = api.client.post(
        BASE + "/files/export",
        json={**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]},
    )
    assert exported.status_code == 200
    decoded_rows = [row["values"] for row in decode_reports(exported.data)]
    assert len(decoded_rows) == 1
    assert decoded_rows[0]["remark"] == cr_remark

    # 构造含裸 \r 的报工 XLSX XML 归档字节，直接覆盖 preserve_xlsx_archive_carriage_returns 改写分支并验证 decode_reports 保真。
    bare_buf = BytesIO()
    bare_parts = []
    with ZipFile(BytesIO(exported.data), "r") as zin, ZipFile(bare_buf, "w", ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            raw_part = zin.read(item.filename)
            if item.filename in ("xl/sharedStrings.xml", "xl/worksheets/sheet1.xml"):
                raw_part = raw_part.replace(b"_x000D_", b"\r").replace(b"&#13;", b"\r").replace(b"&#xD;", b"\r")
                if b"\r" in raw_part:
                    bare_parts.append(item.filename)
            zout.writestr(item, raw_part)
    assert bare_parts
    rewritten_export = preserve_xlsx_archive_carriage_returns(bare_buf.getvalue())
    assert preserve_xlsx_archive_carriage_returns(rewritten_export) is rewritten_export
    assert [row["values"]["remark"] for row in decode_reports(rewritten_export)] == [cr_remark]

    supplement_row = dict(
        decoded_rows[0],
        report_no="BG-CR-KEEP-02",
        completed_quantity=1,
        actual_start="2026-09-09 09:00:00",
        actual_end="2026-09-09 10:00:00",
        effective_processing_hours=1.0,
        remark="补录\r\n第二条\r单回车",
    )
    reupload_bytes = encode_reports(
        [decoded_rows[0], supplement_row],
        summaries=[["汇总说明", cr_remark]],
        metadata=[["录入备注", cr_remark]],
    )
    wb = openpyxl.load_workbook(BytesIO(reupload_bytes), data_only=False)
    try:
        assert wb["工序汇总"]["B1"].value == cr_remark
        assert wb["录入信息"]["B1"].value == cr_remark
        assert "填写说明" in wb.sheetnames
    finally:
        wb.close()

    preview = success(api.upload(reupload_bytes, reading))
    assert preview["data"]["can_confirm"] is True
    assert preview["data"]["rows"] == [
        {"row": 2, "result": "unchanged", "errors": []},
        {"row": 3, "result": "create", "errors": []},
    ]
    confirmed = success(api.client.post(BASE + "/files/confirm", json=api.confirm_body(preview)))
    assert confirmed["result"] == "committed"
    remarks_by_no = {
        r["report_no"]: r["remark"]
        for r in api.read()["data"]["tasks"][0]["execution"]["reports"]
    }
    assert remarks_by_no == {
        "BG-CR-KEEP-01": cr_remark,
        "BG-CR-KEEP-02": "补录\r\n第二条\r单回车",
    }

    issue_bytes = encode_issues(
        [{"row": 2, "errors": [{"message": cr_remark, "conflicts": []}]}]
    )
    issue_wb = openpyxl.load_workbook(BytesIO(issue_bytes), data_only=False)
    try:
        assert issue_wb["导入问题"]["B2"].value == cr_remark
    finally:
        issue_wb.close()


def test_field_export_and_template_enforce_row_limit_before_resource_codes_and_workbook(field_api, monkeypatch):
    """R3-MIN-4b：报工导出与分次报工模板在读出任务行后前置核对 ROW_LIMIT，超限时免调台账加载/资源编码/XLSX 编码直接 422。"""
    from core.services.workbench.execution import field_report_files as report_files_mod
    from core.services.workbench.execution.field_workspace import FieldWorkspaceService
    from core.services.workbench.execution.ledger import ExecutionLedgerService
    from web.routes.workbench import execution_files as execution_files_route

    api, case = field_api, field_api.case
    op2 = case.op(seq=2, code="B1_02")
    publish_official_plan(
        case.conn,
        2,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": END},
            {"op_id": op2, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": END},
        ],
    )
    case.conn.commit()
    task1 = case.task(2, case.op_id)
    # 在 task1 上建 2 条缺 actual_start 的报工（active_report_count=2，且触发模板展开 2 条待补齐报工行）。
    for idx in (1, 2):
        res = case.command(
            "create",
            task1,
            case.values(
                1,
                source="manual",
                report_no=f"BG-LIM-0{idx}",
                actual_start=None,
                effective_processing_hours=None,
            ),
        )
        assert res["result"] == "committed", res

    reading = api.read()
    body = {**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]}

    from data.repositories.workbench_field_query_repo import WorkbenchFieldQueryRepository

    # 1) 报工导出（template=False）：rep_cnt 累加为 2 > ROW_LIMIT(1)，在 field_file_task_rows / ledger.load / file_resource_codes / download 前即刻 422（零排序、零拉行）。
    with monkeypatch.context() as mp_exp:
        mp_exp.setattr(execution_files_route, "ROW_LIMIT", 1)
        mp_exp.setattr(
            WorkbenchFieldQueryRepository,
            "field_file_task_rows",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("报工导出超限不应拉取或排序任务行")),
        )
        mp_exp.setattr(
            ExecutionLedgerService,
            "load",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("报工导出超限不应加载完整台账")),
        )
        mp_exp.setattr(
            FieldWorkspaceService,
            "file_resource_codes",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("报工导出超限不应查询 file_resource_codes")),
        )
        mp_exp.setattr(
            report_files_mod.FieldReportFileService,
            "download",
            staticmethod(lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("报工导出超限不应进入工作簿组装"))),
        )
        exp_over = api.client.post(BASE + "/files/export", json=body)
    assert exp_over.status_code == 422
    assert exp_over.get_json()["error"]["message"] == "导出超过 5000 行，请缩小筛选范围。"

    # 2) 模板下载（template=True）未完成任务数 2 > ROW_LIMIT(1)：在 field_file_task_rows / incomplete_template_reports / file_resource_codes 前短路拒绝（零排序、零拉行）。
    with monkeypatch.context() as mp_tpl_tasks:
        mp_tpl_tasks.setattr(execution_files_route, "ROW_LIMIT", 1)
        mp_tpl_tasks.setattr(
            WorkbenchFieldQueryRepository,
            "field_file_task_rows",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("未完成任务数超限不应拉取或排序任务行")),
        )
        mp_tpl_tasks.setattr(
            WorkbenchFieldQueryRepository,
            "incomplete_template_reports",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("模板超限不应读取缺项报工行")),
        )
        mp_tpl_tasks.setattr(
            ExecutionLedgerService,
            "load",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("模板下载不应加载台账")),
        )
        mp_tpl_tasks.setattr(
            FieldWorkspaceService,
            "file_resource_codes",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("模板超限不应查询 file_resource_codes")),
        )
        tpl_over_tasks = api.client.post(BASE + "/files/template", json=body)
    assert tpl_over_tasks.status_code == 422
    assert tpl_over_tasks.get_json()["error"]["message"] == "导出超过 5000 行，请缩小筛选范围。"

    # 3) 模板下载（template=True）未完成任务数 2 <= ROW_LIMIT(2)，但模板精确聚合总行数 3 > ROW_LIMIT(2)：
    # 仍在 export_template_counts 后零拉行、零排序直接 422！
    with monkeypatch.context() as mp_tpl_rows:
        mp_tpl_rows.setattr(execution_files_route, "ROW_LIMIT", 2)
        mp_tpl_rows.setattr(
            WorkbenchFieldQueryRepository,
            "field_file_task_rows",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("模板总行数超限不应拉取或排序任务行")),
        )
        mp_tpl_rows.setattr(
            WorkbenchFieldQueryRepository,
            "incomplete_template_reports",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("模板总行数超限不应拉取缺项报工行")),
        )
        mp_tpl_rows.setattr(
            FieldWorkspaceService,
            "file_resource_codes",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("模板展开超限不应查询 file_resource_codes")),
        )
        mp_tpl_rows.setattr(
            report_files_mod.FieldReportFileService,
            "download",
            staticmethod(lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("模板展开超限不应进入工作簿组装"))),
        )
        tpl_over_rows = api.client.post(BASE + "/files/template", json=body)
    assert tpl_over_rows.status_code == 422
    assert tpl_over_rows.get_json()["error"]["message"] == "导出超过 5000 行，请缩小筛选范围。"


def test_template_resource_codes_exclude_unexported_historical_partial_report_resources(field_api, monkeypatch):
    """R4-OD-14：计划用 M1/O1、已有完整部分报工用 M2/O1 时，分次报工模板只写出预填 M1/O1 的空白行，不查 M2。"""
    from core.services.workbench.execution.ledger import ExecutionLedgerService

    api, case = field_api, field_api.case
    case.conn.execute("INSERT INTO Machines(machine_id, name) VALUES ('M2', 'Second Lathe')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M2', 'T1')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id, machine_id) VALUES ('O1', 'M2')")
    case.conn.commit()
    m1_ref = case.ref("machine", "M1")
    m2_ref = case.ref("machine", "M2")
    o1_ref = case.ref("operator", "O1")
    task1 = case.task(1, case.op_id)
    partial_complete_fields = case.command(
        "create",
        task1,
        case.values(1, source="manual", report_no="BG-PARTIAL-M2", actual_machine_ref=m2_ref),
    )
    assert partial_complete_fields["result"] == "committed", partial_complete_fields

    queried_refs = []
    orig_resources = ExecutionLedgerService.resources
    reading = api.read()
    body = {**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]}
    with monkeypatch.context() as mp:
        mp.setattr(
            ExecutionLedgerService,
            "resources",
            lambda self, scope, refs: (queried_refs.append(set(refs)), orig_resources(self, scope, refs))[1],
        )
        resp = api.client.post(BASE + "/files/template", json=body)
    assert resp.status_code == 200
    assert queried_refs == [{m1_ref, o1_ref}]
    assert m2_ref not in queried_refs[0]


def test_template_1000_incomplete_ops_with_51_complete_reports_each_returns_200_zero_report_table_reads(
    field_api, monkeypatch
):
    """R6-MAJ-2 (1)：1,000 道未完工工序各有 51 条已填齐报工（共 51,000 条 > MAX_FACT_ROWS），
    下载分次报工模板返回 200（精确 1,000 行空白模板行），且零查 WorkbenchProductionReports、零调 ledger.load。"""
    from core.services.workbench.execution.ledger import ExecutionLedgerService
    from data.repositories.workbench_execution_report_repo import WorkbenchExecutionReportRepository

    api, case = field_api, field_api.case
    conn = case.conn
    conn.execute("UPDATE Batches SET quantity = 100 WHERE batch_id = 'B1'")
    extra_op_ids = []
    for seq in range(2, 1001):
        cur = conn.execute(
            "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_id, op_type_name, source, setup_hours, unit_hours) "
            "VALUES (?, 'B1', ?, 'T1', 'Turning', 'internal', 0, 1)",
            (f"B1-OP-{seq:04d}", seq),
        )
        extra_op_ids.append(cur.lastrowid)
    all_op_ids = [case.op_id] + extra_op_ids
    plan_ref = publish_official_plan(
        conn,
        2,
        [
            {"op_id": op_id, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": END}
            for op_id in all_op_ids
        ],
    )
    m1_ref = case.ref("machine", "M1")
    o1_ref = case.ref("operator", "O1")
    sched_rows = conn.execute(
        "SELECT task_ref, operation_ref FROM Schedule WHERE version = 2 ORDER BY seq ASC"
    ).fetchall()
    assert len(sched_rows) == 1000

    report_rows = []
    idx = 0
    for task_ref, op_ref in sched_rows:
        for r_idx in range(51):
            idx += 1
            report_rows.append(
                (
                    f"{idx:048x}",
                    f"BG-FULL-{idx:06d}",
                    0,
                    op_ref,
                    task_ref,
                    plan_ref,
                    "manual",
                    f"2026-09-09T09:{r_idx:02d}:00",
                    f"{idx + 1000000:048x}",
                    1,
                    0,
                    START,
                    END,
                    1,
                    "1",
                    m1_ref,
                    o1_ref,
                    "",
                    "tester",
                    "张三",
                )
            )
    conn.executemany(
        """INSERT INTO WorkbenchProductionReports (
            report_ref, report_no, report_no_generated, operation_ref,
            recorded_against_task_ref, recorded_against_plan_ref, source, recorded_at,
            current_revision_ref, revision_count, voided,
            actual_start, actual_end, completed_quantity, effective_processing_hours,
            actual_machine_ref, actual_operator_ref, remark,
            current_local_operator, current_declared_operator
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        report_rows,
    )
    WorkbenchExecutionReportRepository(conn)._sync_operation_states([op_ref for _, op_ref in sched_rows])
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM WorkbenchProductionReports").fetchone()[0] == 51000
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()

    from data.repositories.workbench_field_query_repo import WorkbenchFieldQueryRepository

    reading = api.read()
    body = {**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]}
    api.app.ak_statements.clear()
    with monkeypatch.context() as mp:
        mp.setattr(
            ExecutionLedgerService,
            "load",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("模板下载不应调用 ledger.load")),
        )
        mp.setattr(
            WorkbenchFieldQueryRepository,
            "incomplete_template_reports",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("全填齐报工模板下载不应查询缺项报工明细")),
        )
        tpl_resp = api.client.post(BASE + "/files/template", json=body)
    traced_sql = list(api.app.ak_statements)

    assert tpl_resp.status_code == 200
    assert tpl_resp.headers["X-Workbench-Row-Count"] == "1000"
    decoded = decode_reports(tpl_resp.data)
    assert len(decoded) == 1000
    assert all(row["values"]["report_no"].startswith("BG-T-") for row in decoded)
    assert traced_sql
    count_queries = [
        sql for sql in traced_sql if "OPERATIONEXECUTIONSTATES" in sql.upper() and "COUNT(*)" in sql.upper()
    ]
    assert len(count_queries) == 1, traced_sql
    assert [
        sql
        for sql in traced_sql
        if sql not in count_queries and "WORKBENCHPRODUCTIONREPORTS" in sql.upper()
    ] == [], traced_sql


def test_template_single_op_5001_incomplete_reports_rejects_422_zero_row_fetch(field_api, monkeypatch):
    """R6-MAJ-2 (2)：单工序 5,001 条缺项报工下载分次报工模板返回 422，且零拉取任务行或报工行。"""
    from data.repositories.workbench_execution_report_repo import WorkbenchExecutionReportRepository
    from data.repositories.workbench_field_query_repo import WorkbenchFieldQueryRepository

    api, case = field_api, field_api.case
    conn = case.conn
    conn.execute("UPDATE Batches SET quantity = 10000 WHERE batch_id = 'B1'")
    task_ref = case.task(1, case.op_id)
    plan_ref = case.plan_ref(1)
    op_ref = conn.execute("SELECT operation_ref FROM Schedule WHERE task_ref = ?", (task_ref,)).fetchone()[0]
    m1_ref = case.ref("machine", "M1")
    o1_ref = case.ref("operator", "O1")

    conn.executemany(
        """INSERT INTO WorkbenchProductionReports (
            report_ref, report_no, report_no_generated, operation_ref,
            recorded_against_task_ref, recorded_against_plan_ref, source, recorded_at,
            current_revision_ref, revision_count, voided,
            actual_start, actual_end, completed_quantity, effective_processing_hours,
            actual_machine_ref, actual_operator_ref, remark,
            current_local_operator, current_declared_operator
        ) VALUES (?, ?, 0, ?, ?, ?, 'manual', ?, ?, 1, 0, NULL, ?, 1, NULL, ?, ?, '', 'tester', '张三')""",
        [
            (
                f"{i:048x}",
                f"BG-MISS-{i:05d}",
                op_ref,
                task_ref,
                plan_ref,
                f"2026-09-09T09:{i // 600:02d}:{i % 60:02d}",
                f"{i + 100000:048x}",
                END,
                m1_ref,
                o1_ref,
            )
            for i in range(1, 5002)
        ],
    )
    WorkbenchExecutionReportRepository(conn)._sync_operation_states([op_ref])
    conn.commit()

    reading = api.read()
    body = {**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]}
    with monkeypatch.context() as mp:
        mp.setattr(
            WorkbenchFieldQueryRepository,
            "field_file_task_rows",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("5001 条缺项报工超限不应拉取任务行")),
        )
        mp.setattr(
            WorkbenchFieldQueryRepository,
            "incomplete_template_reports",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("5001 条缺项报工超限不应拉取缺项报工行")),
        )
        resp = api.client.post(BASE + "/files/template", json=body)
    assert resp.status_code == 422
    assert resp.get_json()["error"]["message"] == "导出超过 5000 行，请缩小筛选范围。"


def test_xlsx_single_row_queries_only_referenced_resources_and_reuses_decoded_timestamps(field_api, monkeypatch):
    """R6-OD-19 + R6-OD-20：报工 XLSX 单行仅查命中的设备与人员（不拉全厂无关资源），且预检与确认零二次解析时间。"""
    from datetime import datetime

    from openpyxl import load_workbook

    from core.models import workbench_execution_input as exec_input_mod
    from data.repositories.workbench_field_query_repo import WorkbenchFieldQueryRepository

    api, case = field_api, field_api.case
    conn = case.conn
    conn.executemany(
        "INSERT INTO Machines(machine_id, name) VALUES (?, ?)",
        [(f"M_EXTRA_{i:03d}", f"无关设备{i:03d}") for i in range(50)],
    )
    conn.executemany(
        "INSERT INTO Operators(operator_id, name) VALUES (?, ?)",
        [(f"O_EXTRA_{i:03d}", f"无关人员{i:03d}") for i in range(50)],
    )
    conn.commit()

    task_ref = case.task(1, case.op_id)
    reading = api.read()
    template = api.client.post(
        BASE + "/files/template",
        json={**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]},
    )
    assert template.status_code == 200
    [tpl_row] = [r["values"] for r in decode_reports(template.data) if r["values"]["task_ref"] == task_ref]

    # 混合构造：actual_start 用 Excel 数值日期格，actual_end 用文本时间格
    filled = dict(
        tpl_row,
        completed_quantity=2,
        actual_start="2026-09-09 08:15:00",
        actual_end="2026-09-09 09:45:00",
        effective_processing_hours=1.5,
    )
    wb = load_workbook(BytesIO(encode_reports([filled], summaries=(), metadata=())))
    ws = wb.worksheets[0]
    ws["E2"].value = datetime(2026, 9, 9, 8, 15, 0)
    ws["E2"].number_format = "yyyy-mm-dd hh:mm:ss"
    buf = BytesIO()
    wb.save(buf)
    wb.close()

    resource_batches = []
    orig_resource_rows = WorkbenchFieldQueryRepository.active_resource_index_rows

    def tracked_resource_rows(self, *, machine_terms, operator_terms):
        rows = orig_resource_rows(self, machine_terms=machine_terms, operator_terms=operator_terms)
        resource_batches.append((set(machine_terms), set(operator_terms), len(rows)))
        return rows

    monkeypatch.setattr(WorkbenchFieldQueryRepository, "active_resource_index_rows", tracked_resource_rows)

    # 若 factory_time 未命中解码阶段传入的 parsed_times，会走 _FACTORY_TIME_RE.fullmatch -> 直接抛错证明零二次解析
    with monkeypatch.context() as mp_no_regex:
        mp_no_regex.setattr(
            exec_input_mod,
            "_FACTORY_TIME_RE",
            type(
                "_NoRegexFallback",
                (),
                {
                    "fullmatch": staticmethod(
                        lambda val: (_ for _ in ()).throw(AssertionError(f"时间 {val!r} 未命中 parsed_times 发生二次解析"))
                    )
                },
            )(),
        )

        preview = success(api.upload(buf.getvalue(), reading))
        assert preview["data"]["can_confirm"] is True
        assert preview["data"]["rows"] == [{"row": 2, "result": "create", "errors": []}]
        assert resource_batches == [({"M1"}, {"O1"}, 2)]

        resource_batches.clear()
        confirmed = success(api.client.post(BASE + "/files/confirm", json=api.confirm_body(preview)))
        assert confirmed["result"] == "committed"
        # confirm 复用 retained source（若 write_stamp 未变甚至直接复用 prefetched，prefetch 内同样命中窄资源与 parsed_times）
        assert resource_batches == [({"M1"}, {"O1"}, 2)]

    from core.models.workbench_field_report_source import PreparedFieldReportSource

    built_sources = []
    orig_build = PreparedFieldReportSource.build

    def spy_build(rows, parsed_times):
        src = orig_build(rows, parsed_times)
        built_sources.append(src)
        return src

    monkeypatch.setattr(PreparedFieldReportSource, "build", spy_build)
    saved_report_no = confirmed["data"]["rows"][0]["report_no"]
    after_confirm = api.read()
    remark_only_row = dict(tpl_row, report_no=saved_report_no, remark="补齐既有报工备注")
    remark_preview = success(
        api.upload(encode_reports([remark_only_row], summaries=(), metadata=()), after_confirm)
    )
    assert remark_preview["data"]["can_confirm"] is True
    assert len(built_sources) == 1
    assert built_sources[0]._parsed_times == {} and built_sources[0].parsed_times() == {}


