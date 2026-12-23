"""Export the exact admitted candidate workspace; no query or second interpretation."""

from itertools import chain

from core.models.enums import SOURCE_TYPE_LABELS
from core.models.workbench_action_values import FileDownload
from core.models.workbench_run_baseline import occupied_resource_text
from core.models.workbench_run_candidate import MAX_RESPONSE_BYTES
from core.models.workbench_terms import (
    CANDIDATE_STATUS_LABELS,
    DELAY_DIAGNOSIS_EXPORT_HEADERS,
    RETENTION_REASON_LABELS,
)
from core.services.common.excel_instruction_sheet import close_write_only_sheets
from core.services.common.excel_templates import configure_export_sheet, mark_xlsx_text_cell
from core.services.workbench.facts.bounded_export_stream import (
    bounded_export_stream,
    save_bounded_workbook,
    write_utf8_csv_rows,
)
from core.services.workbench.facts.execution_projection import EXECUTION_STATE_TEXT
from core.services.workbench.facts.export_cells import (
    BATCH_DIAGNOSIS_SHEET_NAME,
    delay_diagnosis_cells,
    local_time_text,
    messages_text,
    write_batch_diagnosis_sheet,
)
from core.services.workbench.facts.file_writer import export_row_values
from core.services.workbench.facts.process_file_xml import preserve_carriage_returns

HEADERS = (
    "记录类型",
    "排产编号",
    "候选方案编号",
    "候选方案名称",
    "候选方案状态",
    "候选方案完整性",
    "排产时间",
    "数据版本编号",
    "读取时间",
    "范围起点（含）",
    "范围终点（不含）",
    "行编号",
    "工序编号",
    "批次编号",
    "批次名称",
    "零件名称",
    "工序顺序",
    "工序名称",
    "数量",
    "交期",
    "安排开始",
    "安排结束",
    "任务来源",
    "保留原因",
    "设备名称",
    "人员名称",
    "供应商名称",
    "排产时报工状态",
    "未安排原因",
    "数据缺项",
)
CSV_HEADERS = HEADERS + DELAY_DIAGNOSIS_EXPORT_HEADERS
# 存的是英文代号，写进导出格子时换成用户看得懂的说法；代号本身留在接口里不动。
RECORD_KINDS = {"task": "工序安排", "unplanned_operation": "未安排工序", "candidate": "空范围"}
COMPLETENESS = {"complete": "完整", "partial": "不完整"}
# 每种记录写哪几类资源名称：安排写它占用的全部设备、人员与供应商（含实报段）；未安排工序只写它已指定的供应商，
# 设备与人员留空；空范围都不写。
RESOURCE_KINDS = {"task": ("machine", "operator", "supplier"), "unplanned_operation": ("supplier",), "candidate": ()}


def _text(texts, value):
    return None if value is None else texts[value]


