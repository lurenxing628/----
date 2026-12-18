"""Strict XLSX numeric precision and XML character validation for field report files."""

import csv
import re
from io import BytesIO, StringIO
from typing import Dict
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_execution_input import normalize_report_input
from core.models.workbench_field_report_file import EXPORT_FIELDS, FIELDS
from core.services.workbench.execution.field_report_files_codec import decode_reports, encode_reports
from core.services.workbench.facts.file_source import UNCACHED_FORMULA_MESSAGE
from tests.workbench.batch_support import withdraw_batch
from tests.workbench.execution_ledger_support import END, START, publish_official_plan
from tests.workbench.field_workspace_support import (  # noqa: F401
    BASE,
    _ledger_fixture,
    report_export_row,
    success,
    traced_statements,
)
from tests.workbench.field_workspace_support import field_api as _field_api  # noqa: F401


def _row_outcomes(rows):
    for row in rows:
        delta = row["delta"]
        assert isinstance(delta["fields"], list) and isinstance(delta["summary"], str) and delta["summary"]
    return [{"row": row["row"], "result": row["result"], "errors": row["errors"]} for row in rows]


def _sample_row(**overrides: object) -> Dict[str, object]:
    base: Dict[str, object] = dict.fromkeys(EXPORT_FIELDS, "")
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
        operation_scope="共同工序",
        piece_id="",
        planned_machine_label=None,
        planned_operator_label=None,
    )
    base.update(overrides)
    return base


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

    rows = decode_reports(out.getvalue(), parsed_times={})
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
    [row] = [row['values'] for row in decode_reports(template.data, parsed_times={}) if row['values']['task_ref'] == task_ref]
    filled = report_export_row(
        row,
        actual_start='2026-09-09 10:00',
        actual_end='2026-09-09 12:00',
        effective_processing_hours=2.0,
        machine_label='M1',
        operator_label='O1',
    )
    book = load_workbook(BytesIO(encode_reports([filled], summaries=(), metadata=())))
    book.worksheets[0]['D2'].value = 3000000
    book.worksheets[0]['D2'].number_format = '[<=1000]yyyy-mm-dd;0'
    content = BytesIO()
    book.save(content)
    book.close()

    preview = success(api.upload(content.getvalue()))
    assert _row_outcomes(preview['data']['rows']) == [{'row': 2, 'result': 'create', 'errors': []}]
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
        decode_reports(target.getvalue(), parsed_times={})
    assert exc_info.value.code == "invalid_input"
    assert exc_info.value.status == 422


