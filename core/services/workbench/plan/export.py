"""Export the admitted workspace only, using export_cells formatting.

CSV cells use ``csv_cell`` (empty string for nulls, collision-free apostrophe escaping for
leading apostrophes, numeric-looking text, and formula prefixes). XLSX cells keep native
empty, text, and numeric types via ``validate_xlsx_cell`` and ``mark_xlsx_text_cell``.
No plan lookup, widened scope, receipts or writes belong in this codec.
"""

from core.models.workbench_action_values import FileDownload
from core.models.workbench_load_limits import MAX_WINDOW_RESPONSE_BYTES
from core.models.workbench_terms import DELAY_DIAGNOSIS_EXPORT_HEADERS
from core.services.common.excel_instruction_sheet import close_write_only_sheets
from core.services.common.excel_templates import configure_export_sheet, mark_xlsx_text_cell, validate_xlsx_cell
from core.services.workbench.facts.bounded_export_stream import (
    bounded_export_stream,
    save_bounded_workbook,
    write_utf8_csv_rows,
)
from core.services.workbench.facts.export_cells import (
    BATCH_DIAGNOSIS_SHEET_NAME,
    batch_arrangement,
    batch_finish_label,
    batch_risk_label,
    boolean_text,
    csv_cell,
    delay_diagnosis_cells,
    local_time_text,
    write_batch_diagnosis_sheet,
)
from core.services.workbench.facts.process_file_xml import preserve_carriage_returns

HEADERS = (
    "批次编号",
    "分件编号",
    "工序号",
    "工序名称",
    "设备编号",
    "设备名称",
    "人员编号",
    "人员名称",
    "外协供应商编号",
    "外协供应商名称",
    "安排开始",
    "安排结束",
    "交付风险",
    "预计完工",
    "已排部分预计结束",
    "交期",
    "交期截止（不含）",
    "超期小时",
    "超期天数",
    "工序安排",
    "计划版本",
    "计划名称",
    "是否当前正式",
    "读取时间",
    "范围起点（含）",
    "范围终点",
)


def _includes_plan_end(data) -> bool:
    return data["scope"]["range_start"] is None and data["plan_span"].get("end_inclusive") is True


def export_headers(data, *, include_diagnosis: bool = False):
    headers = (
        tuple("范围终点（含末端零工时工序）" if name == "范围终点" else name for name in HEADERS)
        if _includes_plan_end(data)
        else HEADERS
    )
    return headers + DELAY_DIAGNOSIS_EXPORT_HEADERS if include_diagnosis else headers


def _export_row_count(data):
    return sum(max(1, len(task["occupied_segments"])) for task in data["tasks"])


def _resource_pair(resources, ref, label):
    """业务码按资源目录取；名称取这一段或这道任务自己冻结的名称：同一资源在历史段与新槽上可以各有名称。"""
    if ref is None:
        return [None, None]
    return [resources[ref]["business_code"], label]


def _segment_pair(resources, resource):
    return [None, None] if resource is None else _resource_pair(resources, resource["ref"], resource["label"])


