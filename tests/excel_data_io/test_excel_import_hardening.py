"""现行导出文字防止公式注入与超长静默截断。"""

import io
import os
import tempfile
import zipfile

import openpyxl
import pytest
from openpyxl.worksheet._writer import ALL_TEMP_FILES, WorksheetWriter

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.common.excel_templates import XLSX_MAX_CELL_CHARS, sanitize_export_cell
from core.services.report.exporters.xlsx import (
    export_downtime_impact_xlsx,
    export_execution_review_xlsx,
    export_overdue_xlsx,
    export_utilization_xlsx,
)
from core.services.workbench.facts.export_cells import boolean_text, csv_cell, detail_text, local_time_text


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
    # 排产历史是原始证据，行里的布尔由 csv 模块原样写成 True/False；分析类导出的是否在组行时写成“是 / 否”。
    assert csv_cell(True) is True
    assert local_time_text("2026-09-09T10:00:00") == "2026-09-09 10:00:00"
    assert local_time_text("2026-09-09T10:00:00.123456") == "2026-09-09 10:00:00.123456"
    assert (local_time_text("2026-09-09 10:00:00"), local_time_text(None)) == ("2026-09-09 10:00:00", None)
    assert (boolean_text(True), boolean_text(False), boolean_text(None)) == ("是", "否", None)
    # 结构化明细格与页面明细同一写法：同一条内“ · ”，各条之间“；”，一条也没有写“无”或页面这一格的叫法。
    two = [[("设备编号", "M1"), ("是否主要", "是")], [("设备编号", "M2"), ("是否主要", "否")]]
    assert detail_text(two) == "设备编号：M1 · 是否主要：是；设备编号：M2 · 是否主要：否"
    assert detail_text([[("工号", "W01")]]) == "工号：W01"
    assert (detail_text([]), detail_text([], empty="未选")) == ("无", "未选")


@pytest.mark.parametrize("write_only", [False, True])
@pytest.mark.parametrize("case_kind", ["plain_overlong", "escaped_overlong"])
def test_native_report_xlsx_exporters_reject_overlong_cells_instead_of_truncating(
    write_only: bool,
    case_kind: str,
) -> None:
    overlong_cell = "x" * (XLSX_MAX_CELL_CHARS + 1) if case_kind == "plain_overlong" else "=" + "x" * XLSX_MAX_CELL_CHARS
    overdue_item = {
        "bucket_label": "已超期",
        "batch_id": "B1",
        "part_no": "P1",
        "part_name": overlong_cell,
        "quantity": 1,
        "due_date": "2026-10-01",
        "finish_time": "2026-10-02 10:00",
        "as_of_time": "2026-10-02 10:00",
        "delay_days": 1,
        "delay_hours": 10.0,
        "delay_summary": "",
        "delay_explanation": "",
        "delay_gap_text": "",
        "delay_suggestion": "",
    }
    utilization_machine = {
        "machine_id": "M1",
        "machine_name": overlong_cell,
        "hours": 8.0,
        "task_count": 1,
        "capacity_hours": 8.0,
        "utilization": 1.0,
        "summed_load_hours": 8.0,
        "overlap_hours": 0.0,
        "outside_calendar_hours": 0.0,
        "utilization_percent": 100.0,
        "metric_version": "v1",
        "availability_note": "",
    }
    downtime_machine = {
        "machine_id": "M1",
        "machine_name": overlong_cell,
        "downtime_hours": 2.0,
        "downtime_count": 1,
        "schedule_overlap_hours": 1.0,
        "schedule_overlap_count": 1,
    }
    review_row = {
        "batch_id_label": "B1",
        "operation_label": overlong_cell,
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
        lambda: export_overdue_xlsx([overdue_item], summary_rows=[["计划编号", "P1"]], write_only=write_only),
        lambda: export_utilization_xlsx([utilization_machine], [], summary_rows=[["计划编号", "P1"]], write_only=write_only),
        lambda: export_downtime_impact_xlsx([downtime_machine], summary_rows=[["计划编号", "P1"]], write_only=write_only),
        lambda: export_execution_review_xlsx([review_row], summary_rows=[["计划编号", "P1"]], write_only=write_only),
        lambda: export_overdue_xlsx([], summary_rows=[["计划编号", overlong_cell]], write_only=write_only),
    ):
        with pytest.raises(WorkbenchCommandRejected) as exc_info:
            call()
        assert exc_info.value.code == "export_too_large"
        assert exc_info.value.status == 413


