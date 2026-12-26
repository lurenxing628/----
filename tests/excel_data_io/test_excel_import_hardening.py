"""现行导出文字防止公式注入、控制字符拒绝、超长静默截断与 CRLF 保留契约。"""

from __future__ import annotations

import io
import os
import tempfile

import openpyxl
import pytest
from openpyxl.worksheet._writer import ALL_TEMP_FILES

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.common.excel_templates import (
    XLSX_MAX_CELL_CHARS,
    sanitize_export_cell,
)
from core.services.report.exporters.xlsx import (
    export_execution_review_xlsx,
    export_report_table_xlsx,
)
from core.services.workbench.facts.export_cells import boolean_text, csv_cell, detail_text, local_time_text
from core.services.workbench.report.catalog import CATALOG_COLUMNS

_OVERDUE_HEADERS = [label for _, label in CATALOG_COLUMNS["overdue"]]


def _overdue_row(**overrides) -> list:
    values = {
        "batch_label": "B1",
        "part_name": "轴承座",
        "bucket_label": "实际超期",
        "due_date": "2026-10-01",
        "finish_time": "2026-10-02 10:00:00",
        "delay_hours": 10.0,
        "delay_summary": "",
        "delay_explanation": "",
        "delay_gap_text": "",
        "delay_suggestion": "",
    }
    values.update(overrides)
    return [values[key] for key, _ in CATALOG_COLUMNS["overdue"]]


def test_export_cells_escape_formula_like_strings() -> None:
    """导出到 CSV 的文字里，会被当公式起头的字符必须先加单引号，且不静默删改原文字符。"""
    assert sanitize_export_cell("=cmd|' /C calc'!A0") == "'=cmd|' /C calc'!A0"
    assert sanitize_export_cell(" =1+1") == "' =1+1"
    assert sanitize_export_cell("\t=1+1") == "'\t=1+1"
    assert sanitize_export_cell("+SUM(1,1)") == "'+SUM(1,1)"
    assert sanitize_export_cell("-1") == "'-1"
    assert sanitize_export_cell("@A1") == "'@A1"
    assert sanitize_export_cell("正常文字") == "正常文字"
    assert sanitize_export_cell(123) == 123
    assert sanitize_export_cell("甲\x00乙\x07") == "甲\x00乙\x07"
    assert sanitize_export_cell("甲\t乙\n丙") == "甲\t乙\n丙"


def test_export_cells_keep_numeric_text_as_text_and_write_local_times_and_yes_no() -> None:
    """分析类导出的公共单元格：数字样式的文本加撇，数按最短十进制不加撇，时刻把 T 换成空格并保留小数秒。"""
    for text in ("000001", "1234567890123456", "1e5", "-2.5e-3", ".5"):
        assert csv_cell(text) == "'" + text
    assert (csv_cell(7), csv_cell(7.0), csv_cell(1e-07), csv_cell(-3)) == ("7", "7", "0.0000001", "-3")
    assert (csv_cell("=SUM(A1)"), csv_cell("@A1"), csv_cell("\t甲")) == ("'=SUM(A1)", "'@A1", "'\t甲")
    assert (csv_cell("D2609-1"), csv_cell("甲乙"), csv_cell(None)) == ("D2609-1", "甲乙", "")
    assert csv_cell(True) is True
    assert local_time_text("2026-09-09T10:00:00") == "2026-09-09 10:00:00"
    assert local_time_text("2026-09-09T10:00:00.123456") == "2026-09-09 10:00:00.123456"
    assert (local_time_text("2026-09-09 10:00:00"), local_time_text(None)) == ("2026-09-09 10:00:00", None)
    assert (boolean_text(True), boolean_text(False), boolean_text(None)) == ("是", "否", None)
    two = [[("设备编号", "M1"), ("是否主要", "是")], [("设备编号", "M2"), ("是否主要", "否")]]
    assert detail_text(two) == "设备编号：M1 · 是否主要：是；设备编号：M2 · 是否主要：否"
    assert detail_text([[("工号", "W01")]]) == "工号：W01"
    assert (detail_text([]), detail_text([], empty="未选")) == ("无", "未选")


