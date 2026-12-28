"""Whole-cohort CSV, including each report and explicit unknown semantics."""

from core.models.resource_identity import resource_display_label
from core.models.workbench_resource_file import DISPLAY_NAMES
from core.models.workbench_terms import (
    ACTUAL_GANTT_FEEDBACK_FILTER_LABELS,
    ACTUAL_GANTT_LATE_FILTER_LABELS,
    PLAN_EVENT_KIND_LABELS,
    PLAN_QUANTITY_BASIS_LABELS,
)
from core.services.report.plan_labels import NOT_APPLICABLE_LABEL, UNSPECIFIED_SUPPLIER_LABEL
from core.services.workbench.facts.bounded_export_stream import spooled_csv_stream_with_count
from core.services.workbench.facts.execution_projection import (
    DATA_QUALITY_TEXT,
    EXECUTION_STATE_TEXT,
)
from core.services.workbench.facts.export_cells import boolean_text, csv_cell, detail_text, local_time_text

from .actual_gantt import MAX_ACTUAL_RESPONSE_BYTES
from .actual_gantt_scope import AdmittedActualGanttView, planned_identity, view_items

HEADERS = [
    "批次",
    "工序",
    "计划开工",
    "计划完工",
    "计划设备",
    "计划人员",
    "计划外协供应商",
    "计划应做",
    "整道状态",
    "已知完成数量",
    "未知记录数",
    "整道实际完工",
    "资料完整性",
    "报工单号",
    "本次开工",
    "本次完工",
    "本次数量",
    "有效工时（小时）",
    "实际设备",
    "实际人员",
    "备注",
    "登记时间",
    "剩余数量",
    "资料待补",
    "数据截至",
    "查询范围",
    "页内筛选",
    "计划事件类型",
    "计划时长（秒）",
    "计划占用资源",
    "原计划应做",
    "计划批次数量",
    "计划数量依据",
]


_EMPTY_REPORT_DETAILS = [None] * 9


def _task_label(task):
    return f"{task['batch_id']} · {task['sequence']} {task['process_label']}"


def _scope_text(plan, scope, names, selected):
    """「查询范围」一格：选了的条件逐条写成页面上的叫法（对照计划、原计划时段、计划完工日期、资源、批次、仅看来源任务），
    没选的不写；对照计划写正式计划版本号，不裸打 48 位内部编号。"""
    entries = [[("对照计划", f"正式计划第 {plan['version']} 版")]]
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
        entries.append([("仅看来源任务", _task_label(selected[0]["task"]))])
    return detail_text(entries)


def _view_text(view: AdmittedActualGanttView, selected):
    """「页内筛选」一格：写法同页面「导出现场实际甘特」确认框——搜索（原文，没有写“无”）、超期、仅选中；
    筛了报工状态或只导出选中工序时再写出对应条件。"""
    entries = [
        [("搜索", view.query or "无")],
        [("超期", ACTUAL_GANTT_LATE_FILTER_LABELS[view.late])],
        [("仅选中", boolean_text(view.selected_task_ref is not None))],
    ]
    if view.feedback != "all":
        entries.append([("报工状态", ACTUAL_GANTT_FEEDBACK_FILTER_LABELS[view.feedback])])
    if view.selected_task_ref is not None:
        entries.append([("选中工序", _task_label(selected[0]["task"]))])
    return detail_text(entries)


def _gaps_text(execution):
    """「资料待补」一格：整道工序的待补每条一条明细；指向某条报工的待补先写它的报工单号，没有待补写“无”。"""
    report_nos = {report["report_ref"]: report["report_no"] for report in execution["reports"]}
    return detail_text(
        [
            ([("报工单号", report_nos[gap["report_ref"]])] if "report_ref" in gap else [])
            + [("资料待补", gap["message"])]
            for gap in execution["data_gaps"]
        ]
    )


def _resource_name(names, ref):
    """资源格：没有引用写空；有引用就按本次资源目录取名（计划与报工引用到的资源都已进目录）。"""
    return None if ref is None else names[ref]


def _planned_resource_name(task, kind, directory):
    """计划资源格：唯一取 (directory[ref].business_code, task[kind + '_label'])，不借实际目录名补计划历史。"""
    identity = planned_identity(task, kind, directory)
    return None if identity is None else resource_display_label(*identity)