@pytest.mark.parametrize("key,value,accepted,message", [
    ("effective_processing_hours", 0, True, None),
    ("effective_processing_hours", 12.5, True, None),
    ("effective_processing_hours", -0.5, False, "有效加工小时请填 0 或正数；不填就留空。"),
    ("effective_processing_hours", True, False, "有效加工小时请填 0 或正数；不填就留空。"),
    ("effective_processing_hours", float("inf"), False, "有效加工小时请填 0 或正数；不填就留空。"),
    ("completed_quantity", 0, True, None),
    ("completed_quantity", 120, True, None),
    ("completed_quantity", -1, False, "完成数量请填 0 或正整数；不填就留空。"),
    ("completed_quantity", 1.5, False, "完成数量请填 0 或正整数；不填就留空。"),
    ("completed_quantity", True, False, "完成数量请填 0 或正整数；不填就留空。"),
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
        decode_reports(target.getvalue(), parsed_times={})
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
        decode_reports(target.getvalue(), parsed_times={})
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
        decode_reports(target.getvalue(), parsed_times={})
    assert exc_info.value.code == "invalid_input"
    assert exc_info.value.status == 422


@pytest.mark.parametrize("raw_zero", ["-0", "-0.0"])
def test_decode_reports_accepts_negative_raw_zeros(raw_zero):
    patched = _percent_xlsx_with_raw_d2_and_g2(raw_zero, raw_zero)
    rows = decode_reports(patched, parsed_times={})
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
        decode_reports(target.getvalue(), parsed_times={})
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
        decode_reports(target.getvalue(), parsed_times={})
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

    [ok_row] = decode_reports(_with_serial_e2(None), parsed_times={})
    assert ok_row["errors"] == []
    assert ok_row["values"]["actual_start"] == "2026-11-25T02:52:00"

    # 2026-11-25 08:30:00.000040 与 2026-11-25 23:59:59.999960 均须报格级小数秒错误（绝不 return None）
    for literal in (
        f"{46351 + (8 * 3600 + 30 * 60 + 0.000040) / 86400:.16g}",
        f"{46351 + 86399.999960 / 86400:.16g}",
    ):
        [bad_row] = decode_reports(_with_serial_e2(literal), parsed_times={})
        assert "actual_start" not in bad_row["values"]
        assert bad_row["errors"] == [
            {
                "row": 2,
                "field": "actual_start",
                "message": "实际时间最多填到秒，例如 2026-09-13 08:30 或 2026-09-13 08:30:15。",
            }
        ]

    # 1900 纪元下 60.9999999998 必须在舍入前拒绝，绝不进位成 1900-03-01
    [bad_60] = decode_reports(_with_serial_e2("60.9999999998"), parsed_times={})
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
    不误认回手填单号；自动生成的空单号导入记为 1 且再次空单号重传命中 unchanged；公开 DTO 仍保持 19 键。"""
    from core.models.workbench_execution import SNAPSHOT_KEYS, ProductionReport

    api, case = field_api, field_api.case
    task_ref = case.task(1, case.op_id)
    reading = api.read()
    template = api.client.post(
        BASE + "/files/template",
        json={**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]},
    )
    assert template.status_code == 200
    [tpl_row] = [r["values"] for r in decode_reports(template.data, parsed_times={}) if r["values"]["task_ref"] == task_ref]

    manual_bg_x = "BG-X-" + "a" * 32 + "-2"
    base_values = report_export_row(
        tpl_row,
        completed_quantity=1,
        actual_start="2026-09-09 10:00:00",
        actual_end="2026-09-09 11:00:00",
        effective_processing_hours=1.0,
        remark="same-content",
    )
    # 1. 手填形如 BG-X-<32hex>-2 的单号导入
    first_bytes = encode_reports([dict(base_values, report_no=manual_bg_x)], summaries=(), metadata=())
    first_preview = success(api.upload(first_bytes))
    assert _row_outcomes(first_preview["data"]["rows"]) == [{"row": 2, "result": "create", "errors": []}]
    assert success(api.client.post(BASE + "/files/confirm", json=api.confirm_body(first_preview)))["result"] == "committed"

    stored = dict(
        case.conn.execute("SELECT report_no, report_no_generated FROM WorkbenchProductionReports").fetchall()
    )
    assert stored == {manual_bg_x: 0}

    # 2. 空单号上传同样的数量、工时与备注，接着报下一段（同一道工序的报工时段不能重叠）：因原记录是手填
    # （report_no_generated=0），必须新建而非误判 unchanged
    blank_bytes = encode_reports(
        [dict(base_values, report_no="", actual_start="2026-09-09 11:00:00", actual_end="2026-09-09 12:00:00")],
        summaries=(), metadata=())
    second_preview = success(api.upload(blank_bytes))
    assert _row_outcomes(second_preview["data"]["rows"]) == [{"row": 2, "result": "create", "errors": []}]
    assert success(api.client.post(BASE + "/files/confirm", json=api.confirm_body(second_preview)))["result"] == "committed"

    stored2 = dict(
        case.conn.execute("SELECT report_no, report_no_generated FROM WorkbenchProductionReports").fetchall()
    )
    assert len(stored2) == 2 and stored2[manual_bg_x] == 0
    generated_no = next(no for no in stored2 if no != manual_bg_x)
    assert stored2[generated_no] == 1

    # 3. 再次空单号上传同内容：只匹配到服务端生成的这一条 -> unchanged
    third_preview = success(api.upload(blank_bytes))
    assert _row_outcomes(third_preview["data"]["rows"]) == [{"row": 2, "result": "unchanged", "errors": []}]

    # 4. 表单自动分配单号与表单手填单号均记 0（仅 Excel 文件导入空单号生成通道记 1）；
    # 且公开 DTO 恒为 19 键、不含 report_no_generated、满足 to_dict 往返相等
    form_auto = case.command("create", task_ref, case.values(1))["data"]["rows"][0]
    form_manual = case.command("create", task_ref, case.values(
        1, report_no="MANUAL-001", actual_start="2026-09-09T12:00:00", actual_end="2026-09-09T13:00:00",
        effective_processing_hours=1))["data"]["rows"][0]
    flags = dict(
        case.conn.execute("SELECT report_no, report_no_generated FROM WorkbenchProductionReports").fetchall()
    )
    assert flags[form_auto["report_no"]] == 0 and flags[form_manual["report_no"]] == 0
    assert len(SNAPSHOT_KEYS[ProductionReport]) == 19 and "report_no_generated" not in SNAPSHOT_KEYS[ProductionReport]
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
    [tpl_row] = [r["values"] for r in decode_reports(template.data, parsed_times={}) if r["values"]["task_ref"] == task_ref]

    # 1. 通过公开 POST /tasks/<task_ref>/reports 传 source='excel' 且省略单号；不填完工时间，
    # 同内容的第 2 条才不会因同一道工序的报工时段重叠被拒，留下来的只有“空单号是否误认”这一个问题
    created = api.create(
        {
            "source": "excel",
            "completed_quantity": 1,
            "actual_start": "2026-09-09T08:00:00",
            "actual_end": None,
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
    blank_row = report_export_row(
        tpl_row,
        report_no="",
        completed_quantity=1,
        actual_start="2026-09-09 08:00:00",
        actual_end="",
        effective_processing_hours=1.0,
        remark="same-content-post-excel",
    )
    preview = success(api.upload(encode_reports([blank_row], summaries=(), metadata=())))
    assert _row_outcomes(preview["data"]["rows"]) == [{"row": 2, "result": "create", "errors": []}]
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
    rows = decode_reports(plain_xlsx, parsed_times={})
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
        decode_reports(corrupt_buf.getvalue(), parsed_times={})
    assert corrupt_exc.value.status == 422 and "读不开" in str(corrupt_exc.value)

    # 3. 内部解码函数抛出 ValueError 不被吞成 422“文件读不开”
    monkeypatch.setattr(
        codec,
        "serial_datetime_kind",
        lambda *_a, **_kw: (_ for _ in ()).throw(ValueError("internal-codec-bug")),
    )
    with pytest.raises(ValueError, match="internal-codec-bug"):
        decode_reports(numeric_buf.getvalue(), parsed_times={})


def test_field_report_mixed_explicit_and_blank_rows_scans_task_reports_once(field_api, monkeypatch):
    """OD 21/22/23：未入库模板空行在读快照预分类阶段直接判 blank；仅含空单号填写行的目标任务单次轻读交付内容索引，纯显式单号任务跳过。"""
    from core.services.workbench.execution import field_file_cohort as cohort_mod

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
    orig_gen = cohort_mod.generated_report_content_index

    def tracked_gen(facts, op_ref):
        gen_calls.append(op_ref)
        return orig_gen(facts, op_ref)

    monkeypatch.setattr(cohort_mod, "generated_report_content_index", tracked_gen)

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
    tpl_by_task = {r["values"]["task_ref"]: r["values"] for r in decode_reports(template.data, parsed_times={})}
    tpl_row = tpl_by_task[task_ref]
    b2_tpl_row = tpl_by_task[b2_task_ref]

    # 先通过空单号导入建 1 条系统生成单号的报工
    first_row = report_export_row(
        tpl_row,
        report_no="",
        completed_quantity=1,
        actual_start="2026-09-09 08:00:00",
        actual_end="2026-09-09 09:00:00",
        effective_processing_hours=1.0,
        remark="generated-row",
    )
    p1 = success(api.upload(encode_reports([first_row], summaries=(), metadata=())))
    assert gen_calls == [b1_op_ref]
    assert success(api.client.post(BASE + "/files/confirm", json=api.confirm_body(p1)))["result"] == "committed"

    number_only = report_export_row(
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
    b2_explicit = report_export_row(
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
    p2 = success(api.upload(mixed_bytes))
    assert _row_outcomes(p2["data"]["rows"]) == [
        {"row": 2, "result": "blank", "errors": []},
        {"row": 3, "result": "unchanged", "errors": []},
        {"row": 4, "result": "create", "errors": []},
    ]
    assert gen_calls == [b1_op_ref]

    # 2. 纯空单号文件：仅对 B1 轻读 1 次
    gen_calls.clear()
    p_blank_only = success(api.upload(encode_reports([first_row], summaries=(), metadata=())))
    assert _row_outcomes(p_blank_only["data"]["rows"]) == [{"row": 2, "result": "unchanged", "errors": []}]
    assert gen_calls == [b1_op_ref]

    # 3. 纯未入库单号空行 / 纯显式单号填写行：完全跳过 generated_report_content_index
    gen_calls.clear()
    p_num_only = success(api.upload(encode_reports([number_only], summaries=(), metadata=())))
    assert _row_outcomes(p_num_only["data"]["rows"]) == [{"row": 2, "result": "blank", "errors": []}]
    assert gen_calls == []

    explicit_filled = dict(first_row, report_no="BG-EXPLICIT-SKIP-GEN",
                           actual_start="2026-09-09 09:00:00", actual_end="2026-09-09 10:00:00")
    p_explicit = success(api.upload(encode_reports([explicit_filled], summaries=(), metadata=())))
    assert _row_outcomes(p_explicit["data"]["rows"]) == [{"row": 2, "result": "create", "errors": []}]
    assert gen_calls == []


def test_untouched_template_rows_are_blank_and_imports_ignore_page_filters(field_api):
    """导入不看页面筛选：含 B1+B2 的模板只填 B1 时，B2 未填的模板行（带预填 BG-T-* 与计划设备人员）照旧算空白、
    可确认落库；B2 已入库的报工编号原样重传也照常核对（不再因不在 B1 筛选里被拒）。"""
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
    tpl_by_task = {row["values"]["task_ref"]: row["values"] for row in decode_reports(template.data, parsed_times={})}
    assert set(tpl_by_task) == {b1_task_ref, b2_task_ref}
    assert tpl_by_task[b2_task_ref]["report_no"].startswith("BG-T-")

    # 2. 只填写 B1 行，B2 模板行原样留空（含预填 BG-T-* 与设备人员）：B2 未填行算空白，可确认并落库
    filled_b1 = report_export_row(
        tpl_by_task[b1_task_ref],
        completed_quantity=4,
        actual_start="2026-09-09 08:00:00",
        actual_end="2026-09-09 09:00:00",
        effective_processing_hours=1.0,
    )
    untouched_b2 = report_export_row(tpl_by_task[b2_task_ref])
    preview = success(api.upload(encode_reports([filled_b1, untouched_b2], summaries=(), metadata=())))
    assert preview["data"]["can_confirm"] is True
    assert preview["data"]["summary"] == {"total": 2, "blank": 1, "rejected": 0, "changed": 1, "unchanged": 0}
    assert _row_outcomes(preview["data"]["rows"]) == [
        {"row": 2, "result": "create", "errors": []},
        {"row": 3, "result": "blank", "errors": []},
    ]
    confirmed = success(api.client.post(BASE + "/files/confirm", json=api.confirm_body(preview)))
    assert confirmed["result"] == "committed"

    tasks_after = {task["task_ref"]: task for task in api.read()["data"]["tasks"]}
    assert tasks_after[b1_task_ref]["execution"]["known_completed_quantity"] == 4
    assert tasks_after[b2_task_ref]["execution"]["reports"] == []

    # 3. B2 已入库的单号写在未填的模板行上原样重传：照常按单号核对成“重复”，不因页面筛选到 B1 被拒
    b2_saved = case.command("create", b2_task_ref, case.values(2))["data"]["rows"][0]
    assert api.read(batch_ids=["B1"])["data"]["tasks"][0]["task_ref"] == b1_task_ref
    persisted_b2_blank_row = dict(untouched_b2, report_no=b2_saved["report_no"])
    reuploaded = success(api.upload(encode_reports([persisted_b2_blank_row], summaries=(), metadata=())))
    assert _row_outcomes(reuploaded["data"]["rows"]) == [{"row": 2, "result": "unchanged", "errors": []}]

    # 4. 行序无关保护：未填行与已填行共用同一新单号时，无论未填行在前或在后，都双双进入准入而非静默吞为 blank
    shared_no = "BG-T-SHARED-DUP-ORDER"
    unfilled_same_no = dict(untouched_b2, report_no=shared_no)
    filled_same_no = dict(filled_b1, report_no=shared_no)
    for rows_order, unfilled_idx in (
        ([unfilled_same_no, filled_same_no], 0),
        ([filled_same_no, unfilled_same_no], 1),
    ):
        dup_preview = success(api.upload(encode_reports(rows_order, summaries=(), metadata=())))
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
    exported_rows = [row["values"] for row in decode_reports(exported.data, parsed_times={})]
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

    upload_bytes = encode_reports([report_export_row(exported_rows[0], remark="重传已撤销行")], summaries=(), metadata=())
    preview = success(api.upload(upload_bytes))
    assert preview["data"]["can_confirm"] is False
    assert preview["data"]["rows"][0]["result"] == "rejected"
    assert preview["data"]["rows"][0]["errors"][0]["code"] == "report_voided"


def test_field_report_xlsx_preserves_cr_and_crlf_without_false_conflict(field_api):
    """R1-MAJ-1 + R3-OD-5：报工导出保留 CRLF 与单独 CR；裸 CR XML 归档经 preserve_xlsx_archive_carriage_returns 改写后回读一致。
    问题清单改为 CSV，单元格写法由共同编码器负责。"""
    import openpyxl

    from core.services.common.excel_templates import preserve_xlsx_archive_carriage_returns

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
    decoded_rows = [row["values"] for row in decode_reports(exported.data, parsed_times={})]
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
    assert [row["values"]["remark"] for row in decode_reports(rewritten_export, parsed_times={})] == [cr_remark]

    supplement_row = report_export_row(
        decoded_rows[0],
        report_no="BG-CR-KEEP-02",
        completed_quantity=1,
        actual_start="2026-09-09 10:00:00",
        actual_end="2026-09-09 11:00:00",
        effective_processing_hours=1.0,
        remark="补录\r\n第二条\r单回车",
    )
    reupload_bytes = encode_reports(
        [report_export_row(decoded_rows[0]), supplement_row],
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

    preview = success(api.upload(reupload_bytes))
    assert preview["data"]["can_confirm"] is True
    assert _row_outcomes(preview["data"]["rows"]) == [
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


def test_template_1000_incomplete_ops_with_51_complete_reports_each_returns_200_and_reads_as_for_10_ops(
    field_api, monkeypatch
):
    """R6-MAJ-2 (1)：1,000 道未完工工序各有 51 条已填齐报工（共 51,000 条 > MAX_FACT_ROWS），下载分次报工模板返回 200
    （精确 1,000 行空白模板行），不调 ledger.load、不查缺项报工明细；读语句条数与只有 10 道这样的工序时相同。"""
    from core.services.workbench.execution.ledger import ExecutionLedgerService
    from data.repositories.workbench_execution_report_repo import WorkbenchExecutionReportRepository
    from data.repositories.workbench_field_query_repo import WorkbenchFieldQueryRepository

    api, case = field_api, field_api.case
    statements = traced_statements(api)
    conn = case.conn
    conn.execute("UPDATE Batches SET quantity = 100 WHERE batch_id = 'B1'")
    conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',100)")
    all_op_ids = [case.op_id]
    for batch_id, seqs in (("B1", range(2, 1001)), ("B2", range(1, 11))):
        for seq in seqs:
            cur = conn.execute(
                "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_id, op_type_name, source, setup_us, unit_us) "
                "VALUES (?, ?, ?, 'T1', 'Turning', 'internal', 0, 3600000000)",
                (f"{batch_id}-OP-{seq:04d}", batch_id, seq),
            )
            all_op_ids.append(cur.lastrowid)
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
    assert len(sched_rows) == 1010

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
    assert conn.execute("SELECT COUNT(*) FROM WorkbenchProductionReports").fetchone()[0] == 1010 * 51
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()

    def template(batch_id):
        """下载只含 ``batch_id`` 一批的分次报工模板，连同这次请求发出的读语句。"""
        reading = api.read(batch_ids=[batch_id])
        body = {**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]}
        statements.clear()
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
            response = api.client.post(BASE + "/files/template", json=body)
        assert response.status_code == 200, response.get_data(as_text=True)
        return response, [sql for sql in statements if sql.lstrip().upper().startswith(("SELECT", "WITH"))]

    small_resp, small_reads = template("B2")
    tpl_resp, reads = template("B1")
    assert small_resp.headers["X-Workbench-Row-Count"] == "10"
    assert tpl_resp.headers["X-Workbench-Row-Count"] == "1000"
    decoded = decode_reports(tpl_resp.data, parsed_times={})
    assert len(decoded) == 1000
    assert all(row["values"]["report_no"].startswith("BG-T-") for row in decoded)
    assert small_reads and len(reads) == len(small_reads), (small_reads, reads)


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
    [tpl_row] = [r["values"] for r in decode_reports(template.data, parsed_times={}) if r["values"]["task_ref"] == task_ref]

    # 混合构造：actual_start 用 Excel 数值日期格，actual_end 用文本时间格
    filled = report_export_row(
        tpl_row,
        completed_quantity=2,
        actual_start="2026-09-09 08:15:00",
        actual_end="2026-09-09 09:45:00",
        effective_processing_hours=1.5,
        machine_label="M1",
        operator_label="O1",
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

        preview = success(api.upload(buf.getvalue()))
        assert preview["data"]["can_confirm"] is True
        assert _row_outcomes(preview["data"]["rows"]) == [{"row": 2, "result": "create", "errors": []}]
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
    remark_only_row = report_export_row(tpl_row, report_no=saved_report_no, remark="补齐既有报工备注")
    remark_preview = success(
        api.upload(encode_reports([remark_only_row], summaries=(), metadata=()))
    )
    assert remark_preview["data"]["can_confirm"] is True
    assert len(built_sources) == 1
    assert built_sources[0]._parsed_times == {} and built_sources[0].parsed_times() == {}





# ---- 跨版导入：按工序永久编号记到这道工序在当前正式计划里的任务 ----

def _template_rows(api):
    reading = api.read()
    response = api.client.post(BASE + "/files/template",
                               json={**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]})
    assert response.status_code == 200, response.get_data(as_text=True)
    return [report_export_row(row["values"]) for row in decode_reports(response.data, parsed_times={})]


def test_template_instruction_sheet_says_field_reports_only_go_back_to_their_own_database(field_api):
    """报工文件的任务编号只在生成它的库里有效：模板「填写说明」的换到新库一段写明只能导回原库。"""
    import openpyxl

    from core.models.workbench_table_descriptor import CARRY_OVER_HEADING, INSTRUCTION_SHEET, SOURCE_DATABASE_ONLY

    reading = field_api.read()
    response = field_api.client.post(BASE + "/files/template",
                                     json={**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]})
    assert response.status_code == 200, response.get_data(as_text=True)
    book = openpyxl.load_workbook(BytesIO(response.data), read_only=True)
    try:
        rows = [[cell for cell in row if cell is not None] for row in book[INSTRUCTION_SHEET].iter_rows(values_only=True)]
    finally:
        book.close()
    heading = rows.index([CARRY_OVER_HEADING])
    assert rows[heading + 1] == [SOURCE_DATABASE_ONLY["rule"]]


def _filled(row, **patch):
    return dict(row, completed_quantity=2, actual_start="2026-09-09 08:00:00", actual_end="2026-09-09 09:00:00",
                effective_processing_hours=1.0, **patch)


def _upload(api, rows):
    return success(api.upload(encode_reports(rows, summaries=(), metadata=())))["data"]


def test_template_downloaded_under_v1_imports_after_v2_is_published_onto_the_v2_task(field_api):
    api, case = field_api, field_api.case
    [v1_row] = _template_rows(api)
    assert v1_row["task_ref"] == case.task(1, case.op_id) and v1_row["operation_ref"]
    case.plan(2, [case.op_id], start="2026-09-10T08:00:00", end="2026-09-10T10:00:00")
    preview = _upload(api, [_filled(v1_row)])
    assert _row_outcomes(preview["rows"]) == [{"row": 2, "result": "create", "errors": []}]
    assert success(api.client.post(BASE + "/files/confirm", json=api.confirm_body({"data": preview})))["result"] == "committed"
    [report] = api.read()["data"]["tasks"][0]["execution"]["reports"]
    # 新报工记到这道工序在当前正式计划 V2 里的任务和 V2。
    assert (report["recorded_against_task_ref"], report["recorded_against_plan_ref"]) == (
        case.task(2, case.op_id), case.plan_ref(2))


def test_template_still_imports_after_the_operation_type_is_renamed_and_rescheduled(field_api):
    """工种改名只是改名：旧模板的“工序”按它那一版冻结的名字核对，不按当前名字误拒。"""
    api, case = field_api, field_api.case
    [v1_row] = _template_rows(api)
    assert v1_row["operation_label"] == "1 Turning"
    case.conn.execute("UPDATE OpTypes SET name = 'Lathing' WHERE op_type_id = 'T1'")
    case.conn.execute("UPDATE BatchOperations SET op_type_name = 'Lathing' WHERE id = ?", (case.op_id,))
    case.conn.commit()
    case.plan(2, [case.op_id])
    [v2_row] = _template_rows(api)
    assert (v2_row["operation_label"], v2_row["operation_ref"]) == ("1 Lathing", v1_row["operation_ref"])
    assert _row_outcomes(_upload(api, [_filled(v1_row)])["rows"]) == [{"row": 2, "result": "create", "errors": []}]


def test_task_ref_of_another_operation_or_unknown_task_ref_rejects_its_row_and_lists_it_in_the_issue_csv(field_api):
    api, case = field_api, field_api.case
    second = case.op("OP2", seq=2)
    case.plan(2, [case.op_id, second])
    rows = {row["operation_label"]: row for row in _template_rows(api)}
    first, other = rows["1 Turning"], rows["2 Turning"]
    swapped = _filled(first, operation_ref=other["operation_ref"])
    unknown = _filled(other, task_ref="f" * 48)
    preview = _upload(api, [swapped, unknown])
    assert preview["can_confirm"] is False
    messages = ["任务编号和工序永久编号对不上，不是同一道工序；请保留模板里预填的编号，不要改。",
                "当前数据库找不到这条任务编号（文件可能来自其他库或旧版目录，也可能是当前库已恢复到不含该计划任务的更早备份）。"
                "报工文件只能导回保有该任务的原库，请按当前正式计划在「现场记录」重新下载模板后再填。"]
    assert [(row["result"], [error["message"] for error in row["errors"]]) for row in preview["rows"]] == [
        ("rejected", [message]) for message in messages]
    # 问题清单每个问题一行：编号写这一行的报工编号，身份核对的问题没有冲突定位。
    response = api.client.get(BASE + "/files/errors", query_string={"preview_ref": preview["preview_ref"]})
    assert response.status_code == 200 and response.mimetype == "text/csv"
    lines = list(csv.reader(StringIO(response.data.decode("utf-8-sig"))))
    assert lines[1:] == [[str(number), row["report_no"], "拒绝", message] + [""] * 7
                         for number, row, message in ((2, swapped, messages[0]), (3, unknown, messages[1]))]


def test_new_report_for_an_operation_withdrawn_from_the_current_plan_rejects_its_row(field_api):
    api, case = field_api, field_api.case
    [v1_row] = _template_rows(api)
    case.plan(2, [case.op_id])
    withdraw_batch(case.conn, "B1")
    preview = _upload(api, [_filled(v1_row)])
    assert preview["can_confirm"] is False
    [row] = preview["rows"]
    # 工序还在、身份核对得上，只是批次已在当前正式计划登记撤出：没有可登记的安排，按行拒绝。
    assert row["result"] == "rejected" and [error["code"] for error in row["errors"]] == ["plan_not_writable"]


def _with_d2_formula(content, cached):
    """把第 2 行“本次完成数量”改成公式 =1+1；``cached`` 是 Excel 保存下来的计算结果 XML（空串表示没保存）。"""
    target = BytesIO()
    with ZipFile(BytesIO(content), "r") as zin, ZipFile(target, "w", ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                xml_text, count = re.subn(r'<c r="D2"[^>]*>.*?</c>', '<c r="D2"><f>1+1</f>' + cached + "</c>",
                                          data.decode("utf-8"), count=1)
                assert count == 1
                data = xml_text.encode("utf-8")
            zout.writestr(item, data)
    return target.getvalue()


def test_formula_cells_import_their_saved_result_and_unsaved_formulas_are_cell_errors(field_api):
    api = field_api
    [row] = _template_rows(api)
    content = encode_reports([_filled(row)], summaries=(), metadata=())
    [saved] = decode_reports(_with_d2_formula(content, "<v>2</v>"), parsed_times={})
    assert saved["errors"] == [] and saved["values"]["completed_quantity"] == 2
    assert _row_outcomes(success(api.upload(_with_d2_formula(content, "<v>2</v>")))["data"]["rows"]) == [
        {"row": 2, "result": "create", "errors": []}]
    for unsaved in ("", "<v></v>"):
        [rejected] = decode_reports(_with_d2_formula(content, unsaved), parsed_times={})
        assert rejected["errors"] == [{"row": 2, "field": "completed_quantity", "message": UNCACHED_FORMULA_MESSAGE}]


def test_numeric_code_cells_are_read_as_their_integer_text(field_api):
    """Excel 把纯数字批号、报工编号存成数字格时按整数文字认，照样对上批次与报工编号。"""
    api, case = field_api, field_api.case
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('1001','P1',10)")
    numeric_op = case.op("OP-1001", batch="1001")
    case.plan(2, [case.op_id, numeric_op])
    row = next(row for row in _template_rows(api) if row["batch_id"] == "1001")
    content = encode_reports([_filled(row, batch_id=1001, report_no=30001)], summaries=(), metadata=())
    [decoded] = decode_reports(content, parsed_times={})
    assert (decoded["values"]["batch_id"], decoded["values"]["report_no"]) == ("1001", "30001")
    preview = success(api.upload(content))
    assert _row_outcomes(preview["data"]["rows"]) == [{"row": 2, "result": "create", "errors": []}]
    assert success(api.client.post(BASE + "/files/confirm", json=api.confirm_body(preview)))["result"] == "committed"
    [report] = next(task for task in api.read()["data"]["tasks"] if task["batch_id"] == "1001")["execution"]["reports"]
    assert report["report_no"] == "30001"
    [bad] = decode_reports(encode_reports([_filled(row, batch_id=10.5)], summaries=(), metadata=()), parsed_times={})
    assert bad["errors"] == [{"row": 2, "field": "batch_id", "message": "编号请填文字或整数。"}]


def test_misspelled_header_is_rejected_with_its_column_and_a_suggestion():
    import openpyxl

    book = openpyxl.load_workbook(BytesIO(encode_reports([_sample_row()], summaries=(), metadata=())))
    book.worksheets[0]["A1"] = "报工编码"
    patched = BytesIO()
    book.save(patched)
    book.close()
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        decode_reports(patched.getvalue(), parsed_times={})
    assert (rejected.value.status, str(rejected.value)) == (
        422, "表头第 1 列“报工编码”认不出，没有导入。是否想填：“报工编号”？请照模板里的列名填写。")


def _patch_sheet1_xml(content: bytes, replacer) -> bytes:
    target = BytesIO()
    with ZipFile(BytesIO(content), "r") as zin, ZipFile(target, "w", ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                data = replacer(data.decode("utf-8")).encode("utf-8")
            zout.writestr(item, data)
    return target.getvalue()


def test_report_file_content_boundaries_ignore_formatting_and_diagnose_header_and_tail_errors(field_api):
    """rep-2：报工文件按内容与格错判边界，忽略纯格式尾列/尾行，表头格错与第 17 列表头准确诊断，保留真超限与损坏结构拒绝。"""
    import openpyxl

    api = field_api
    [tpl_row] = _template_rows(api)
    base_xlsx = encode_reports([_filled(tpl_row)], summaries=(), metadata=())

    # 1. 纯格式尾列（Q1 / Q2 只设数字格式 0.00，无值无错）放行。
    book = openpyxl.load_workbook(BytesIO(base_xlsx))
    ws = book.worksheets[0]
    ws["Q1"].number_format = "0.00"
    ws["Q2"].number_format = "0.00"
    buf = BytesIO()
    book.save(buf)
    book.close()
    preview = success(api.upload(buf.getvalue()))["data"]
    assert preview["can_confirm"] is True
    assert _row_outcomes(preview["rows"]) == [{"row": 2, "result": "create", "errors": []}]

    # 2. Q1 填错别字交给共同表头匹配器，给出第 17 列、原文与建议。
    book = openpyxl.load_workbook(BytesIO(base_xlsx))
    book.worksheets[0]["Q1"] = "报工编码"
    buf = BytesIO()
    book.save(buf)
    book.close()
    resp = api.upload(buf.getvalue())
    assert resp.status_code == 422
    msg = resp.get_json()["error"]["message"]
    assert "表头第 17 列“报工编码”认不出" in msg and "是否想填：“报工编号”" in msg

    # 3. Q2 填值（含 0）、Excel 错误值、无缓存公式，均按该行多余列拒绝（页面与 CSV 同源）。
    for mode in ("value", "zero", "excel_error", "uncached_formula"):
        if mode in ("value", "zero", "excel_error"):
            book = openpyxl.load_workbook(BytesIO(base_xlsx))
            book.worksheets[0]["Q2"] = "多余内容" if mode == "value" else (0 if mode == "zero" else "#DIV/0!")
            buf = BytesIO()
            book.save(buf)
            book.close()
            raw = buf.getvalue()
        else:
            raw = _patch_sheet1_xml(
                base_xlsx,
                lambda x: x.replace("</row></sheetData>", '<c r="Q2"><f>1+1</f></c></row></sheetData>', 1),
            )
        refused = success(api.upload(raw))["data"]
        assert refused["can_confirm"] is False, mode
        assert refused["rows"][0]["result"] == "rejected", mode
        assert any("多余列" in err["message"] for err in refused["rows"][0]["errors"]), (mode, refused["rows"][0])

    # 4. 表头格 G1 / Q1 放无缓存公式，按格错报，不说“第 7 列是空的”，也不被当空尾忽略。
    g1_uncached = _patch_sheet1_xml(
        base_xlsx,
        lambda x: re.sub(r'<c r="G1"[^>]*>.*?</c>', '<c r="G1"><f>1+1</f></c>', x, count=1),
    )
    resp = api.upload(g1_uncached)
    assert resp.status_code == 422
    g1_msg = resp.get_json()["error"]["message"]
    assert "第 7 列" in g1_msg and UNCACHED_FORMULA_MESSAGE in g1_msg and "是空的" not in g1_msg

    q1_uncached = _patch_sheet1_xml(
        base_xlsx,
        lambda x: x.replace("</row><row r=\"2\"", '<c r="Q1"><f>1+1</f></c></row><row r="2"', 1),
    )
    resp = api.upload(q1_uncached)
    assert resp.status_code == 422
    q1_msg = resp.get_json()["error"]["message"]
    assert "第 17 列" in q1_msg and UNCACHED_FORMULA_MESSAGE in q1_msg

    # 5. 纯格式尾行忽略：只给 A40 设格式不多出 38 行空白行；只给 A5002 设格式或调第 5002 行高不整份拒绝。
    book = openpyxl.load_workbook(BytesIO(base_xlsx))
    book.worksheets[0]["A40"].number_format = "0.00"
    buf = BytesIO()
    book.save(buf)
    book.close()
    preview_a40 = success(api.upload(buf.getvalue()))["data"]
    assert preview_a40["can_confirm"] is True
    assert preview_a40["summary"]["total"] == 1 and preview_a40["summary"]["blank"] == 0
    assert _row_outcomes(preview_a40["rows"]) == [{"row": 2, "result": "create", "errors": []}]

    for tail_mode in ("format_a5002", "height_5002"):
        book = openpyxl.load_workbook(BytesIO(base_xlsx))
        if tail_mode == "format_a5002":
            book.worksheets[0]["A5002"].number_format = "0.00"
        else:
            book.worksheets[0].row_dimensions[5002].height = 24
        buf = BytesIO()
        book.save(buf)
        book.close()
        preview_5002 = success(api.upload(buf.getvalue()))["data"]
        assert preview_5002["can_confirm"] is True, tail_mode
        assert _row_outcomes(preview_5002["rows"]) == [{"row": 2, "result": "create", "errors": []}], tail_mode

    # 6. 保留中间空行的原始行号与预填任务身份的模板行；第 5002 行确有业务内容与错位坐标仍整份 422 拒绝。
    book = openpyxl.load_workbook(BytesIO(base_xlsx))
    ws = book.worksheets[0]
    ws.insert_rows(2)  # 第 2 行变空行，原数据移到第 3 行
    ws["A40"].number_format = "0.00"
    buf = BytesIO()
    book.save(buf)
    book.close()
    shifted = success(api.upload(buf.getvalue()))["data"]
    assert shifted["can_confirm"] is True
    assert _row_outcomes(shifted["rows"]) == [
        {"row": 2, "result": "blank", "errors": []},
        {"row": 3, "result": "create", "errors": []},
    ]
    unfilled_tpl = success(api.upload(encode_reports([tpl_row], summaries=(), metadata=())))["data"]
    assert _row_outcomes(unfilled_tpl["rows"]) == [{"row": 2, "result": "blank", "errors": []}]

    over_content = _patch_sheet1_xml(
        base_xlsx,
        lambda x: x.replace("</sheetData>", '<row r="5002"><c r="A5002" t="inlineStr"><is><t>R-5002</t></is></c></row></sheetData>', 1),
    )
    assert api.upload(over_content).status_code == 422
    bad_coord = _patch_sheet1_xml(
        base_xlsx,
        lambda x: x.replace("</row></sheetData>", '<c r="A99" t="inlineStr"><is><t>X</t></is></c></row></sheetData>', 1),
    )
    assert api.upload(bad_coord).status_code == 422


def test_report_file_overwrite_and_completed_op_guidance_match_csv(field_api):
    """rep-3 ③ & ④：文件改原单已有数量、工序已完工又传新单，页面逐行提示与 CSV 同源且只写当前入口真实可做动作。"""
    import csv
    from io import StringIO

    api = field_api
    # 创建一条部分完成报工，导出原单并把已有数量 4 改成 5 → 拒绝，指引恢复原值或到现场记录打开原单点更正。
    api.create(api.case.values(4))
    reading = api.read()
    exported = api.client.post(BASE + "/files/export", json={**reading["data"]["scope"],
                                                             "snapshot_ref": reading["meta"]["snapshot_ref"]})
    [saved_row] = [report_export_row(item["values"]) for item in decode_reports(exported.data, parsed_times={})]
    overwrite_preview = success(api.upload(encode_reports([dict(saved_row, completed_quantity=5)],
                                                          summaries=(), metadata=())))["data"]
    assert overwrite_preview["can_confirm"] is False
    [overwrite_err] = overwrite_preview["rows"][0]["errors"]
    assert overwrite_err["code"] == "constraint_conflict"
    assert "恢复原值" in overwrite_err["message"] and "现场记录" in overwrite_err["message"] and "更正" in overwrite_err["message"]
    assert "用「补齐」盖掉" not in overwrite_err["message"]
    csv_resp = api.client.get(BASE + "/files/errors", query_string={"preview_ref": overwrite_preview["preview_ref"]})
    assert csv_resp.status_code == 200
    assert [r["问题说明"] for r in csv.DictReader(StringIO(csv_resp.data.decode("utf-8-sig")))] == [overwrite_err["message"]]

    # 补齐到完工（总数 10），再上传新单 → 拒绝，指引删掉这一行或到现场记录打开原单点更正。
    api.create(api.case.values(6, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T12:00:00"))
    new_row = dict(saved_row, report_no="BG-EXTRA-AFTER-COMPLETE", completed_quantity=1,
                   actual_start="2026-09-09T13:00:00", actual_end="2026-09-09T14:00:00", effective_processing_hours=1)
    done_preview = success(api.upload(encode_reports([new_row], summaries=(), metadata=())))["data"]
    assert done_preview["can_confirm"] is False
    [done_err] = done_preview["rows"][0]["errors"]
    assert done_err["code"] == "constraint_conflict"
    assert "不能通过文件新增报工" in done_err["message"] and "现场记录" in done_err["message"] and "更正" in done_err["message"]
    csv_resp = api.client.get(BASE + "/files/errors", query_string={"preview_ref": done_preview["preview_ref"]})
    assert csv_resp.status_code == 200
    assert [r["问题说明"] for r in csv.DictReader(StringIO(csv_resp.data.decode("utf-8-sig")))] == [done_err["message"]]


def test_field_report_14_plus_2_readonly_planned_columns_and_legacy_14_col_import(field_api):
    """契约 4：报工模板与导出写出 14+2 列（末尾只读计划设备/人员），新报工行实际设备/人员留空，
    实际与计划不同的既有报工导出及待补齐模板行均准确带出计划列；历史 14 列旧文件原样兼容回导，只读列改动与空行均不参与校验。"""
    import openpyxl

    from core.models.workbench_field_report_file import EXPORT_HEADERS, HEADERS

    api, case = field_api, field_api.case
    case.conn.execute("INSERT INTO Machines(machine_id, name) VALUES ('M2', 'Second Lathe')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M2', 'T1')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id, machine_id) VALUES ('O1', 'M2')")
    case.conn.commit()

    # 1. 新报工模板：16 列表头，第 8-9 列实际设备/人员留空，第 15-16 只读参考列带出计划 M1/O1。
    reading = api.read()
    scope_body = {**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]}
    tpl_resp = api.client.post(BASE + "/files/template", json=scope_body)
    assert tpl_resp.status_code == 200
    wb = openpyxl.load_workbook(BytesIO(tpl_resp.data))
    ws = wb.worksheets[0]
    assert tuple(cell.value for cell in ws[1]) == EXPORT_HEADERS
    assert (ws.cell(2, 8).value, ws.cell(2, 9).value) == (None, None)
    assert (ws.cell(2, 15).value, ws.cell(2, 16).value) == ("M1", "O1")

    # 2. 只改只读计划列且其余业务列留空仍视为 blank；仅在末尾添加只有只读列有值的行也不被算作有效内容行。
    ws.cell(2, 15, "INVALID-MACHINE")
    ws.cell(2, 16, "INVALID-OP")
    ws.cell(3, 15, "TAIL-ONLY-READONLY")
    edited_readonly_buf = BytesIO()
    wb.save(edited_readonly_buf)
    wb.close()
    readonly_preview = success(api.upload(edited_readonly_buf.getvalue()))["data"]
    assert _row_outcomes(readonly_preview["rows"]) == [{"row": 2, "result": "blank", "errors": []}]

    # 3. 历史 14 列旧文件（不含第 15-16 只读列）原样兼容导入并提交。
    [tpl_values] = [r["values"] for r in decode_reports(tpl_resp.data, parsed_times={})]
    assert (tpl_values["machine_label"], tpl_values["operator_label"]) == ("", "")
    legacy_wb = openpyxl.Workbook()
    legacy_ws = legacy_wb.worksheets[0]
    legacy_ws.append(list(HEADERS))
    legacy_row = dict(_filled(tpl_values, machine_label="M2", operator_label="O1"), actual_end="")
    legacy_ws.append([legacy_row[field] for field in FIELDS])
    legacy_buf = BytesIO()
    legacy_wb.save(legacy_buf)
    legacy_wb.close()
    legacy_preview = success(api.upload(legacy_buf.getvalue()))
    assert legacy_preview["data"]["can_confirm"] is True
    assert _row_outcomes(legacy_preview["data"]["rows"]) == [{"row": 2, "result": "create", "errors": []}]
    assert success(api.client.post(BASE + "/files/confirm", json=api.confirm_body(legacy_preview)))["result"] == "committed"

    # 4. 实际在 M2、计划在 M1 的未补齐报工：模板与导出均在列 8-9 写实际 M2/O1，在列 15-16 写计划 M1/O1。
    reading_after = api.read()
    scope_after = {**reading_after["data"]["scope"], "snapshot_ref": reading_after["meta"]["snapshot_ref"]}
    for endpoint in ("/files/template", "/files/export"):
        resp = api.client.post(BASE + endpoint, json=scope_after)
        assert resp.status_code == 200, endpoint
        book = openpyxl.load_workbook(BytesIO(resp.data))
        try:
            sheet = book.worksheets[0]
            assert tuple(cell.value for cell in sheet[1]) == EXPORT_HEADERS, endpoint
            assert (sheet.cell(2, 8).value, sheet.cell(2, 9).value) == ("M2", "O1"), endpoint
            assert (sheet.cell(2, 15).value, sheet.cell(2, 16).value) == ("M1", "O1"), endpoint
        finally:
            book.close()


def test_field_file_preview_exposes_real_delta_fk_guidance_recordable_now_and_strict_16_key_codec(field_api):
    """分次报工预检公开真实写入差量（含合法 0 与净补齐）、实际设备/人员外键指路、recordable_now 资格与严格 16 键编码器。"""
    from core.models.workbench_terms import MAINTENANCE_ENTRY_PATHS

    api, case = field_api, field_api.case
    case.conn.executescript(
        """
        INSERT INTO Machines(machine_id, name, status) VALUES ('M_DUP1', '同名称车床', 'active');
        INSERT INTO Machines(machine_id, name, status) VALUES ('M_DUP2', '同名称车床', 'active');
        INSERT INTO Operators(operator_id, name, status) VALUES ('O_DUP1', '同名工', 'active');
        INSERT INTO Operators(operator_id, name, status) VALUES ('O_DUP2', '同名工', 'active');
        """
    )
    case.conn.commit()

    # 1. create 差量：列出实际写入的合法 0 数量、起止、有效工时 0、实际设备/人员与备注。
    [tpl_row] = _template_rows(api)
    create_zero_row = dict(
        tpl_row,
        report_no="BG-DELTA-CREATE-0",
        completed_quantity=0,
        actual_start="2026-09-09 08:00:00",
        actual_end="2026-09-09 08:30:00",
        effective_processing_hours=0.0,
        machine_label="M1",
        operator_label="O1",
        remark="试切零件",
    )
    blank_row = dict(tpl_row, report_no="BG-T-BLANK-DELTA")
    p_create = success(api.upload(encode_reports([create_zero_row, blank_row], summaries=(), metadata=())))
    create_delta = p_create["data"]["rows"][0]["delta"]
    assert [(item["field"], item["value"]) for item in create_delta["fields"]] == [
        ("completed_quantity", "0"),
        ("actual_start", "2026-09-09 08:00:00"),
        ("actual_end", "2026-09-09 08:30:00"),
        ("effective_processing_hours", "0 小时"),
        ("actual_machine_ref", "M1 · Lathe"),
        ("actual_operator_ref", "O1 · Operator"),
        ("remark", "试切零件"),
    ]
    assert create_delta["summary"].startswith("写入：数量 0；实际开工 2026-09-09 08:00:00")
    assert p_create["data"]["rows"][1]["result"] == "blank"
    assert p_create["data"]["rows"][1]["delta"] == {"fields": [], "summary": "未填写实际报工内容，忽略"}
    assert success(api.client.post(BASE + "/files/confirm", json=api.confirm_body(p_create)))["result"] == "committed"

    # 3. supplement 净补齐差量（含合法 0）+ unchanged 差量：先建一条缺数量和备注的报工，再补齐 completed_quantity=0 与 remark。
    open_created = api.create({
        "actual_start": "2026-09-09T09:00:00",
        "actual_end": "2026-09-09T10:00:00",
        "completed_quantity": None,
        "effective_processing_hours": 1.0,
        "actual_machine_ref": case.ref("machine", "M1"),
        "actual_operator_ref": case.ref("operator", "O1"),
        "remark": "",
        "declared_operator": "张三",
    })["data"]["rows"][0]
    supp_row = dict(
        tpl_row,
        report_no=open_created["report_no"],
        completed_quantity=0,
        actual_start="2026-09-09 09:00:00",
        actual_end="2026-09-09 10:00:00",
        effective_processing_hours=1.0,
        machine_label="M1",
        operator_label="O1",
        remark="净补齐零件",
    )
    p_supp = success(api.upload(encode_reports([create_zero_row, supp_row], summaries=(), metadata=())))["data"]
    assert p_supp["rows"][0]["result"] == "unchanged"
    assert p_supp["rows"][0]["delta"] == {"fields": [], "summary": "与已有报工一致，不重复写入"}
    assert p_supp["rows"][1]["result"] == "supplement"
    assert [(item["field"], item["value"]) for item in p_supp["rows"][1]["delta"]["fields"]] == [
        ("completed_quantity", "0"),
        ("remark", "净补齐零件"),
    ]
    assert p_supp["rows"][1]["delta"]["summary"] == "补齐：数量 0；备注 净补齐零件"

    # 4. 实际设备/人员外键不存在与重名报错接入 MAINTENANCE_ENTRY_PATHS 指路。
    fk_rows = [
        _filled(tpl_row, report_no="BG-FK-1", machine_label="NO_SUCH_M", operator_label="O1"),
        _filled(tpl_row, report_no="BG-FK-2", machine_label="M1", operator_label="NO_SUCH_O"),
        _filled(tpl_row, report_no="BG-FK-3", machine_label="同名称车床", operator_label="O1"),
        _filled(tpl_row, report_no="BG-FK-4", machine_label="M1", operator_label="同名工"),
    ]
    p_fk = success(api.upload(encode_reports(fk_rows, summaries=(), metadata=())))["data"]
    assert p_fk["can_confirm"] is False
    msgs = [row["errors"][0]["message"] for row in p_fk["rows"]]
    assert MAINTENANCE_ENTRY_PATHS["machine"] in msgs[0] and "NO_SUCH_M" in msgs[0]
    assert MAINTENANCE_ENTRY_PATHS["operator"] in msgs[1] and "NO_SUCH_O" in msgs[1]
    assert MAINTENANCE_ENTRY_PATHS["machine"] in msgs[2] and "设备编号" in msgs[2]
    assert MAINTENANCE_ENTRY_PATHS["operator"] in msgs[3] and "工号" in msgs[3]
    assert all(row["delta"] == {"fields": [], "summary": "校验未通过，不写入"} for row in p_fk["rows"])

    # 5. 设备停机后：既有历史报工在文件里仅补齐备注放行，同批后续新增行引用同台停机设备仍被拒绝（无缓存穿透）。
    case.conn.execute("UPDATE Machines SET status='maintain' WHERE machine_id='M1'")
    case.conn.commit()
    hist_supp_row = dict(
        tpl_row,
        report_no=open_created["report_no"],
        completed_quantity="",
        actual_start="2026-09-09 09:00:00",
        actual_end="2026-09-09 10:00:00",
        effective_processing_hours=1.0,
        machine_label="M1",
        operator_label="O1",
        remark="停机后补备注",
    )
    p_hist_only = success(api.upload(encode_reports([hist_supp_row], summaries=(), metadata=())))["data"]
    assert p_hist_only["can_confirm"] is True
    assert p_hist_only["rows"][0]["result"] == "supplement"
    assert [(item["field"], item["value"]) for item in p_hist_only["rows"][0]["delta"]["fields"]] == [
        ("remark", "停机后补备注"),
    ]

    new_with_mnt = dict(
        tpl_row,
        report_no="BG-NEW-MNT-1",
        completed_quantity=1,
        actual_start="2026-09-09 10:00:00",
        actual_end="2026-09-09 11:00:00",
        effective_processing_hours=1.0,
        machine_label="M1",
        operator_label="O1",
        remark="",
    )
    p_mixed_mnt = success(api.upload(encode_reports([hist_supp_row, new_with_mnt], summaries=(), metadata=())))["data"]
    assert p_mixed_mnt["can_confirm"] is False
    assert p_mixed_mnt["rows"][0]["result"] == "pending"
    assert p_mixed_mnt["rows"][0]["delta"] == {"fields": [], "summary": "整批存在其他问题，尚未完成写入判定"}
    assert p_mixed_mnt["rows"][1]["result"] == "rejected"
    assert "停机" in p_mixed_mnt["rows"][1]["errors"][0]["message"]
    assert MAINTENANCE_ENTRY_PATHS["machine"] in p_mixed_mnt["rows"][1]["errors"][0]["message"]


def test_field_files_jsx_renders_real_delta_and_binds_new_import_flow_contract():
    """FieldFiles.jsx 渲染后端真实 row.delta.summary（无固定套话），且按新 useImportFlow / ImportFilePicker 签名：
    取消选文件与多文件/非法后缀不销毁旧文件与旧预检，仅 accepted===true 替换并清旧预检；无 formatLocked / onReplace。"""
    import json
    from pathlib import Path

    from tests._support.node_runtime_support import run_node

    root = Path(__file__).resolve().parents[2]
    script = r"""
const fs = require('fs'), path = require('path'), vm = require('vm'), assert = require('assert');
const { compile } = require('./scripts/workbench/compile.cjs');
const { createTreeHost, walk } = require('./tests/_support/hook_host.cjs');
const { commandStub } = require('./tests/_support/command_stub.cjs');
const root = process.cwd(), appDir = path.join(root, 'frontend/workbench/app');
const ctx = vm.createContext({ console, Date, Map, Set, URL, URLSearchParams, FormData, AbortController, setTimeout, clearTimeout });
ctx.window = ctx;
ctx.self = ctx;
vm.runInContext(fs.readFileSync(path.join(root, 'static/workbench/vendor/react-18.3.1.production.min.js'), 'utf8'), ctx);
const host = createTreeHost(ctx.React);
ctx.React = Object.assign({}, ctx.React, host.hooks);
const flowArgs = [];
let pickerProps = null;
const compiled = compile({
  sources: ['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/preview-session.js', 'FieldFiles.jsx'].map(rel => ({
    path: rel, code: fs.readFileSync(path.join(appDir, rel), 'utf8'),
  })),
  check_combined: false,
});
const kit = (() => {
  vm.runInContext(compiled.outputs[0].code, ctx, { filename: 'shared/contract/kit.js' });
  return ctx.__wbRuntime.getModule('shared/contract/kit.js');
})();
let previewCalls = 0;
let previewResponse = null;
const previewPayload = {
  preview_ref: 'p'.repeat(32),
  expires_at: new Date(Date.now() + 600000).toISOString(),
  can_confirm: true,
  write_context: { write_token: 'w'.repeat(32), capabilities: { import_confirm: true }, blocked_reasons: [] },
  summary: { total: 2, changed: 2, unchanged: 0, blank: 0, rejected: 0 },
  rows: [
    { row: 2, result: 'create', delta: { fields: [{ field: 'completed_quantity', label: '数量', value: '0' }], summary: '写入：数量 0；实际设备 M1 · Lathe' }, errors: [] },
    { row: 3, result: 'supplement', delta: { fields: [{ field: 'remark', label: '备注', value: '补记' }], summary: '补齐：备注 补记' }, errors: [] },
  ],
};
const stubs = {
  'FieldAPI.js': { previewFile: async () => { previewCalls += 1; return previewResponse ? previewResponse() : { data: previewPayload }; } },
  'FieldControls.jsx': {
    Button: p => ctx.React.createElement('button', p, p.children),
    Modal: p => ctx.React.createElement('div', { 'data-modal': p.title }, p.children, p.footer),
    ErrorBox: p => p.error ? ctx.React.createElement('div', { 'data-error': true }, p.error.message) : null,
    Feedback: () => null,
    Conflicts: () => null,
  },
  'shared/network/transport.js': { types: { csv: 'text/csv', xlsx: 'application/xlsx' }, download: async () => { throw new Error('unexpected'); }, saveBlob() {} },
  'WorkbenchFormat.js': { number: n => String(n) },
  'shared/session/useImportFlow.js': {
    useImportFlow(opts) {
      flowArgs.push(opts);
      const [templateFormat, setTemplateFormat] = ctx.React.useState(opts.formats[0]);
      const done = opts.command.phase === 'done';
      return {
        templateFormat,
        setTemplateFormat,
        acceptFiles(files) {
          if (!files || !files.length) return { accepted: false, file: null, uploadFormat: null, error: null };
          if (files.length > 1) return { accepted: false, file: null, uploadFormat: null, error: kit.failure('一次只能上传一个文件。') };
          if (!/\.xlsx$/i.test(files[0].name)) return { accepted: false, file: null, uploadFormat: null, error: kit.failure('请选择 .xlsx 格式的 Excel 文件。') };
          return { accepted: true, file: files[0], uploadFormat: 'xlsx', error: null };
        },
        expired: false,
        checkExpired: () => false,
        done,
        guardOwner: 'guard-field-files',
        requestClose: async () => true,
      };
    },
  },
  'shared/ui/ImportDialogShell.jsx': {
    ImportTemplateRow: p => ctx.React.createElement('div', { 'data-template-row': p.title }),
    ImportFilePicker: p => { pickerProps = p; return ctx.React.createElement('div', { 'data-picker': p.fileName || '' }); },
  },
};
for (const [k, v] of Object.entries(stubs)) ctx.__wbRuntime.setStub(k, v);
for (const out of compiled.outputs.slice(1)) vm.runInContext(out.code, ctx, { filename: out.path });
const { FieldFiles } = ctx.__wbRuntime.getModule('FieldFiles.jsx');
const onClose = () => {};
const cmd = commandStub({ phase: 'idle', busy: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, runRefresh: fn => fn() });
const baseProps = { scope: {}, snapshot: 's'.repeat(32), onRefreshSnapshot: async () => 't'.repeat(32), command: cmd, onClose, reload: async () => {}, onImported() {} };
const textOf = n => n == null || typeof n === 'boolean' ? '' : Array.isArray(n) ? n.map(textOf).join('') : typeof n === 'object' ? textOf(n.children !== undefined ? n.children : n.props && n.props.children) : String(n);
(async () => {
  const m = host.mount(FieldFiles, baseProps);
  await m.settle();
  const lastFlow = flowArgs.at(-1);
  assert.deepStrictEqual(Array.from(lastFlow.formats), ['xlsx']);
  assert.strictEqual('formatLocked' in lastFlow, false, '不得再传 formatLocked');
  assert.strictEqual('onCommitted' in lastFlow, false, '导入确收后的写后读归 FieldFiles 自己的写后读结算，不再经 useImportFlow 回调');
  assert.strictEqual('onReplace' in pickerProps, false, 'ImportFilePicker 不再传 onReplace');
  assert.strictEqual('fileSize' in pickerProps, false, 'ImportFilePicker 不再传已移除的 fileSize');
  assert.strictEqual(pickerProps.subtitle, undefined, '未选文件时 subtitle 为 undefined');

  // 0 字节文件同样显示“0 字节 · 已选待预检”，不能退化为空或漏掉 0
  pickerProps.onFiles([{ name: 'empty.xlsx', size: 0 }]);
  await m.settle();
  assert.strictEqual(pickerProps.subtitle, '0 字节 · 已选待预检');
  assert.strictEqual('fileSize' in pickerProps, false);

  // 1. 选合法文件并预检，验证渲染真实 delta.summary 及预检通过后文件卡状态化副标题
  pickerProps.onFiles([{ name: 'first.xlsx', size: 128 }]);
  let tree = await m.settle();
  assert.strictEqual(pickerProps.subtitle, '128 字节 · 已选待预检');
  const previewBtn = walk(tree).find(n => n.type === 'button' && textOf(n) === '开始预检');
  previewBtn.props.onClick();
  tree = await m.settle();
  assert.strictEqual(previewCalls, 1);
  assert.strictEqual(pickerProps.subtitle, 'XLSX · 2 行 · 预检通过，尚未写入报工', '预检通过后文件卡副标题不得继续写“已选待预检”');
  const fullText = textOf(tree);
  assert(fullText.includes('写入：数量 0；实际设备 M1 · Lathe'), fullText);
  assert(fullText.includes('补齐：备注 补记'), fullText);

  // 1b. command.busy 与 command.unconfirmed 下文件卡副标题立即切换，绝不继续宣称“尚未写入报工”
  tree = m.render({ ...baseProps, command: { ...cmd, phase: 'sending', busy: true, unconfirmed: false } });
  assert.strictEqual(pickerProps.subtitle, 'XLSX · 2 行 · 正在导入报工…');
  assert(!pickerProps.subtitle.includes('尚未写入报工'));
  assert(!textOf(tree).includes('尚未写入报工'));

  tree = m.render({ ...baseProps, command: { ...cmd, phase: 'rejected', busy: false, unconfirmed: true, isUnconfirmed: () => true } });
  assert.strictEqual(pickerProps.subtitle, 'XLSX · 2 行 · 上次导入结果待核对');
  assert(!pickerProps.subtitle.includes('尚未写入报工'));
  assert(!textOf(tree).includes('尚未写入报工'));

  tree = m.render(baseProps);
  assert.strictEqual(pickerProps.subtitle, 'XLSX · 2 行 · 预检通过，尚未写入报工');

  // 2. 原生文件框取消（空列表）与多文件/非法后缀（accepted: false）：保留 first.xlsx 与原预检表和预检副标题
  pickerProps.onFiles([]);
  tree = await m.settle();
  assert.strictEqual(pickerProps.fileName, 'first.xlsx');
  assert.strictEqual(pickerProps.subtitle, 'XLSX · 2 行 · 预检通过，尚未写入报工');
  assert(textOf(tree).includes('写入：数量 0；实际设备 M1 · Lathe'));

  pickerProps.onFiles([{ name: 'a.xlsx', size: 10 }, { name: 'b.xlsx', size: 10 }]);
  tree = await m.settle();
  assert.strictEqual(pickerProps.fileName, 'first.xlsx', '多文件误选不得清空已选文件');
  assert.strictEqual(pickerProps.subtitle, 'XLSX · 2 行 · 预检通过，尚未写入报工');
  assert(textOf(tree).includes('写入：数量 0；实际设备 M1 · Lathe'), '多文件误选不得撤下已有预检');
  assert(textOf(tree).includes('一次只能上传一个文件。'));

  // 3. 选新合法文件（accepted: true）：替换文件并清旧预检与旧错误，回到初选待预检副标题
  pickerProps.onFiles([{ name: 'second.xlsx', size: 256 }]);
  tree = await m.settle();
  assert.strictEqual(pickerProps.fileName, 'second.xlsx');
  assert.strictEqual(pickerProps.subtitle, '256 字节 · 已选待预检');
  assert(!textOf(tree).includes('写入：数量 0；实际设备 M1 · Lathe'), '换入合法新文件后清旧预检');
  assert(!textOf(tree).includes('一次只能上传一个文件。'));

  // 4. 预检报错后进入重检态，副标题如实提示“上次预检已失效或未通过，请重新预检或更换文件”；
  //    无预检态下若存在未决提交或正在重放，优先展示未决/导入状态
  previewResponse = () => { throw kit.failure('文件表头与报工模板不一致。'); };
  walk(tree).find(n => n.type === 'button' && textOf(n) === '开始预检').props.onClick();
  tree = await m.settle();
  assert.strictEqual(pickerProps.subtitle, '上次预检已失效或未通过，请重新预检或更换文件');
  assert(textOf(tree).includes('文件表头与报工模板不一致。'));
  m.render({ ...baseProps, command: { ...cmd, phase: 'rejected', busy: false, unconfirmed: true, isUnconfirmed: () => true } });
  assert.strictEqual(pickerProps.subtitle, '上次导入结果待核对');
  m.render({ ...baseProps, command: { ...cmd, phase: 'sending', busy: true, unconfirmed: true, isUnconfirmed: () => true } });
  assert.strictEqual(pickerProps.subtitle, '正在导入报工…');
  m.unmount();
  console.log(JSON.stringify({ ok: true }));
})().catch(err => { console.error(err); process.exit(1); });
"""
    completed = run_node(["-e", script], cwd=root)
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["ok"] is True


def test_field_file_confirm_skips_preview_deltas_and_resource_preload_narrows_to_target(field_api, monkeypatch):
    """D8.2：文件确认路径不构造 delta 与资源展示名；PreparedReportBatch 不含 row_deltas；
    新报工仅预载自身载荷资源，不误载同工序其他历史报工的无关设备人员。"""
    from core.services.workbench.execution import field_report_files as frf_mod
    from core.services.workbench.execution.production_report_prepare import PreparedReportBatch
    from core.services.workbench.execution.production_report_resources import ReportResourceValidator

    api, case = field_api, field_api.case
    assert "row_deltas" not in PreparedReportBatch.__dataclass_fields__

    # 先登记一台无关设备/人员的历史报工，验证后续单条报工与文件确认不再预载历史报工的无关资源
    case.conn.executescript(
        """
        INSERT INTO Machines(machine_id, name, status) VALUES ('M_HIST', '历史设备', 'active');
        INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M_HIST', 'T1');
        INSERT INTO Operators(operator_id, name, status) VALUES ('O_HIST', '历史人员', 'active');
        INSERT INTO OperatorMachine(operator_id, machine_id) VALUES ('O_HIST', 'M_HIST');
        """
    )
    case.conn.commit()
    m_hist_ref = case.ref("machine", "M_HIST")
    o_hist_ref = case.ref("operator", "O_HIST")
    case.command(
        "create",
        case.task(1, case.op_id),
        case.values(
            1,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T08:30:00",
            effective_processing_hours=0.5,
            actual_machine_ref=m_hist_ref,
            actual_operator_ref=o_hist_ref,
        ),
    )

    [tpl_row] = _template_rows(api)
    new_row = dict(
        tpl_row,
        report_no="BG-CONFIRM-NODELTA-1",
        completed_quantity=1,
        actual_start="2026-09-09T09:00:00",
        actual_end="2026-09-09T09:30:00",
        effective_processing_hours=0.5,
        machine_label="M1",
        operator_label="O1",
    )
    preview = success(api.upload(encode_reports([new_row], summaries=(), metadata=())))
    assert preview["data"]["can_confirm"] is True

    preloaded_sets = []
    orig_preload = ReportResourceValidator.preload

    def track_preload(self, refs):
        preloaded_sets.append(set(refs))
        return orig_preload(self, refs)

    from core.services.workbench.execution.production_report import WorkbenchProductionReportService

    confirm_preparations = []
    orig_prepare = WorkbenchProductionReportService.prepare_file_batch

    def track_prepare(self, *args, **kwargs):
        prepared = orig_prepare(self, *args, **kwargs)
        confirm_preparations.append(prepared)
        return prepared

    monkeypatch.setattr(ReportResourceValidator, "preload", track_preload)
    monkeypatch.setattr(WorkbenchProductionReportService, "prepare_file_batch", track_prepare)
    monkeypatch.setattr(frf_mod, "_build_row_delta", lambda *_a, **_kw: pytest.fail("confirm 不得构造展示 delta"))
    confirmed = success(api.client.post(BASE + "/files/confirm", json=api.confirm_body(preview)))
    assert confirmed["result"] == "committed"
    assert len(confirm_preparations) == 1 and confirm_preparations[0].preview_deltas is None
    assert preloaded_sets and all(m_hist_ref not in s and o_hist_ref not in s for s in preloaded_sets)


@pytest.mark.parametrize("drifts", [1, 2], ids=["unrelated-commit-retries", "drift-twice-stale"])
def test_field_file_confirm_prepares_outside_any_transaction_while_another_writer_commits(field_api, monkeypatch, drifts):
    """三段式导入确认：读快照外核对整批报工时本线程没有 SQLite 事务、本连接不发一条 SQL，生产默认 DELETE 回滚日志
    模式下另一条连接（busy_timeout=200ms）能立刻 BEGIN IMMEDIATE → INSERT → COMMIT。那次提交推进了写入标记：漂移
    一轮时锁外重读重算后照常写入这批报工；连续两轮漂移返回 snapshot_stale，报工与命令回执一行都不写。"""
    import sqlite3
    from contextlib import closing

    from core.infrastructure.transaction import has_active_transaction_on_current_thread
    from core.services.workbench.execution.production_report import WorkbenchProductionReportService

    api = field_api
    statements = traced_statements(api)
    [row] = _template_rows(api)
    preview = success(api.upload(encode_reports([_filled(row)], summaries=(), metadata=())))
    assert preview["data"]["can_confirm"] is True
    windows, prepare = [], WorkbenchProductionReportService.prepare_file_batch

    def prepare_outside_transactions(service, *args, **kwargs):
        window = {"in_transaction": has_active_transaction_on_current_thread() or service.conn.in_transaction}
        traced = len(statements)
        try:
            if len(windows) < drifts:
                with closing(sqlite3.connect(api.path, timeout=0.2, isolation_level=None)) as other:
                    other.execute("PRAGMA busy_timeout = 200")
                    window["journal_mode"] = other.execute("PRAGMA journal_mode").fetchone()[0]
                    other.execute("BEGIN IMMEDIATE")
                    other.execute("INSERT INTO Suppliers(supplier_id,name) VALUES (?,?)",
                                  ("LOCK-FREE-" + str(len(windows)), "并发写者"))
                    other.execute("COMMIT")
            return prepare(service, *args, **kwargs)
        finally:
            window["sql"] = statements[traced:]
            windows.append(window)

    monkeypatch.setattr(WorkbenchProductionReportService, "prepare_file_batch", prepare_outside_transactions)
    body = api.confirm_body(preview)
    response = api.client.post(BASE + "/files/confirm", json=body)

    assert statements
    assert [(window["in_transaction"], window["sql"]) for window in windows] == [(False, [])] * 2
    assert [window["journal_mode"] for window in windows[:drifts]] == ["delete"] * drifts
    conn = api.case.conn
    assert conn.execute("SELECT COUNT(*) FROM Suppliers WHERE supplier_id LIKE 'LOCK-FREE-%'").fetchone()[0] == drifts
    reports = conn.execute("SELECT COUNT(*) FROM WorkbenchProductionReports").fetchone()[0]
    receipts = conn.execute("SELECT COUNT(*) FROM WorkbenchCommandReceipts WHERE request_key=?",
                            (body["request_key"],)).fetchone()[0]
    if drifts == 1:
        assert success(response)["result"] == "committed"
        assert (reports, receipts) == (1, 1)
    else:
        assert response.status_code == 409, response.get_data(as_text=True)
        assert response.get_json()["error"]["code"] == "snapshot_stale"
        assert (reports, receipts) == (0, 0)


def test_field_file_preview_blank_template_and_rejected_rows_publish_exact_blocked_reasons(field_api):
    """R8-A6：原样上传空白模板预检仅报“没有可导入的实际记录”（不含“有问题行”）；含拒绝行时仅报“存在未通过检查的行”。"""
    api = field_api
    reading = api.read()
    template = api.client.post(
        BASE + "/files/template",
        json={**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]},
    )
    assert template.status_code == 200

    blank_preview = success(api.upload(template.data))["data"]
    assert blank_preview["can_confirm"] is False
    assert blank_preview["summary"]["blank"] >= 1
    assert blank_preview["summary"]["rejected"] == 0
    assert blank_preview["write_context"]["capabilities"] == {"import_confirm": False}
    assert blank_preview["write_context"]["blocked_reasons"] == [
        {
            "code": "constraint_conflict",
            "message": "文件里没有可导入的实际记录，一条报工都没有写入。请填写报工记录后点「选择文件」重新选择，再点「开始预检」。",
        }
    ]
    assert "有问题行" not in blank_preview["write_context"]["blocked_reasons"][0]["message"]

    [tpl_row] = decode_reports(template.data, parsed_times={})
    bad_row = report_export_row(
        tpl_row["values"],
        completed_quantity=1,
        actual_start="2026-09-09 08:00:00",
        actual_end="2026-09-09 09:00:00",
        effective_processing_hours=1.0,
        machine_label="UNKNOWN-M",
        operator_label="O1",
    )
    rejected_preview = success(api.upload(encode_reports([bad_row], summaries=(), metadata=())))["data"]
    assert rejected_preview["can_confirm"] is False
    assert rejected_preview["summary"]["rejected"] == 1
    assert rejected_preview["write_context"]["capabilities"] == {"import_confirm": False}
    assert rejected_preview["write_context"]["blocked_reasons"] == [
        {
            "code": "constraint_conflict",
            "message": "文件里存在未通过检查的行，一条报工都没有写入。请修好文件后点「选择文件」重新选择，再点「开始预检」。",
        }
    ]
