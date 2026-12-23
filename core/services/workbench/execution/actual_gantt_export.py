"""Whole-cohort CSV, including each report and explicit unknown semantics."""

import csv
from io import StringIO

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_resource_file import DISPLAY_NAMES
from core.models.workbench_terms import (
    ACTUAL_GANTT_FEEDBACK_FILTER_LABELS,
    ACTUAL_GANTT_LATE_FILTER_LABELS,
    PLAN_EVENT_KIND_LABELS,
    PLAN_QUANTITY_BASIS_LABELS,
)
from core.services.report.plan_labels import NOT_APPLICABLE_LABEL, UNSPECIFIED_SUPPLIER_LABEL
from core.services.workbench.facts.execution_projection import (
    COMPLETION_BASIS_TEXT,
    DATA_QUALITY_TEXT,
    EXECUTION_STATE_TEXT,
)
from core.services.workbench.facts.export_cells import boolean_text, csv_cell, detail_text, local_time_text

from .actual_gantt import MAX_ACTUAL_RESPONSE_BYTES
from .actual_gantt_scope import AdmittedActualGanttView, view_items

HEADERS = [
    "计划编号",
    "任务编号",
    "工序编号",
    "批次",
    "工序",
    "计划开工",
    "计划完工",
    "计划设备",
    "计划人员",
    "计划外协供应商",
    "目标数量",
    "整道状态",
    "完成依据",
    "已知完成数量",
    "未知记录数",
    "整道实际完工",
    "资料完整性",
    "报工编号",
    "报工单号",
    "录入依据计划",
    "录入依据任务",
    "本次开工",
    "本次结束",
    "本次数量",
    "有效加工工时（小时）",
    "实际设备",
    "实际人员",
    "备注",
    "登记时间",
    "剩余数量",
    "数据缺项",
    "数据截至",
    "数据版本编号",
    "查询范围",
    "本地筛选",
    "计划事件类型",
    "计划时长（秒）",
    "计划占用资源",
    "单件编号",
    "计划应做数量",
    "计划批次数量",
    "计划数量依据",
    "计划数量缺失原因",
]


_EMPTY_REPORT_DETAILS = [None] * 12
_REPORT_REFS = ("report_ref", "report_no", "recorded_against_plan_ref", "recorded_against_task_ref")


def _scope_text(scope, names):
    """「查询范围」一格：选了的条件逐条写成页面上的叫法（对照计划、原计划时段、计划完工日期、资源、批次、仅看来源任务），
    没选的不写；计划、来源任务按永久编号，批次按业务批号原样写。"""
    entries = [[("对照计划", scope["plan_ref"])]]
    if scope["range_start"] is not None:
        entries.append(
            [("原计划时段", f"{local_time_text(scope['range_start'])} 至 {local_time_text(scope['range_end'])}")]
        )
    if scope["plan_finish_date_from"] is not None:
        entries.append([("计划完工日期", scope["plan_finish_date_from"] + " 至 " + scope["plan_finish_date_to"])])
    if scope["resource_ref"] is not None:
        entries.append([("资源", DISPLAY_NAMES[scope["resource_type"]] + " · " + names[scope["resource_ref"]])])
    if scope["batch_ids"]:
        entries.append([("批次", "、".join(scope["batch_ids"]))])
    if scope["task_ref"] is not None:
        entries.append([("仅看来源任务", scope["task_ref"])])
    return detail_text(entries)


def _view_text(view: AdmittedActualGanttView):
    """「本地筛选」一格：写法同页面「导出现场实际甘特」确认框——本地搜索（原文，没有写“无”）、超期、仅选中；
    筛了报工状态或只导出选中工序时再写出对应条件。"""
    entries = [
        [("本地搜索", view.query or "无")],
        [("超期", ACTUAL_GANTT_LATE_FILTER_LABELS[view.late])],
        [("仅选中", boolean_text(view.selected_task_ref is not None))],
    ]
    if view.feedback != "all":
        entries.append([("报工状态", ACTUAL_GANTT_FEEDBACK_FILTER_LABELS[view.feedback])])
    if view.selected_task_ref is not None:
        entries.append([("选中工序", view.selected_task_ref)])
    return detail_text(entries)


def _gaps_text(execution):
    """「数据缺项」一格：整道工序的缺项每条一条明细，写页面同一处的「记录问题」；指向某条报工的缺项先写它的报工单号
    （缺项与报工出自同一次投影，指向的报工必在这道工序的报工里），没有缺项写“无”。"""
    report_nos = {report["report_ref"]: report["report_no"] for report in execution["reports"]}
    return detail_text(
        [
            ([("报工单号", report_nos[gap["report_ref"]])] if "report_ref" in gap else [])
            + [("记录问题", gap["message"])]
            for gap in execution["data_gaps"]
        ]
    )


