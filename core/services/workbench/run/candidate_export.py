"""Export the exact admitted candidate workspace; no query or second interpretation."""

from itertools import chain

from core.models.enums import SOURCE_TYPE_LABELS
from core.models.workbench_action_values import SpooledFileDownload
from core.models.workbench_run_candidate import MAX_RESPONSE_BYTES
from core.models.workbench_terms import (
    CANDIDATE_STATUS_LABELS,
    DELAY_DIAGNOSIS_EXPORT_HEADERS,
    DELIVERY_ISSUE_LABELS,
    RETENTION_REASON_LABELS,
)
from core.services.common.excel_instruction_sheet import close_write_only_sheets
from core.services.common.excel_templates import configure_export_sheet, mark_xlsx_text_cell, validate_xlsx_cell
from core.services.workbench.facts.bounded_export_stream import save_workbook_stream, spooled_csv_stream_with_count
from core.services.workbench.facts.execution_projection import EXECUTION_STATE_TEXT
from core.services.workbench.facts.export_cells import (
    BATCH_DIAGNOSIS_SHEET_NAME,
    csv_cell,
    delay_diagnosis_cells,
    local_time_text,
    messages_text,
    occupied_resource_display,
    write_batch_diagnosis_sheet,
)
from core.services.workbench.facts.process_file_xml import preserve_carriage_returns

HEADERS = (
    "记录类型",
    "候选方案名称",
    "候选方案状态",
    "候选方案完整性",
    "排产时间",
    "读取时间",
    "范围开始",
    "范围结束",
    "批次号",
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
RECORD_KINDS = {
    "task": "工序安排",
    "unplanned_operation": "未安排工序",
    "batch_delivery": "批次交付",
    "candidate": "空范围",
}
COMPLETENESS = {"complete": "完整", "partial": "不完整"}
# 每种记录写哪几类资源名称：安排写它占用的全部设备、人员与供应商（含实报段）；未安排工序只写它已指定的供应商，
# 设备与人员留空。
RESOURCE_KINDS = {"task": ("machine", "operator", "supplier"), "unplanned_operation": ("supplier",)}


def export_rows(data, as_of: str, *, include_diagnosis: bool = False):
    candidate, generation = data["candidate"], data["generation"]
    common = [
        candidate["label"],
        CANDIDATE_STATUS_LABELS[candidate["status"]],
        COMPLETENESS[candidate["completeness"]],
        local_time_text(generation["accepted_at"]),
        local_time_text(as_of),
        local_time_text(data["time_scope"]["range_start"]),
        local_time_text(data["time_scope"]["range_end"]),
    ]
    tasks, unplanned = data["tasks"], data["unplanned_operations"]
    delivery = data["delivery_risks"]["items"] if include_diagnosis else ()
    if not tasks and not unplanned and not delivery:
        empty_row = [
            RECORD_KINDS["candidate"],
            *common,
            *([None] * (len(HEADERS) - 1 - len(common) - 1)),
            messages_text(()),
        ]
        if include_diagnosis:
            empty_row.extend(("", "", "", ""))
        yield empty_row
        return
    codes = data["resource_business_codes"]
    diagnosis_by_batch = {item["batch_ref"]: item["delay_diagnosis"] for item in delivery}
    seen_batches = set()
    for kind, row in chain((("task", row) for row in tasks), (("unplanned_operation", row) for row in unplanned)):
        is_task = kind == "task"
        execution = row["execution_at_generation"]
        execution_state = None if execution is None else execution["execution_state"]
        values = [
            RECORD_KINDS[kind],
            *common,
            row["batch_label"],
            row["part_label"],
            row["sequence"],
            row["process_label"],
            row["quantity"],
            row["due_date"],
            local_time_text(row["start"]) if is_task else None,
            local_time_text(row["end"]) if is_task else None,
            SOURCE_TYPE_LABELS[row["source"]],
            # 每条安排都记着保留原因（列由 CHECK 约束取值）；未安排工序没有这一格。
            RETENTION_REASON_LABELS[row["retention_reason"]] if is_task else None,
            *(
                occupied_resource_display(row, key, codes) if key in RESOURCE_KINDS[kind] else None
                for key in ("machine", "operator", "supplier")
            ),
            None if execution_state is None else EXECUTION_STATE_TEXT[execution_state],
            None if is_task else row["reason"]["message"],
            # 数据缺项写页面上显示的中文原因（每条缺项的 message），没有缺项写“无”。
            messages_text([gap["message"] for gap in row["data_gaps"]]),
        ]
        if include_diagnosis:
            batch_ref = row["batch_ref"]
            if batch_ref not in seen_batches:
                seen_batches.add(batch_ref)
                values.extend(delay_diagnosis_cells(diagnosis_by_batch[batch_ref]))
            else:
                values.extend(("", "", "", ""))
        yield values
    for item in delivery:
        if item["batch_ref"] in seen_batches:
            continue
        yield [
            RECORD_KINDS["batch_delivery"],
            *common,
            item["batch_id"],
            item["part_label"],
            None,
            None,
            item["quantity"],
            item["due_date"],
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            messages_text([DELIVERY_ISSUE_LABELS[code] for code in item["issues"]]),
            *delay_diagnosis_cells(item["delay_diagnosis"]),
        ]


_EXPORT_ERROR_CODE = "candidate_capacity_exceeded"
_EXPORT_ERROR_MESSAGE = "候选方案导出文件超过 32 MB，请缩小范围后重新导出。"


def write_run_candidate_export(data, as_of: str, fmt):
    stream, count = _csv(data, as_of) if fmt == "csv" else _xlsx(data, as_of)
    mime = (
        "text/csv; charset=utf-8"
        if fmt == "csv"
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    return SpooledFileDownload("候选范围导出." + fmt, mime, stream, count)


def _csv(data, as_of: str):
    rows = ([csv_cell(value) for value in row] for row in export_rows(data, as_of, include_diagnosis=True))
    return spooled_csv_stream_with_count(
        CSV_HEADERS,
        rows,
        max_bytes=MAX_RESPONSE_BYTES,
        error_code=_EXPORT_ERROR_CODE,
        error_message=_EXPORT_ERROR_MESSAGE,
    )


def _xlsx(data, as_of: str):
    import openpyxl
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font

    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet("候选任务")
    ws_diag = wb.create_sheet(BATCH_DIAGNOSIS_SHEET_NAME)
    try:
        configure_export_sheet(ws, [24] * len(HEADERS))
        bold = Font(bold=True)
        headers = [mark_xlsx_text_cell(WriteOnlyCell(ws, value=value), value) for value in HEADERS]
        for cell in headers:
            cell.font = bold
        ws.append(headers)
        count = 0
        for row in export_rows(data, as_of, include_diagnosis=False):
            cells = []
            for value in row:
                validate_xlsx_cell(value)
                cells.append(mark_xlsx_text_cell(WriteOnlyCell(ws, value=value), value))
            ws.append(cells)
            count += 1
        write_batch_diagnosis_sheet(
            ws_diag,
            data["delivery_risks"]["items"],
            cell_factory=WriteOnlyCell,
            header_font=bold,
        )
        preserve_carriage_returns(ws)
        preserve_carriage_returns(ws_diag)
        return save_workbook_stream(
            wb,
            max_bytes=MAX_RESPONSE_BYTES,
            error_code=_EXPORT_ERROR_CODE,
            error_message=_EXPORT_ERROR_MESSAGE,
        ), count
    finally:
        close_write_only_sheets([ws, ws_diag])
        wb.close()