def export_rows(data, snapshot, *, include_diagnosis: bool = False):
    candidate, generation = data["candidate"], data["generation"]
    common = [
        candidate["run_ref"],
        candidate["candidate_ref"],
        candidate["label"],
        CANDIDATE_STATUS_LABELS[candidate["status"]],
        COMPLETENESS[candidate["completeness"]],
        local_time_text(generation["accepted_at"]),
        snapshot["snapshot_ref"],
        local_time_text(snapshot["as_of"]),
        local_time_text(data["time_scope"]["range_start"]),
        local_time_text(data["time_scope"]["range_end"]),
    ]
    tasks, unplanned = data["tasks"], data["unplanned_operations"]
    diagnosis_by_batch = (
        {item["batch_ref"]: item.get("delay_diagnosis") for item in data["delivery_risks"]["items"]}
        if include_diagnosis
        else {}
    )
    seen_batches = set()
    records = (
        chain((("task", row) for row in tasks), (("unplanned_operation", row) for row in unplanned))
        if tasks or unplanned
        else (("candidate", {}),)
    )
    for kind, row in records:
        values = (
            [RECORD_KINDS[kind]]
            + common
            + [
                row.get(key)
                for key in (
                    "row_ref",
                    "operation_ref",
                    "batch_ref",
                    "batch_label",
                    "part_label",
                    "sequence",
                    "process_label",
                    "quantity",
                    "due_date",
                )
            ]
        )
        values.extend(local_time_text(row.get(key)) for key in ("start", "end"))
        values.append(_text(SOURCE_TYPE_LABELS, row.get("source")))
        # 每条安排都记着保留原因（列由 CHECK 约束取值）；未安排工序与空范围没有这一格。
        values.append(RETENTION_REASON_LABELS[row["retention_reason"]] if kind == "task" else None)
        values.extend(
            occupied_resource_text(row, key, "label") if key in RESOURCE_KINDS[kind] else None
            for key in ("machine", "operator", "supplier")
        )
        # 数据缺项写页面上显示的中文原因（每条缺项的 message），没有缺项写“无”。
        values.extend(
            [
                _text(EXECUTION_STATE_TEXT, (row.get("execution_at_generation") or {}).get("execution_state")),
                (row.get("reason") or {}).get("message"),
                messages_text([gap["message"] for gap in row.get("data_gaps", ())]),
            ]
        )
        if include_diagnosis:
            batch_ref = row.get("batch_ref")
            if batch_ref is not None and batch_ref not in seen_batches:
                seen_batches.add(batch_ref)
                values.extend(delay_diagnosis_cells(diagnosis_by_batch.get(batch_ref)))
            else:
                values.extend(("", "", "", ""))
        yield values


def write_run_candidate_export(data, snapshot, fmt):
    count = max(1, len(data["tasks"]) + len(data["unplanned_operations"]))
    content = _csv(data, snapshot) if fmt == "csv" else _xlsx(data, snapshot)
    mime = (
        "text/csv; charset=utf-8"
        if fmt == "csv"
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    return FileDownload("候选范围导出." + fmt, mime, content, count)


def _export_stream():
    return bounded_export_stream(
        max_bytes=MAX_RESPONSE_BYTES,
        error_code="candidate_capacity_exceeded",
        error_message="候选方案导出文件超过 32 MB，请缩小范围后重新导出。",
    )


def _csv(data, snapshot):
    rows = (
        export_row_values(row, number, "csv")
        for number, row in enumerate(export_rows(data, snapshot, include_diagnosis=True), 2)
    )
    with _export_stream() as buffer:
        return write_utf8_csv_rows(buffer, CSV_HEADERS, rows)


def _xlsx(data, snapshot):
    import openpyxl
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font

    with _export_stream() as buffer:
        wb = openpyxl.Workbook(write_only=True)
        ws = wb.create_sheet("候选任务")
        ws_diag = wb.create_sheet(BATCH_DIAGNOSIS_SHEET_NAME)
        try:
            widths = (52 if index in (2, 3, 8, 12, 13, 14) else 24 for index in range(1, len(HEADERS) + 1))
            configure_export_sheet(ws, widths)
            bold = Font(bold=True)
            headers = [mark_xlsx_text_cell(WriteOnlyCell(ws, value=value), value) for value in HEADERS]
            for cell in headers:
                cell.font = bold
            ws.append(headers)
            for number, row in enumerate(export_rows(data, snapshot, include_diagnosis=False), 2):
                ws.append(
                    [
                        mark_xlsx_text_cell(WriteOnlyCell(ws, value=value), value)
                        for value in export_row_values(row, number, "xlsx")
                    ]
                )
            write_batch_diagnosis_sheet(
                ws_diag,
                data["delivery_risks"]["items"],
                cell_factory=WriteOnlyCell,
                header_font=bold,
            )
            preserve_carriage_returns(ws)
            preserve_carriage_returns(ws_diag)
            return save_bounded_workbook(wb, buffer)
        finally:
            close_write_only_sheets([ws, ws_diag])
            wb.close()