def export_rows(data, snapshot, *, include_diagnosis: bool = False):
    plan = data["plan"]
    resources = {item["ref"]: item for item in data["resources"]}
    delivery = {item["batch_id"]: item for item in data["projections"]["delivery_risks"]["items"]}
    plan_meta = [
        str(plan["version"]),
        plan["display_name"],
        boolean_text(plan["is_current_official"]),
        local_time_text(snapshot["as_of"]),
        local_time_text(data["time_scope"]["range_start"]),
        local_time_text(data["time_scope"]["range_end"]),
    ]
    seen_batches = set()

    def _batch_diag(batch_id, item):
        if not include_diagnosis:
            return []
        if batch_id not in seen_batches:
            seen_batches.add(batch_id)
            return list(delay_diagnosis_cells(item["delay_diagnosis"]))
        return ["", "", "", ""]

    for task in data["tasks"]:
        prefix = [
            task["batch_id"],
            task["piece_id"],
            task["sequence"],
            task["process_label"],
        ]
        item = delivery[task["batch_id"]]
        # 交付风险、预计完工、工序安排三格与批次影响、推荐导出同一套写法；正式计划本身就是保存的安排。
        suffix = [
            batch_risk_label(item, True),
            batch_finish_label(item),
            local_time_text(item["partial_planned_finish"]),
            item["due_date"],
            item["delivery_deadline_exclusive"],
            item["delay_hours"],
            item["delay_days"],
            batch_arrangement(item, True)[0],
            *plan_meta,
        ]
        segments = task["occupied_segments"]
        if len(segments) > 1:
            for seg in segments:
                yield (
                    prefix
                    + _segment_pair(resources, seg["machine"])
                    + _segment_pair(resources, seg["operator"])
                    + [None, None, local_time_text(seg["start"]), local_time_text(seg["end"])]
                    + suffix
                    + _batch_diag(task["batch_id"], item)
                )
        else:
            yield (
                prefix
                + _resource_pair(resources, task["machine_ref"], task["machine_label"])
                + _resource_pair(resources, task["operator_ref"], task["operator_label"])
                + _resource_pair(resources, task["supplier_ref"], task["supplier_label"])
                + [local_time_text(task["start"]), local_time_text(task["end"])]
                + suffix
                + _batch_diag(task["batch_id"], item)
            )


def write_plan_export(data, snapshot, fmt):
    row_count = _export_row_count(data)
    if fmt == "csv":
        return _csv(data, snapshot, row_count)
    return _xlsx(data, snapshot, row_count)


def _download(content, fmt, count):
    mime = (
        "text/csv; charset=utf-8"
        if fmt == "csv"
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    return FileDownload("计划范围导出." + fmt, mime, content, count)


def _export_stream():
    return bounded_export_stream(
        max_bytes=MAX_WINDOW_RESPONSE_BYTES,
        error_code="query_too_large",
        error_message=f"导出文件超过 {MAX_WINDOW_RESPONSE_BYTES // (1024 * 1024)} MB，请缩小范围后重新导出。",
    )


def _csv(data, snapshot, row_count):
    headers = export_headers(data, include_diagnosis=True)
    rows = ([csv_cell(value) for value in row] for row in export_rows(data, snapshot, include_diagnosis=True))
    with _export_stream() as buffer:
        return _download(write_utf8_csv_rows(buffer, headers, rows), "csv", row_count)


def _xlsx(data, snapshot, row_count):
    import openpyxl
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font

    with _export_stream() as buffer:
        wb = openpyxl.Workbook(write_only=True)
        ws = wb.create_sheet("计划任务")
        ws_diag = wb.create_sheet(BATCH_DIAGNOSIS_SHEET_NAME)
        try:
            configure_export_sheet(ws)
            bold = Font(bold=True)
            headers = [
                mark_xlsx_text_cell(WriteOnlyCell(ws, value=value), value)
                for value in export_headers(data, include_diagnosis=False)
            ]
            for cell in headers:
                cell.font = bold
            ws.append(headers)
            for row in export_rows(data, snapshot, include_diagnosis=False):
                ws.append(
                    [
                        mark_xlsx_text_cell(WriteOnlyCell(ws, value=cell_value), cell_value)
                        for value in row
                        for cell_value in (validate_xlsx_cell(value),)
                    ]
                )
            write_batch_diagnosis_sheet(
                ws_diag,
                data["projections"]["delivery_risks"]["items"],
                cell_factory=WriteOnlyCell,
                header_font=bold,
            )
            preserve_carriage_returns(ws)
            preserve_carriage_returns(ws_diag)
            content = save_bounded_workbook(wb, buffer)
        finally:
            close_write_only_sheets([ws, ws_diag])
            wb.close()
        return _download(content, "xlsx", row_count)