def _planned_executor(task, directory):
    """「计划设备」「计划人员」「计划外协供应商」三格，按这一版排程行冻结的工序来源归属：外协工序不占本厂设备人员，
    设备、人员写“不适用”，供应商写这一版冻结的名称（没记供应商写“未指定外协供应商”）；本厂工序的设备、人员唯一取
    本行冻结名称配业务编码，供应商写“不适用”。"""
    if task["source"] == "external":
        supplier = task["supplier_label"]
        return [
            NOT_APPLICABLE_LABEL,
            NOT_APPLICABLE_LABEL,
            UNSPECIFIED_SUPPLIER_LABEL if supplier is None else supplier,
        ]
    return [
        _planned_resource_name(task, "machine", directory),
        _planned_resource_name(task, "operator", directory),
        NOT_APPLICABLE_LABEL,
    ]


def _actual_executor(task, report, names):
    """一条报工的「实际设备」「实际人员」：外协工序的报工不记本厂设备人员，写“不适用”。"""
    if task["source"] == "external":
        return [NOT_APPLICABLE_LABEL, NOT_APPLICABLE_LABEL]
    return [_resource_name(names, report["actual_machine_ref"]), _resource_name(names, report["actual_operator_ref"])]


def actual_gantt_csv(data, as_of: str, view: AdmittedActualGanttView, *, byte_limit=MAX_ACTUAL_RESPONSE_BYTES):
    directory = {row["ref"]: row for row in data["resources"]}
    selected = view_items(data, view, directory)
    error_message = f"现场甘特 CSV 超过 {byte_limit // (1024 * 1024)} MB，请缩小范围后重新导出。"
    if not selected:
        # 没有匹配的工序只写表头；资源范围里没有工序时，所选资源也不在本次资源目录里，下面的「查询范围」组不出来。
        stream, _ = spooled_csv_stream_with_count(
            HEADERS,
            (),
            max_bytes=byte_limit,
            error_code="query_too_large",
            error_message=error_message,
        )
        return stream, 0, 0
    names = {ref: resource_display_label(row["business_code"], row["label"]) for ref, row in directory.items()}
    as_of_text, scope_text, view_text = (
        local_time_text(as_of),
        _scope_text(data["plan"], data["scope"], names, selected),
        _view_text(view, selected),
    )

    def _rows():
        for item in selected:
            t, e = item["task"], item["execution"]
            event_kind = t.get("event_kind")
            prefix = [
                t["batch_id"],
                str(t["sequence"]) + " " + t["process_label"],
                local_time_text(t["start"]),
                local_time_text(t["end"]),
                *_planned_executor(t, directory),
                e["target_quantity"],
                EXECUTION_STATE_TEXT[e["execution_state"]],
                e["known_completed_quantity"],
                e["unknown_record_count"],
                local_time_text(e["confirmed_finish"]),
                DATA_QUALITY_TEXT[e["data_quality"]],
            ]
            # 普通工序没有计划事件类型与占用标记，这两格空着。
            suffix = [
                e["remaining_quantity"],
                _gaps_text(e),
                as_of_text,
                scope_text,
                view_text,
                None if event_kind is None else PLAN_EVENT_KIND_LABELS[event_kind],
                t.get("duration_seconds"),
                boolean_text(t.get("occupies_resources")),
                t["quantity"],
                t["batch_quantity"],
                PLAN_QUANTITY_BASIS_LABELS[t["quantity_basis"]],
            ]
            reports = e["reports"]
            if not reports:
                yield [csv_cell(value) for value in prefix + _EMPTY_REPORT_DETAILS + suffix]
                continue
            for report in reports:
                details = [
                    report["report_no"],
                    local_time_text(report["actual_start"]),
                    local_time_text(report["actual_end"]),
                    report["completed_quantity"],
                    report["effective_processing_hours"],
                    *_actual_executor(t, report, names),
                    report["remark"],
                    local_time_text(report["recorded_at"]),
                ]
                yield [csv_cell(value) for value in prefix + details + suffix]

    stream, count = spooled_csv_stream_with_count(
        HEADERS,
        _rows(),
        max_bytes=byte_limit,
        error_code="query_too_large",
        error_message=error_message,
    )
    return stream, count, len(selected)