@pytest.mark.parametrize("write_only", [False, True])
def test_native_xlsx_preserves_raw_text_without_extra_apostrophe_and_rejects_control_chars(
    write_only: bool,
) -> None:
    stream = export_overdue_xlsx(
        [
            {
                "bucket_label": "已超期",
                "batch_id": "'A100",
                "part_no": "=1+1",
                "part_name": "-10A",
                "quantity": 1,
                "due_date": "2026-10-01",
                "finish_time": "2026-10-02 10:00",
                "as_of_time": "2026-10-02 10:00",
                "delay_days": 1,
                "delay_hours": 10.0,
                "delay_summary": "",
                "delay_explanation": "",
                "delay_gap_text": "",
                "delay_suggestion": "",
            }
        ],
        summary_rows=[
            ["计划编号", "=plan-01"],
            ["数据版本编号", "+snap-02"],
            ["筛选范围", "=not-an-identity"],
        ],
        write_only=write_only,
    )
    wb = openpyxl.load_workbook(io.BytesIO(stream.read()), read_only=False, data_only=False)
    try:
        summary_cells = list(wb["查询摘要"].iter_rows(min_row=2, max_row=4))
        assert [(row[0].value, row[1].value, row[1].data_type, row[1].number_format) for row in summary_cells] == [
            ("计划编号", "=plan-01", "s", "@"),
            ("数据版本编号", "+snap-02", "s", "@"),
            ("筛选范围", "=not-an-identity", "s", "@"),
        ]
        detail_row = next(wb["超期清单"].iter_rows(min_row=2, max_row=2))
        assert [(detail_row[idx].value, detail_row[idx].data_type, detail_row[idx].number_format) for idx in (1, 2, 3)] == [
            ("'A100", "s", "@"),
            ("=1+1", "s", "@"),
            ("-10A", "s", "@"),
        ]
    finally:
        wb.close()

    for bad_text in ("=plan\x00-01", "+snap\x07-02"):
        with pytest.raises(WorkbenchCommandRejected) as exc_info:
            export_overdue_xlsx([], summary_rows=[["计划编号", bad_text]], write_only=write_only)
        assert exc_info.value.code == "invalid_export_character"
        assert exc_info.value.status == 422