def _resource_name(names, ref):
    """资源格：没有引用写空；有引用就按本次资源目录取名（计划与报工引用到的资源都已进目录）。"""
    return None if ref is None else names[ref]


def _planned_executor(task, names):
    """「计划设备」「计划人员」「计划外协供应商」三格，按这一版排程行冻结的工序来源归属：外协工序不占本厂设备人员，
    设备、人员写“不适用”，供应商写这一版冻结的名称（没记供应商写“未指定外协供应商”）；本厂工序的供应商写“不适用”。"""
    if task["source"] == "external":
        supplier = task["supplier_label"]
        return [
            NOT_APPLICABLE_LABEL,
            NOT_APPLICABLE_LABEL,
            UNSPECIFIED_SUPPLIER_LABEL if supplier is None else supplier,
        ]
    return [
        _resource_name(names, task["machine_ref"]),
        _resource_name(names, task["operator_ref"]),
        NOT_APPLICABLE_LABEL,
    ]


def _actual_executor(task, report, names):
    """一条报工的「实际设备」「实际人员」：外协工序的报工不记本厂设备人员，写“不适用”。"""
    if task["source"] == "external":
        return [NOT_APPLICABLE_LABEL, NOT_APPLICABLE_LABEL]
    return [_resource_name(names, report["actual_machine_ref"]), _resource_name(names, report["actual_operator_ref"])]


def actual_gantt_csv(data, snapshot, view: AdmittedActualGanttView, *, byte_limit=MAX_ACTUAL_RESPONSE_BYTES):
    selected = view_items(data, view)
    stream = StringIO(newline="")
    writer = csv.writer(stream)
    buf = bytearray(b"\xef\xbb\xbf")

    def write_row(cells):
        stream.seek(0)
        stream.truncate(0)
        writer.writerow(cells)
        encoded = stream.getvalue().encode("utf-8")
        if len(buf) + len(encoded) > byte_limit:
            raise WorkbenchCommandRejected(
                "query_too_large",
                f"现场甘特 CSV 超过 {byte_limit // (1024 * 1024)} MB，请缩小范围后重新导出。",
                413,
            )
        buf.extend(encoded)

    write_row(HEADERS)
    if not selected:
        # 没有匹配的工序只写表头；资源范围里没有工序时，所选资源也不在本次资源目录里，下面的「查询范围」组不出来。
        return bytes(buf), 0, 0
    names = {row["ref"]: row["label"] or row["business_code"] for row in data["resources"]}
    count = 0
    as_of, scope_text, view_text = (
        local_time_text(snapshot["as_of"]),
        _scope_text(data["scope"], names),
        _view_text(view),
    )
    for item in selected:
        t, e = item["task"], item["execution"]
        basis, event_kind = e["completion_basis"], t.get("event_kind")
        prefix = [
            t["plan_ref"],
            t["task_ref"],
            t["operation_ref"],
            t["batch_id"],
            str(t["sequence"]) + " " + t["process_label"],
            local_time_text(t["start"]),
            local_time_text(t["end"]),
            *_planned_executor(t, names),
            e["target_quantity"],
            EXECUTION_STATE_TEXT[e["execution_state"]],
            None if basis is None else COMPLETION_BASIS_TEXT[basis],
            e["known_completed_quantity"],
            e["unknown_record_count"],
            local_time_text(e["confirmed_finish"]),
            DATA_QUALITY_TEXT[e["data_quality"]],
        ]
        # 普通工序没有计划事件类型与占用标记，这两格空着。
        suffix = [
            e["remaining_quantity"],
            _gaps_text(e),
            as_of,
            snapshot["snapshot_ref"],
            scope_text,
            view_text,
            None if event_kind is None else PLAN_EVENT_KIND_LABELS[event_kind],
            t.get("duration_seconds"),
            boolean_text(t.get("occupies_resources")),
            t["piece_id"],
            t["quantity"],
            t["batch_quantity"],
            PLAN_QUANTITY_BASIS_LABELS[t["quantity_basis"]],
            t["quantity_reason"],
        ]
        reports = e["reports"]
        if not reports:
            write_row([csv_cell(value) for value in prefix + _EMPTY_REPORT_DETAILS + suffix])
            count += 1
            continue
        for report in reports:
            details = [report[key] for key in _REPORT_REFS] + [
                local_time_text(report["actual_start"]),
                local_time_text(report["actual_end"]),
                report["completed_quantity"],
                report["effective_processing_hours"],
                *_actual_executor(t, report, names),
                report["remark"],
                local_time_text(report["recorded_at"]),
            ]
            write_row([csv_cell(value) for value in prefix + details + suffix])
            count += 1
    return bytes(buf), count, len(selected)
