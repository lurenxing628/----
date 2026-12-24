"""Verify scoped sample CSV/XLSX downloads independently against their real HTTP snapshots."""

import csv
import io
import json
import re
from decimal import Decimal
from urllib.error import HTTPError
from urllib.parse import urlencode

from .launcher_network import urlopen_local
from .sample_constraint_checks import require
from .sample_http import SampleAPIError

_NUMERIC_TEXT = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_CODE_PREFIX_TAIL = re.compile(r"^(?:\s*·\s*|\s+)(\S[\s\S]*)$")

_DIAGNOSIS_SHEET_NAME = "批次超期核对"
_DIAGNOSIS_HEADERS = (
    "超期概况",
    "已确认情况与可能线索",
    "资料缺项",
    "建议先核对",
)
_BATCH_DIAGNOSIS_HEADERS = (
    "批次编号",
    "零件号",
    "零件名称",
    "交期",
    "交付风险",
    "预计完工",
    "工序安排",
    "超期小时",
) + _DIAGNOSIS_HEADERS

_PLAN_HEADERS = (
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

_CANDIDATE_HEADERS = (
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
    "分件编号",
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

_ACTUAL_COMPLETION_LABELS = {"closed_out_actual": "已结案退出", "completed_actual": "已完工固定"}
_DELIVERY_COMPLETION_LABELS = {
    "complete": "工序已排齐",
    "deferred": "因缺料暂未安排",
    "incomplete": "工序未排齐",
    "unknown": "工序安排待确认",
}
_DELIVERY_RISK_LABELS = {
    "overdue": "预计超期",
    "on_time": "预计按期",
    "unknown": "交付待确认",
    "not_applicable": "未指定交期",
}
_ACTUAL_RISK_LABELS = {"overdue": "实际超期", "on_time": "实际按期"}
_CANDIDATE_STATUS_LABELS = {"completed": "计算完成", "partial": "工序未排齐"}
_CANDIDATE_COMPLETENESS_LABELS = {"complete": "完整", "partial": "不完整"}
_CANDIDATE_RECORD_KIND_LABELS = {"task": "工序安排", "unplanned_operation": "未安排工序", "candidate": "空范围"}
_SOURCE_TYPE_LABELS = {"internal": "自制", "external": "外协"}
_RETENTION_REASON_LABELS = {
    "none": "无",
    "report_protected": "已有报工，保留原安排",
    "group_derived": "随合并外协组保留",
    "wip_continuation": "在加工继续占机",
    "hold_window": "不重排时段保留",
    "batch_pinned": "批次已锁定",
    "baseline_fill": "沿用原计划",
}
_EXECUTION_STATE_LABELS = {
    "unreported": "待报工",
    "started": "已开工",
    "partial": "部分完成",
    "complete": "已完工",
}


def local_time_str(value):
    return None if value is None else value.replace("T", " ")


def boolean_str(value):
    return None if value is None else ("是" if value else "否")


def number_str(value):
    if type(value) is int:
        return str(value)
    return format(Decimal(repr(value)).normalize(), "f")


def csv_cell_str(value):
    if value is None:
        return ""
    if type(value) in (int, float):
        return number_str(value)
    if type(value) is str and value:
        if (
            value.startswith("'")
            or _NUMERIC_TEXT.fullmatch(value)
            or value.lstrip()[:1] in ("=", "+", "-", "@")
            or value[0] in ("\t", "\r", "\n")
        ):
            return "'" + value
    return value


def _required_resource_display(resource, codes):
    code = codes[resource["ref"]]
    require(bool(code), f"资源缺少业务编码：{resource}")
    raw_code = str(code)
    raw_name = "" if resource["label"] is None else str(resource["label"])
    if not raw_name or raw_name == raw_code:
        return raw_code
    if raw_name.startswith(raw_code):
        match = _CODE_PREFIX_TAIL.match(raw_name[len(raw_code) :])
        if match:
            return f"{raw_code} · {match.group(1)}"
    return f"{raw_code} · {raw_name}"


def resource_display_str(resource, codes):
    if resource is None:
        return None
    return _required_resource_display(resource, codes)


def occupied_resource_str(side, kind, codes):
    if side is None:
        return None
    segments = side["occupied_segments"] if kind != "supplier" else ()
    if not segments:
        resources = [] if side[kind] is None else [side[kind]]
    else:
        resources = []
        for seg in segments:
            resource = seg[kind]
            if not resources or resources[-1]["ref"] != resource["ref"]:
                resources.append(resource)
    if not resources:
        return None
    return "、".join(_required_resource_display(item, codes) for item in resources)


def _delivery_risk(item):
    risk = item["risk"]
    if item["delivery_source"] in _ACTUAL_COMPLETION_LABELS and risk in _ACTUAL_RISK_LABELS:
        return _ACTUAL_RISK_LABELS[risk]
    return _DELIVERY_RISK_LABELS[risk]


def _delivery_finish(item):
    finish = local_time_str(item["planned_finish"])
    if finish and item["delivery_source"] in _ACTUAL_COMPLETION_LABELS:
        return "报工确认完工：" + finish
    return finish


def _delivery_arrangement(item):
    source = item["delivery_source"]
    if source in _ACTUAL_COMPLETION_LABELS:
        return _ACTUAL_COMPLETION_LABELS[source]
    return _DELIVERY_COMPLETION_LABELS[item["completion_state"]]


def _diagnosis_cells(diagnosis):
    if diagnosis is None:
        return ("", "", "", "")
    return (
        diagnosis["summary"],
        diagnosis["explanation"],
        diagnosis["gap_text"],
        diagnosis["suggestion"],
    )


def _expected_plan_table(document, fmt):
    data, meta = document["data"], document["meta"]
    include_diagnosis = fmt == "csv"
    end_inclusive = data["scope"]["range_start"] is None and data["plan_span"].get("end_inclusive") is True
    headers = (
        tuple("范围终点（含末端零工时工序）" if name == "范围终点" else name for name in _PLAN_HEADERS)
        if end_inclusive
        else _PLAN_HEADERS
    )
    if include_diagnosis:
        headers = headers + _DIAGNOSIS_HEADERS

    plan = data["plan"]
    resources = {item["ref"]: item["business_code"] for item in data["resources"]}
    delivery = {item["batch_id"]: item for item in data["projections"]["delivery_risks"]["items"]}
    plan_meta = [
        str(plan["version"]),
        plan["display_name"],
        boolean_str(plan["is_current_official"]),
        local_time_str(meta["as_of"]),
        local_time_str(data["time_scope"]["range_start"]),
        local_time_str(data["time_scope"]["range_end"]),
    ]
    seen_batches = set()

    def _pair(ref, label):
        return [None, None] if ref is None else [resources[ref], label]

    def _seg_pair(resource):
        return [None, None] if resource is None else [resources[resource["ref"]], resource["label"]]

    def _diag(batch_id, item):
        if not include_diagnosis:
            return []
        if batch_id not in seen_batches:
            seen_batches.add(batch_id)
            return list(_diagnosis_cells(item["delay_diagnosis"]))
        return ["", "", "", ""]

    rows = []
    for task in data["tasks"]:
        prefix = [task["batch_id"], task["piece_id"], task["sequence"], task["process_label"]]
        item = delivery[task["batch_id"]]
        suffix = [
            _delivery_risk(item),
            _delivery_finish(item),
            local_time_str(item["partial_planned_finish"]),
            item["due_date"],
            item["delivery_deadline_exclusive"],
            item["delay_hours"],
            item["delay_days"],
            _delivery_arrangement(item),
            *plan_meta,
        ]
        segments = task["occupied_segments"]
        if len(segments) > 1:
            for seg in segments:
                rows.append(
                    prefix
                    + _seg_pair(seg["machine"])
                    + _seg_pair(seg["operator"])
                    + [None, None, local_time_str(seg["start"]), local_time_str(seg["end"])]
                    + suffix
                    + _diag(task["batch_id"], item)
                )
        else:
            rows.append(
                prefix
                + _pair(task["machine_ref"], task["machine_label"])
                + _pair(task["operator_ref"], task["operator_label"])
                + _pair(task["supplier_ref"], task["supplier_label"])
                + [local_time_str(task["start"]), local_time_str(task["end"])]
                + suffix
                + _diag(task["batch_id"], item)
            )
    return headers, rows


def _expected_candidate_table(document, fmt):
    data, meta = document["data"], document["meta"]
    resource_codes = data["resource_business_codes"]
    include_diagnosis = fmt == "csv"
    headers = _CANDIDATE_HEADERS + _DIAGNOSIS_HEADERS if include_diagnosis else _CANDIDATE_HEADERS
    candidate, generation = data["candidate"], data["generation"]
    common = [
        candidate["label"],
        _CANDIDATE_STATUS_LABELS[candidate["status"]],
        _CANDIDATE_COMPLETENESS_LABELS[candidate["completeness"]],
        local_time_str(generation["accepted_at"]),
        local_time_str(meta["as_of"]),
        local_time_str(data["time_scope"]["range_start"]),
        local_time_str(data["time_scope"]["range_end"]),
    ]
    tasks, unplanned = data["tasks"], data["unplanned_operations"]
    if not tasks and not unplanned:
        empty_row = [_CANDIDATE_RECORD_KIND_LABELS["candidate"], *common, *([None] * 16), "无"]
        if include_diagnosis:
            empty_row.extend(("", "", "", ""))
        return headers, [empty_row]
    diagnosis_by_batch = (
        {item["batch_ref"]: item["delay_diagnosis"] for item in data["delivery_risks"]["items"]}
        if include_diagnosis
        else {}
    )
    records = [("task", row) for row in tasks] + [("unplanned_operation", row) for row in unplanned]
    seen_batches = set()
    rows = []
    for kind, row in records:
        is_task = kind == "task"
        execution = row["execution_at_generation"]
        execution_state = None if execution is None else execution["execution_state"]
        values = [
            _CANDIDATE_RECORD_KIND_LABELS[kind],
            *common,
            row["batch_label"],
            row["part_label"],
            row["sequence"],
            row["process_label"],
            row["piece_id"],
            row["quantity"],
            row["due_date"],
            local_time_str(row["start"]) if is_task else None,
            local_time_str(row["end"]) if is_task else None,
            _SOURCE_TYPE_LABELS[row["source"]],
            _RETENTION_REASON_LABELS[row["retention_reason"]] if is_task else None,
            occupied_resource_str(row, "machine", resource_codes) if is_task else None,
            occupied_resource_str(row, "operator", resource_codes) if is_task else None,
            occupied_resource_str(row, "supplier", resource_codes),
            None if execution_state is None else _EXECUTION_STATE_LABELS[execution_state],
            None if is_task else row["reason"]["message"],
            "；".join(gap["message"] for gap in row["data_gaps"]) or "无",
        ]
        if include_diagnosis:
            batch_ref = row["batch_ref"]
            if batch_ref not in seen_batches:
                seen_batches.add(batch_ref)
                values.extend(_diagnosis_cells(diagnosis_by_batch[batch_ref]))
            else:
                values.extend(("", "", "", ""))
        rows.append(values)
    return headers, rows


def _expected_diagnosis_sheet(document):
    data = document["data"]
    delivery_items = (
        data["delivery_risks"]["items"] if "candidate" in data else data["projections"]["delivery_risks"]["items"]
    )
    rows = [
        [
            item["batch_id"],
            item["part_no"],
            item["part_label"],
            item["due_date"],
            _delivery_risk(item),
            _delivery_finish(item),
            _delivery_arrangement(item),
            item["delay_hours"],
            *_diagnosis_cells(item["delay_diagnosis"]),
        ]
        for item in delivery_items
    ]
    return _BATCH_DIAGNOSIS_HEADERS, rows


def xlsx_cell_value(cell):
    if cell.data_type in ("f", "e"):
        raise RuntimeError(f"导出表“{cell.parent.title}”的 {cell.coordinate} 出现禁止的单元格类型 {cell.data_type}。")
    if cell.data_type in ("s", "inlineStr") and cell.value is None:
        return ""
    return cell.value


def same_xlsx_cell(actual, expected):
    if type(expected) in (int, float):
        # XLSX numeric cells use the writer's 16 significant digit format.
        # This is its actual file precision, not an arbitrary comparison slack.
        return type(actual) in (int, float) and float(actual) == float(format(expected, ".16g"))
    return type(actual) is type(expected) and actual == expected


def _same_cell(actual, expected, fmt):
    if fmt == "csv":
        return actual == csv_cell_str(expected)
    return same_xlsx_cell(actual, expected)


def _read_export_rows(content, fmt):
    if fmt == "csv":
        return list(csv.reader(io.StringIO(content.decode("utf-8-sig")))), None
    from openpyxl import load_workbook

    require(content.startswith(b"PK"), "实际XLSX不是有效文件。")
    book = load_workbook(io.BytesIO(content), read_only=True, data_only=False)
    try:
        sheet = book.active
        if sheet is None:
            raise RuntimeError("实际XLSX缺少工作表。")
        primary_rows = [[xlsx_cell_value(cell) for cell in row] for row in sheet.iter_rows(values_only=False)]
        require(_DIAGNOSIS_SHEET_NAME in book.sheetnames, "实际XLSX缺少批次超期核对工作表。")
        diag_sheet = book[_DIAGNOSIS_SHEET_NAME]
        diag_rows = [[xlsx_cell_value(cell) for cell in row] for row in diag_sheet.iter_rows(values_only=False)]
        return primary_rows, diag_rows
    finally:
        book.close()


def _download(client, path, fmt, document, folder, name):
    client.request_count += 1
    try:
        response = urlopen_local(client.base_url + path, timeout=client.timeout)
    except HTTPError as exc:
        body = json.loads(exc.read().decode("utf-8"))
        raise SampleAPIError(path, exc.code, body) from exc
    with response:
        content, headers = response.read(), dict(response.headers)
        require(response.getcode() == 200, "实际文件下载没有成功。")
    if folder is not None:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / (name + "." + fmt)).write_bytes(content)
    rows, diag_rows = _read_export_rows(content, fmt)
    _check_export_rows(rows, diag_rows, document, fmt)
    return {
        "bytes": len(content),
        "rows": len(rows) - 1,
        "format": fmt,
        "content_type": headers.get("Content-Type"),
        "content_disposition": headers.get("Content-Disposition"),
        "operation_times_identical": True,
        "all_columns_match_real_scope": True,
        "file": str(folder / (name + "." + fmt)) if folder else None,
    }


def _check_sheet_matches(rows, expected_header, expected_rows, fmt, *, mismatch_header_msg, mismatch_cell_msg):
    require(tuple(rows[0]) == expected_header and len(rows) - 1 == len(expected_rows), mismatch_header_msg)
    for row_index, (row, wanted) in enumerate(zip(rows[1:], expected_rows), 2):
        require(len(row) == len(wanted), f"{mismatch_cell_msg}（第 {row_index} 行列数不符）")
        for col_index, (value, target) in enumerate(zip(row, wanted)):
            require(
                _same_cell(value, target, fmt),
                f"{mismatch_cell_msg}（第 {row_index} 行“{expected_header[col_index]}”：{value!r} != {target!r}）",
            )


def _check_export_rows(rows, diag_rows, document, fmt):
    if "candidate" in document["data"]:
        expected_header, expected_rows = _expected_candidate_table(document, fmt)
    else:
        expected_header, expected_rows = _expected_plan_table(document, fmt)
    _check_sheet_matches(
        rows,
        expected_header,
        expected_rows,
        fmt,
        mismatch_header_msg="导出列或行数与真实候选/正式计划范围不一致。",
        mismatch_cell_msg="导出列内容与本段真实快照的资料或派生结果不一致。",
    )
    if fmt == "xlsx":
        diag_header, expected_diag_rows = _expected_diagnosis_sheet(document)
        _check_sheet_matches(
            diag_rows,
            diag_header,
            expected_diag_rows,
            fmt,
            mismatch_header_msg="导出批次超期核对工作表列或行数与真实范围不一致。",
            mismatch_cell_msg="导出批次超期核对工作表内容与本段真实快照不一致。",
        )


def _export_document(client, document, base, folder, name):
    source_scope = document["data"].get("scope", {})
    scope = {key: source_scope[key] for key in ("range_start", "range_end") if source_scope.get(key) is not None}
    metadata = {"scope": scope, "snapshot_ref": document["meta"]["snapshot_ref"], "as_of": document["meta"]["as_of"]}
    for fmt in ("csv", "xlsx"):
        args = dict(scope, snapshot_ref=document["meta"]["snapshot_ref"], format=fmt)
        metadata[fmt] = _download(client, base + "/export?" + urlencode(args), fmt, document, folder, name)
    return metadata


def _segmented_export_result(segments, assembly):
    unique_count = assembly["unique_task_count"]
    overlap_count = assembly["duplicate_overlap_count"]
    physical_rows = unique_count + overlap_count
    result = {
        "mode": "segmented_http",
        "segments": segments,
        "segment_count": len(segments),
        "unique_task_count": unique_count,
        "physical_rows": physical_rows,
        "duplicate_overlap_rows": overlap_count,
        "scope_rule": "各段派生结果与原文件按各自scope保留；跨段仅去重相同任务业务核心，不合成全局风险或全量快照。",
    }
    for fmt in ("csv", "xlsx"):
        result[fmt] = {
            "mode": "segmented_http",
            "rows": unique_count,
            "physical_rows": sum(row[fmt]["rows"] for row in segments),
            "bytes": sum(row[fmt]["bytes"] for row in segments),
            "segment_count": len(segments),
            "operation_times_identical": True,
            "all_columns_match_real_scope": True,
            "files": [row[fmt]["file"] for row in segments],
            "single_full_scope_file": False,
        }
    return result


def verify_exports(client, document, base, folder, name):
    assembly = document.get("assembly")
    if not assembly:
        segment = _export_document(client, document, base, folder, name)
        return {fmt: segment[fmt] for fmt in ("csv", "xlsx")}
    segments = [
        _export_document(client, segment, base, folder, f"{name}-segment-{index:03d}")
        for index, segment in enumerate(assembly["segments"], 1)
    ]
    return _segmented_export_result(segments, assembly)