@pytest.mark.parametrize("case_kind", ["plain_overlong", "escaped_overlong"])
def test_native_report_xlsx_exporters_reject_overlong_cells_instead_of_truncating(case_kind: str) -> None:
    overlong = "x" * (XLSX_MAX_CELL_CHARS + 1) if case_kind == "plain_overlong" else "=" + "x" * XLSX_MAX_CELL_CHARS
    util_headers = [label for _, label in CATALOG_COLUMNS["utilization"]]
    util_row = [overlong, "设备", 8.0, 1, 8.0, 100.0, 8.0, 0.0, 0.0, ""]
    downtime_headers = [label for _, label in CATALOG_COLUMNS["downtime"]]
    downtime_row = [overlong, 2.0, 1, 1.0, 1]
    review_row = {
        "batch_id_label": "B1",
        "operation_label": overlong,
        "planned_start_time_label": "2026-10-01 08:00",
        "actual_start_time_label": "2026-10-01 08:00",
        "start_deviation_label": "0",
        "planned_end_time_label": "2026-10-01 10:00",
        "actual_end_time_label": "2026-10-01 10:00",
        "end_deviation_label": "0",
        "planned_resource_label": "M1",
        "actual_resource_label": "M1",
        "feedback_status_label": "已完工",
    }

    for call in (
        lambda: export_report_table_xlsx(
            "超期批次", _OVERDUE_HEADERS, [_overdue_row(part_name=overlong)], summary_rows=[["计划编号", "P1"]]
        ),
        lambda: export_report_table_xlsx("资源负荷", util_headers, [util_row], summary_rows=[["计划编号", "P1"]]),
        lambda: export_report_table_xlsx(
            "停机影响", downtime_headers, [downtime_row], summary_rows=[["计划编号", "P1"]]
        ),
        lambda: export_execution_review_xlsx([review_row], summary_rows=[["计划编号", "P1"]]),
        lambda: export_report_table_xlsx("超期批次", _OVERDUE_HEADERS, [], summary_rows=[["计划编号", overlong]]),
    ):
        with pytest.raises(WorkbenchCommandRejected) as exc_info:
            call()
        assert exc_info.value.code == "export_too_large"
        assert exc_info.value.status == 413


def test_native_xlsx_preserves_raw_text_without_extra_apostrophe_and_rejects_control_chars() -> None:
    stream = export_report_table_xlsx(
        "超期批次",
        _OVERDUE_HEADERS,
        [_overdue_row(batch_label="'A100", part_name="=1+1", bucket_label="-10A")],
        summary_rows=[["计划编号", "=plan-01"], ["数据版本编号", "+snap-02"], ["筛选范围", "=not-an-identity"]],
    )
    try:
        wb = openpyxl.load_workbook(io.BytesIO(stream.read()), read_only=False, data_only=False)
    finally:
        stream.close()
    try:
        summary_cells = list(wb["查询摘要"].iter_rows(min_row=2, max_row=4))
        assert [(row[0].value, row[1].value, row[1].data_type, row[1].number_format) for row in summary_cells] == [
            ("计划编号", "=plan-01", "s", "@"),
            ("数据版本编号", "+snap-02", "s", "@"),
            ("筛选范围", "=not-an-identity", "s", "@"),
        ]
        detail_ws = wb["超期批次"]
        headers = [cell.value for cell in detail_ws[1]]
        detail_row = next(detail_ws.iter_rows(min_row=2, max_row=2))
        by_header = {headers[idx]: detail_row[idx] for idx in range(len(headers))}
        assert [
            (by_header[name].value, by_header[name].data_type, by_header[name].number_format)
            for name in ("批次", "零件", "风险类别")
        ] == [
            ("'A100", "s", "@"),
            ("=1+1", "s", "@"),
            ("-10A", "s", "@"),
        ]
    finally:
        wb.close()

    for bad_text in ("=plan\x00-01", "+snap\x07-02"):
        with pytest.raises(WorkbenchCommandRejected) as exc_info:
            export_report_table_xlsx("超期批次", _OVERDUE_HEADERS, [], summary_rows=[["计划编号", bad_text]])
        assert exc_info.value.code == "invalid_export_character"
        assert exc_info.value.status == 422


def test_write_only_xlsx_rejection_cleans_up_openpyxl_temp_files(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    overlong = "x" * (XLSX_MAX_CELL_CHARS + 1)
    before_tracked = set(ALL_TEMP_FILES)

    with pytest.raises(WorkbenchCommandRejected) as exc_info:
        export_report_table_xlsx(
            "超期批次", _OVERDUE_HEADERS, [_overdue_row(part_name=overlong)], summary_rows=[["计划编号", "P1"]]
        )

    assert exc_info.value.code == "export_too_large"
    assert {name for name in os.listdir(tmp_path) if name.startswith("openpyxl.")} == set()
    assert set(ALL_TEMP_FILES) - before_tracked == set()


def test_report_xlsx_exporters_preserve_cr_and_crlf() -> None:
    cr_text = "甲\r\n乙\r丙"
    stream = export_report_table_xlsx(
        "超期批次",
        _OVERDUE_HEADERS,
        [_overdue_row(part_name=cr_text)],
        summary_rows=[["说明", cr_text]],
    )
    try:
        archive_bytes = stream.read()
    finally:
        stream.close()
    wb = openpyxl.load_workbook(io.BytesIO(archive_bytes), read_only=False, data_only=False)
    try:
        assert wb["查询摘要"]["B2"].value == cr_text
        detail_ws = wb["超期批次"]
        headers = [cell.value for cell in detail_ws[1]]
        part_col = headers.index("零件") + 1
        assert detail_ws.cell(2, part_col).value == cr_text
    finally:
        wb.close()