@pytest.fixture
def openpyxl_temp_dir(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """openpyxl 的临时文件建在 tempfile 的默认目录；改到本用例独占目录，并行时只核对自己的文件。"""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return tmp_path


def _openpyxl_temp_files(directory) -> set:
    return {name for name in os.listdir(directory) if name.startswith("openpyxl.")}


def test_write_only_xlsx_rejection_cleans_up_openpyxl_temp_files(openpyxl_temp_dir) -> None:
    overlong_cell = "x" * (XLSX_MAX_CELL_CHARS + 1)
    overdue_item = {
        "bucket_label": "已超期",
        "batch_id": "B1",
        "part_no": "P1",
        "part_name": overlong_cell,
        "quantity": 1,
        "due_date": "2026-10-01",
        "finish_time": "2026-10-02 10:00",
        "as_of_time": "2026-10-02 10:00",
        "delay_days": 1,
        "delay_hours": 10.0,
        "delay_summary": "",
        "delay_explanation": "",
        "delay_gap_text": "",
        "delay_suggestion": "",
    }
    before_tracked = set(ALL_TEMP_FILES)

    with pytest.raises(WorkbenchCommandRejected) as exc_info:
        export_overdue_xlsx([overdue_item], summary_rows=[["计划编号", "P1"]], write_only=True)

    assert exc_info.value.code == "export_too_large"
    assert _openpyxl_temp_files(openpyxl_temp_dir) == set()
    assert set(ALL_TEMP_FILES) - before_tracked == set()


def test_write_only_xlsx_save_oserror_is_not_masked_by_cleanup_and_leaves_no_temp_files(
    monkeypatch: pytest.MonkeyPatch, openpyxl_temp_dir
) -> None:
    overdue_item = {
        "bucket_label": "已超期",
        "batch_id": "B1",
        "part_no": "P1",
        "part_name": "轴承座",
        "quantity": 1,
        "due_date": "2026-10-01",
        "finish_time": "2026-10-02 10:00",
        "as_of_time": "2026-10-02 10:00",
        "delay_days": 1,
        "delay_hours": 10.0,
        "delay_summary": "",
        "delay_explanation": "",
        "delay_gap_text": "",
        "delay_suggestion": "",
    }

    def fail_archive_write(self, filename, arcname=None, compress_type=None, compresslevel=None):
        raise OSError("simulated disk full")

    monkeypatch.setattr(zipfile.ZipFile, "write", fail_archive_write)
    before_tracked = set(ALL_TEMP_FILES)

    with pytest.raises(OSError, match="simulated disk full"):
        export_overdue_xlsx([overdue_item], summary_rows=[["计划编号", "P1"]], write_only=True)

    assert _openpyxl_temp_files(openpyxl_temp_dir) == set()
    assert set(ALL_TEMP_FILES) - before_tracked == set()


def test_write_only_xlsx_first_sheet_cleanup_failure_neither_masks_rejection_nor_skips_later_sheets(
    monkeypatch: pytest.MonkeyPatch, openpyxl_temp_dir
) -> None:
    overlong_cell = "x" * (XLSX_MAX_CELL_CHARS + 1)
    overdue_item = {
        "bucket_label": "已超期",
        "batch_id": "B1",
        "part_no": "P1",
        "part_name": overlong_cell,
        "quantity": 1,
        "due_date": "2026-10-01",
        "finish_time": "2026-10-02 10:00",
        "as_of_time": "2026-10-02 10:00",
        "delay_days": 1,
        "delay_hours": 10.0,
        "delay_summary": "",
        "delay_explanation": "",
        "delay_gap_text": "",
        "delay_suggestion": "",
    }
    orig_cleanup = WorksheetWriter.cleanup
    cleanup_writers = []

    def flaky_cleanup(self: WorksheetWriter) -> None:
        cleanup_writers.append(self)
        if len(cleanup_writers) == 1:
            raise PermissionError("simulated first sheet cleanup lock")
        orig_cleanup(self)

    monkeypatch.setattr(WorksheetWriter, "cleanup", flaky_cleanup)
    before_tracked = set(ALL_TEMP_FILES)
    try:
        with pytest.raises(WorkbenchCommandRejected) as exc_info:
            export_overdue_xlsx([overdue_item], summary_rows=[["计划编号", "P1"]], write_only=True)

        assert exc_info.value.code == "export_too_large"
        assert exc_info.value.status == 413
        assert len(cleanup_writers) == 2
        second_sheet_temp = cleanup_writers[1].out
        assert not os.path.exists(second_sheet_temp)
        assert second_sheet_temp not in ALL_TEMP_FILES
    finally:
        for writer in cleanup_writers:
            if os.path.exists(writer.out):
                orig_cleanup(writer)

    assert _openpyxl_temp_files(openpyxl_temp_dir) == set()
    assert set(ALL_TEMP_FILES) - before_tracked == set()


def test_write_only_xlsx_writer_close_oserror_still_cleans_up_temp_files_and_preserves_rejection(
    monkeypatch: pytest.MonkeyPatch, openpyxl_temp_dir
) -> None:
    overlong_cell = "x" * (XLSX_MAX_CELL_CHARS + 1)
    overdue_item = {
        "bucket_label": "已超期",
        "batch_id": "B1",
        "part_no": "P1",
        "part_name": overlong_cell,
        "quantity": 1,
        "due_date": "2026-10-01",
        "finish_time": "2026-10-02 10:00",
        "as_of_time": "2026-10-02 10:00",
        "delay_days": 1,
        "delay_hours": 10.0,
        "delay_summary": "",
        "delay_explanation": "",
        "delay_gap_text": "",
        "delay_suggestion": "",
    }
    orig_close = WorksheetWriter.close
    closed_writers = []

    def fail_close_on_xml_flush(self: WorksheetWriter) -> None:
        closed_writers.append(self)
        orig_close(self)
        raise OSError("simulated disk full on XML flush")

    monkeypatch.setattr(WorksheetWriter, "close", fail_close_on_xml_flush)
    before_tracked = set(ALL_TEMP_FILES)

    with pytest.raises(WorkbenchCommandRejected) as exc_info:
        export_overdue_xlsx([overdue_item], summary_rows=[["计划编号", "P1"]], write_only=True)

    assert exc_info.value.code == "export_too_large"
    assert exc_info.value.status == 413
    assert len(closed_writers) == 2
    for writer in closed_writers:
        # 临时文件确实建在独占目录里，四条用例对这个目录的“无残留”核对才不是空转。
        assert os.path.dirname(writer.out) == str(openpyxl_temp_dir)
        assert not os.path.exists(writer.out)
        assert writer.out not in ALL_TEMP_FILES
    assert _openpyxl_temp_files(openpyxl_temp_dir) == set()
    assert set(ALL_TEMP_FILES) - before_tracked == set()


@pytest.mark.parametrize("write_only", [False, True])
def test_report_and_calibration_xlsx_exporters_preserve_cr_and_crlf(
    write_only: bool,
) -> None:
    import sqlite3
    from zipfile import ZIP_DEFLATED, ZipFile

    from core.models.workbench_calibration import METHOD_VERSION, CalibrationQuery
    from core.models.workbench_report import ReportScope
    from core.services.common.excel_templates import preserve_xlsx_archive_carriage_returns
    from core.services.report.report_engine import ReportEngine
    from core.services.workbench.calibration.export import COLUMNS as CAL_COLUMNS
    from core.services.workbench.calibration.export import export_calibration
    from core.services.workbench.report.exports import ensure_export_size, export_table
    from core.services.workbench.report.review_summary import summary

    cr_text = "甲\r\n乙\r丙"
    stream = export_overdue_xlsx(
        [
            {
                "bucket_label": "已超期",
                "batch_id": "B1",
                "part_no": "P1",
                "part_name": cr_text,
                "quantity": 1,
                "due_date": "2026-10-01",
                "finish_time": "2026-10-02 10:00",
                "as_of_time": "2026-10-02 10:00",
                "delay_days": 1,
                "delay_hours": 10.0,
                "delay_summary": "",
                "delay_explanation": "",
                "delay_gap_text": "",
                "delay_suggestion": "",
            }
        ],
        summary_rows=[["说明", cr_text]],
        write_only=write_only,
    )
    archive_bytes = stream.read()
    wb = openpyxl.load_workbook(io.BytesIO(archive_bytes), read_only=False, data_only=False)
    try:
        assert wb["查询摘要"]["B2"].value == cr_text
        assert wb["超期清单"]["D2"].value == cr_text
    finally:
        wb.close()

    if not write_only:
        # 无裸 \r 时原样返回同一 bytes 对象；含裸 \r 的 XML 部件精确改写为 &#13;。
        assert preserve_xlsx_archive_carriage_returns(archive_bytes) is archive_bytes
        raw_cr_zip = io.BytesIO()
        with ZipFile(io.BytesIO(archive_bytes), "r") as zin, ZipFile(raw_cr_zip, "w", ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                part_bytes = zin.read(item.filename)
                if item.filename == "xl/sharedStrings.xml" or item.filename.startswith("xl/worksheets/"):
                    part_bytes = part_bytes.replace(b"&#13;", b"\r")
                zout.writestr(item, part_bytes)
        patched_bytes = preserve_xlsx_archive_carriage_returns(raw_cr_zip.getvalue())
        reloaded = openpyxl.load_workbook(io.BytesIO(patched_bytes), read_only=False, data_only=False)
        try:
            assert reloaded["查询摘要"]["B2"].value == cr_text
            assert reloaded["超期清单"]["D2"].value == cr_text
        finally:
            reloaded.close()

    if write_only:
        conn = sqlite3.connect(":memory:")
        try:
            engine = ReportEngine(conn)
            decision = ensure_export_size(1)
            table_export = export_table(
                engine,
                {
                    "topic": "delivery",
                    "columns": [{"key": "note", "label": "备注"}],
                    "scope": ReportScope(plan_ref="b" * 48).scope(),
                    "scope_labels": {},
                    "provenance": cr_text,
                    "data_gaps": [cr_text],
                    "summary": summary([], []),
                    "plan": {"display_name": cr_text, "plan_ref": "b" * 48},
                },
                [{"note": cr_text, "processing_hours_applicable": True}],
                {"as_of": "2026-09-21T16:46:05", "snapshot_ref": "a" * 48},
                "xlsx",
                decision,
            )
        finally:
            conn.close()
        table_wb = openpyxl.load_workbook(io.BytesIO(table_export.data.read()), read_only=False, data_only=False)
        try:
            assert table_wb["范围与计算方式"]["B1"].value == cr_text
            assert table_wb["范围全部结果"]["A2"].value == cr_text
        finally:
            table_wb.close()

        from core.services.workbench.calibration.table import SOURCE_LABELS

        cal_row = {key: None for key, _ in CAL_COLUMNS}
        cal_row.update(
            part_no="P1",
            part_name=cr_text,
            sequence=10,
            operation_label=cr_text,
            source=next(iter(SOURCE_LABELS)),
            template_operation_ref="c" * 48,
            template_revision=1,
            template_snapshot="d" * 48,
            old_unit_hours=1.0,
            suggested_unit_hours=0.8,
            deviation_percent=-20.0,
            deviation_basis="relative",
            sample_count=5,
            candidate_count=5,
            sample_refs=[],
            sample_revisions=[],
            exclusion_reasons=[],
            method_version="v1",
            generated_at="2026-09-21T16:46:05",
            as_of="2026-09-21T16:46:05",
            snapshot_ref="a" * 48,
        )
        cal_export = export_calibration(
            CalibrationQuery(query=cr_text).scope(),
            [{"code": "template_lineage_missing", "message": cr_text}],
            [cal_row],
            {"as_of": "2026-09-21T16:46:05", "snapshot_ref": "a" * 48},
            "xlsx",
        )

        cal_wb = openpyxl.load_workbook(io.BytesIO(cal_export.data.read()), read_only=False, data_only=False)
        try:
            assert cal_wb["校准建议"]["B2"].value == cr_text
            assert cal_wb["校准建议"]["D2"].value == cr_text
            assert cal_wb["范围与计算方式"]["B4"].value == (
                "计算方法编号：" + METHOD_VERSION + " · 搜索：" + cr_text + " · 排序：图号 · 顺序：升序")
            assert cal_wb["范围与计算方式"]["B5"].value == cr_text
        finally:
            cal_wb.close()


def test_report_write_only_rollover_efbig_detaches_zip_and_closes_spool_without_unraisables(
    monkeypatch: pytest.MonkeyPatch, openpyxl_temp_dir
) -> None:
    """R3-MIN-8a：流式报表 XLSX 在滚盘临时流触发 EFBIG 时先置 archive.fp = None 再关闭临时流，零 ZipFile/SpooledTemporaryFile 析构二次刷盘异常。"""
    import errno
    import gc
    import sys

    unraisables = []
    real_SpooledTemporaryFile = tempfile.SpooledTemporaryFile

    def capped_spool(*args, **kwargs):
        kwargs["max_size"] = 512
        spool = real_SpooledTemporaryFile(*args, **kwargs)
        spool.write(b"x" * 1024)
        spool.seek(0)
        spool.truncate()
        raw = spool._file.raw
        orig_write = raw.write
        writes = 0

        def limited_write(data):
            nonlocal writes
            if writes >= 1:
                raise OSError(errno.EFBIG, "simulated EFBIG on spooled output")
            writes += 1
            return orig_write(data)

        raw.write = limited_write
        return spool

    monkeypatch.setattr(tempfile, "SpooledTemporaryFile", capped_spool)
    monkeypatch.setattr(sys, "unraisablehook", unraisables.append)
    before_tracked = set(ALL_TEMP_FILES)

    overdue_items = [
        {
            "bucket_label": "已超期",
            "batch_id": f"B-{idx}",
            "part_no": "P1",
            "part_name": "长文本零件-" + ("甲乙丙丁" * 50),
            "quantity": 1,
            "due_date": "2026-10-01",
            "finish_time": "2026-10-02 10:00",
            "as_of_time": "2026-10-02 10:00",
            "delay_days": 1,
            "delay_hours": 10.0,
            "delay_summary": "",
            "delay_explanation": "",
            "delay_gap_text": "",
            "delay_suggestion": "",
        }
        for idx in range(60)
    ]

    with pytest.raises(OSError) as exc_info:
        export_overdue_xlsx(overdue_items, summary_rows=[["计划编号", "P1"]], write_only=True)
    assert exc_info.value.errno == errno.EFBIG

    gc.collect()
    assert unraisables == []
    assert _openpyxl_temp_files(openpyxl_temp_dir) == set()
    assert set(ALL_TEMP_FILES) - before_tracked == set()


def test_instruction_sheet_enospc_cleans_up_all_write_only_sheet_temp_files(
    monkeypatch: pytest.MonkeyPatch, openpyxl_temp_dir
) -> None:
    """R3-MIN-8b：工艺、通用资源模板与物料 XLSX 在说明表写入第 2 行抛 ENOSPC 时，finally 经 wb.worksheets 清理全部临时 XML。"""
    import errno

    from openpyxl.worksheet._write_only import WriteOnlyWorksheet

    from core.models.workbench_table_descriptor import INSTRUCTION_SHEET
    from core.services.workbench.facts.file_writer import write_resource_file
    from core.services.workbench.material.file_codec import write_material_file
    from core.services.workbench.process.file_writer import write_xlsx as write_process_xlsx

    orig_append = WriteOnlyWorksheet.append
    instruction_rows_written = 0

    def fail_second_instruction_row(self: WriteOnlyWorksheet, row) -> None:
        nonlocal instruction_rows_written
        if self.title == INSTRUCTION_SHEET:
            instruction_rows_written += 1
            if instruction_rows_written >= 2:
                raise OSError(errno.ENOSPC, "simulated ENOSPC on instruction sheet row 2")
        orig_append(self, row)

    monkeypatch.setattr(WriteOnlyWorksheet, "append", fail_second_instruction_row)
    before_tracked = set(ALL_TEMP_FILES)

    for writer_call in (
        lambda: write_process_xlsx(
            "route",
            [{"business_code": "P-1", "label": "件一", "route_raw": "10: 车削", "remark": ""}],
            template=True,
        ),
        lambda: write_resource_file("machine", [], "xlsx", template=True),
        lambda: write_material_file([], "xlsx", template=True),
    ):
        instruction_rows_written = 0
        with pytest.raises(OSError) as exc_info:
            writer_call()
        assert exc_info.value.errno == errno.ENOSPC
        assert instruction_rows_written == 2
        assert _openpyxl_temp_files(openpyxl_temp_dir) == set()
        assert set(ALL_TEMP_FILES) - before_tracked == set()


def test_template_xlsx_mid_write_efbig_preserves_first_error_cleans_xml_and_emits_zero_unraisables(
    monkeypatch: pytest.MonkeyPatch, openpyxl_temp_dir
) -> None:
    """R4-MIN-4 + R4-MIN-10：真实 OS RLIMIT_FSIZE 写盘限额（3 类模板 × 4 档限额）与 SpooledTemporaryFile 落盘 EFBIG 下保留首错、零残留 XML、零 unraisable 异常。"""
    import errno
    import gc
    import subprocess
    import sys

    from core.services.workbench.facts import bounded_export_stream as bes_mod
    from core.services.workbench.facts.decision_metrics import metric_definitions
    from core.services.workbench.facts.file_writer import write_resource_file
    from core.services.workbench.history.export import write_history_export
    from core.services.workbench.material.file_codec import write_material_file
    from core.services.workbench.process.file_writer import write_xlsx as write_process_xlsx
    from core.services.workbench.run.decision_export import write_run_decision_export

    defs = metric_definitions()
    history_data = {
        "history_version": "decision-history-v1",
        "selection": {"entry": None, "reference": None},
        "comparison": {
            "conclusion": {"state": "unavailable", "message": "未选择对照条目", "reason": None},
            "conditions": {"state": "unavailable", "categories": [], "rows": []},
        },
        "totals": {"run": 0, "official": 0, "filtered": 0},
        "filters": {"timeline": "official", "reference_run_ref": None, "metric_keys": ["overdue_count"]},
        "resource_window": {"mode": "entry_default"},
        "metric_definitions": defs,
    }
    decision_data = {
        "run": {"run_ref": "a" * 48},
        "capture_ref": "a" * 48,
        "scope": {
            "comparison_mode": "candidates",
            "selected_candidate_ref": "b" * 48,
            "range_start": "2026-10-01T08:00:00",
            "range_end": "2026-10-02T08:00:00",
            "batch_count": 1,
            "operation_count": 1,
            "resource_view": "selected_batches",
            "resource_refs": {"machine": ["c" * 48], "operator": ["d" * 48]},
        },
        "baseline": {
            "kind": "candidate",
            "candidate_ref": "b" * 48,
            "baseline_ref": None,
            "version": None,
            "source_candidate_ref": None,
            "label": "候选一",
            "state": "available",
        },
        "recommendation": {
            "candidate_ref": "b" * 48,
            "recommendation_version": "decision-recommendation-v1",
        },
        "metric_definitions": defs,
        "candidates": [
            {
                "candidate_ref": "b" * 48,
                "label": "候选一",
                "status": "completed",
                "coverage": {"schedulable": {"state": "complete"}, "delivery": {"state": "complete"}},
                "metrics": {
                    d["key"]: {
                        "metric_version": d["metric_version"],
                        "scope": d["scope"],
                        "state": "complete",
                        "value": 1,
                        "known_subtotal": 1,
                        "known_count": 1,
                        "unknown_count": 0,
                        "total_count": 1,
                        "reason": None,
                    }
                    for d in defs
                },
                "deltas": {
                    d["key"]: {"reference_value": 1, "value": 0, "state": "comparable", "direction": "equal"}
                    for d in defs
                },
            }
        ],
        "export_filter_section": None,
        "export_filters": None,
        "export_filter_names": None,
    }
    decision_snapshot = {"snapshot_ref": "s" * 32, "as_of": "2026-10-01T08:00:00"}

    # 场景 A：子进程设置真实 OS RLIMIT_FSIZE（4 档限额 × 4 类写入器 = 16 次），覆盖 lxml C 流与 Python 文件流在 ws.append / preserve_carriage_returns / ZIP 落盘任意阶段触发真实 EFBIG。
    probe_code = """
import errno, gc, os, resource, sys
from openpyxl.worksheet._writer import ALL_TEMP_FILES
from core.services.workbench.facts.decision_metrics import metric_definitions
from core.services.workbench.facts.file_writer import write_resource_file
from core.services.workbench.history.export import write_history_export
from core.services.workbench.material.file_codec import write_material_file
from core.services.workbench.process.file_writer import write_xlsx as write_process_xlsx
from core.services.workbench.run.decision_export import write_run_decision_export

limit = int(sys.argv[1])
unraisables = []
sys.unraisablehook = unraisables.append
_soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
resource.setrlimit(resource.RLIMIT_FSIZE, (limit, hard))

defs = metric_definitions()
decision_data = {
    "run": {"run_ref": "a" * 48},
    "capture_ref": "a" * 48,
    "scope": {
        "comparison_mode": "candidates",
        "selected_candidate_ref": "b" * 48,
        "range_start": "2026-10-01T08:00:00",
        "range_end": "2026-10-02T08:00:00",
        "batch_count": 1,
        "operation_count": 1,
        "resource_view": "selected_batches",
        "resource_refs": {"machine": ["c" * 48], "operator": ["d" * 48]},
    },
    "baseline": {
        "kind": "candidate",
        "candidate_ref": "b" * 48,
        "baseline_ref": None,
        "version": None,
        "source_candidate_ref": None,
        "label": "候选一",
        "state": "available",
    },
    "recommendation": {
        "candidate_ref": "b" * 48,
        "recommendation_version": "decision-recommendation-v1",
    },
    "metric_definitions": defs,
    "candidates": [
        {
            "candidate_ref": "b" * 48,
            "label": "候选一",
            "status": "completed",
            "coverage": {"schedulable": {"state": "complete"}, "delivery": {"state": "complete"}},
            "metrics": {
                d["key"]: {
                    "metric_version": d["metric_version"],
                    "scope": d["scope"],
                    "state": "complete",
                    "value": 1,
                    "known_subtotal": 1,
                    "known_count": 1,
                    "unknown_count": 0,
                    "total_count": 1,
                    "reason": None,
                }
                for d in defs
            },
            "deltas": {
                d["key"]: {"reference_value": 1, "value": 0, "state": "comparable", "direction": "equal"}
                for d in defs
            },
        }
    ],
    "export_filter_section": None,
    "export_filters": None,
    "export_filter_names": None,
}
history_data = {
    "history_version": "decision-history-v1",
    "selection": {"entry": None, "reference": None},
    "comparison": {
        "conclusion": {"state": "unavailable", "message": "未选择对照条目", "reason": None},
        "conditions": {"state": "unavailable", "categories": [], "rows": []},
    },
    "totals": {"run": 0, "official": 0, "filtered": 0},
    "filters": {"timeline": "official", "reference_run_ref": None, "metric_keys": ["overdue_count"]},
    "resource_window": {"mode": "entry_default"},
    "metric_definitions": defs,
}

calls = (
    lambda: write_process_xlsx(
        "route",
        [{"business_code": f"P-{i}", "label": "长名-" + ("车铣磨" * 30), "route_raw": "10: 车削", "remark": "注" * 20} for i in range(30)],
        template=True,
    ),
    lambda: write_resource_file("machine", [], "xlsx", template=True),
    lambda: write_material_file([], "xlsx", template=True),
    lambda: write_run_decision_export(decision_data, {"snapshot_ref": "s" * 32, "as_of": "2026-10-01T08:00:00"}, "xlsx"),
    lambda: write_history_export(history_data, {"snapshot_ref": "s" * 32, "as_of": "2026-10-01T08:00:00"}, "xlsx", "conditions"),
)
for fn in calls:
    try:
        fn()
    except OSError as exc:
        assert exc.errno == errno.EFBIG, f"unexpected errno: {exc!r}"
    else:
        raise AssertionError("expected EFBIG under RLIMIT_FSIZE")
    gc.collect()
    assert not unraisables, f"unraisables={unraisables!r}"
    assert not list(ALL_TEMP_FILES), f"ALL_TEMP_FILES={ALL_TEMP_FILES!r}"
"""
    sub_env = dict(
        os.environ,
        TMPDIR=str(openpyxl_temp_dir),
        TEMP=str(openpyxl_temp_dir),
        TMP=str(openpyxl_temp_dir),
        PYTHONDONTWRITEBYTECODE="1",
    )
    # Windows has no resource.RLIMIT_FSIZE. Exercise the spool write failure below on every OS.
    for limit_bytes in ((256, 512, 1024, 4096) if os.name == "posix" else ()):
        proc = subprocess.run(
            [sys.executable, "-c", probe_code, str(limit_bytes)],
            env=sub_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"limit={limit_bytes} stderr={proc.stderr}\nstdout={proc.stdout}"
        assert _openpyxl_temp_files(openpyxl_temp_dir) == set()

    # 场景 B：进程内 save_workbook_bytes 在 SpooledTemporaryFile 落盘写出 ZIP 途中抛 EFBIG，ZipFile.__del__ 零 unraisable 异常且零残留临时 XML。
    writers = (
        lambda: write_process_xlsx(
            "route",
            [
                {"business_code": f"P-{idx}", "label": "长名称-" + ("车铣磨" * 40), "route_raw": "10: 车削", "remark": "备注" * 20}
                for idx in range(40)
            ],
            template=True,
        ),
        lambda: write_resource_file("machine", [], "xlsx", template=True),
        lambda: write_material_file([], "xlsx", template=True),
        lambda: write_run_decision_export(decision_data, decision_snapshot, "xlsx"),
        lambda: write_history_export(history_data, decision_snapshot, "xlsx", "conditions"),
    )
    before_tracked = set(ALL_TEMP_FILES)
    unraisables = []
    monkeypatch.setattr(sys, "unraisablehook", unraisables.append)
    real_spool = bes_mod.SpooledTemporaryFile

    def failing_spool(*args, **kwargs):
        kwargs["max_size"] = 256
        spool = real_spool(*args, **kwargs)
        spool.write(b"x" * 512)
        spool.seek(0)
        spool.truncate()
        raw = spool._file.raw
        orig_write = raw.write
        calls = 0

        def limited_archive_write(data):
            nonlocal calls
            if calls >= 1:
                raise OSError(errno.EFBIG, "simulated archive EFBIG")
            calls += 1
            return orig_write(data)

        raw.write = limited_archive_write
        return spool

    with monkeypatch.context() as mp_zip:
        mp_zip.setattr(bes_mod, "SpooledTemporaryFile", failing_spool)
        for writer_call in writers:
            with pytest.raises(OSError) as exc_info:
                writer_call()
            assert exc_info.value.errno == errno.EFBIG
            gc.collect()
            assert unraisables == []
            assert _openpyxl_temp_files(openpyxl_temp_dir) == set()
            assert set(ALL_TEMP_FILES) - before_tracked == set()


