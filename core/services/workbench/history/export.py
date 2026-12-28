"""Native files from the same archived history and condition projections."""

import re

from core.models.enums import (
    BATCH_PRIORITY_LABELS,
    MERGE_MODE_LABELS,
    READY_STATUS_LABELS,
    SOURCE_TYPE_LABELS,
    YES_NO_LABELS,
)
from core.models.objective import OBJECTIVE_SPECS
from core.models.workbench_action_values import SpooledFileDownload
from core.models.workbench_terms import (
    DISPATCH_MODE_LABELS,
    DISPATCH_RULE_LABELS,
    EFFORT_QUANTITY_BASIS_LABELS,
    METRIC_GROUP_LABELS,
    METRIC_SCOPE_LABELS,
    METRIC_SOURCE_LABELS,
    SEARCH_DEPTH_TIER_LABELS,
    SORT_STRATEGY_LABELS,
)
from core.services.common.excel_instruction_sheet import close_write_only_sheets
from core.services.common.excel_templates import configure_export_sheet
from core.services.workbench.facts.bounded_export_stream import save_workbook_stream
from core.services.workbench.facts.execution_projection import EXECUTION_STATE_TEXT
from core.services.workbench.facts.export_cells import boolean_text, local_time_text
from core.services.workbench.facts.file_writer import check_capacity
from core.services.workbench.facts.process_file_xml import preserve_carriage_returns
from core.services.workbench.facts.table_cells import percent_number
from core.shared.strict_json import canonical_json

from ..run.decision_export import append_sheet_row as append_excel_row
from ..run.decision_export import csv_stream

FILENAME = "排产历史走势"
HISTORY_EXPORT_VERSION = 2
CSV_CONTENT_TYPE = "text/csv; charset=utf-8"
XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
SECTION_TITLES = {"entries": "历史记录", "conditions": "生产条件", "configurations": "排产算法设置"}

_TIMELINE_LABELS = {"run": "历次排产", "official": "已采用方案"}
_SOURCE_KIND_LABELS = {
    "run": "排产运行",
    "candidate_adoption": "候选方案采用",
    "trial_adoption": "试调方案采用",
}
_STATE_LABELS = {
    "all": "全部状态",
    "queued": "等待计算",
    "running": "正在计算",
    "complete": "计算完成",
    "partial": "已产出部分结果",
    "failed": "计算失败",
    "interrupted": "已中断",
    "committed": "已正式采用",
}
HISTORY_TIME_BASIS_LABELS = {
    "accepted_at_factory_local": "排产提交时间",
    "adopted_at_factory_local": "方案采用时间",
    "committed_at_utc_to_factory_local": "保存提交时间",
}
_WINDOW_MODE_LABELS = {"fixed_days": "按排产开始后天数", "absolute": "统一统计时段"}
_AVAILABILITY_LABELS = {"available": "可用", "partial": "部分缺项", "unavailable": "待确认"}
_METRIC_STATE_LABELS = {
    "complete": "完整",
    "partial": "部分",
    "unavailable": "待确认",
    "not_applicable": "不适用",
}
HISTORY_PAIR_STATE_LABELS = {"equal": "相同", "different": "有变化", "unknown": "待确认"}
_SIDE_STATE_LABELS = {"known": "已知", "unknown": "待确认"}
_CONCLUSION_STATE_LABELS = {
    "observed": "仅看走势",
    "comparable": "可直接对比",
    "improved": "改善",
    "worse": "变差",
    "equal": "持平",
    "different_conditions": "生产条件有变化",
    "different_objective": "优化目标有变化",
    "unavailable": "暂不可对比",
}
_IMPROVEMENT_LABELS = {"lower": "越低越好", "higher": "越高越好", "neutral": "按实际需求判断"}
_COMPARISON_MODE_LABELS = {"observed": "仅看走势", "same_conditions": "同条件对比"}
_ORDER_LABELS = {"desc": "从新到旧", "asc": "从旧到新"}
_SORT_LABELS = {"occurred_at": "发生时间"}
_ISSUE_CATEGORY_LABELS = {
    "entry": "排产记录",
    "resource_window": "统计时段",
    "metric": "指标",
    "conditions.before": "生产条件（对比基准）",
    "conditions.after": "生产条件（当前记录）",
    "configurations.before": "排产算法设置（对比基准）",
    "configurations.after": "排产算法设置（当前记录）",
    "comparison": "对比结论",
}
_FILTER_LABELS = {
    "timeline": "筛选 · 记录分类",
    "date_from": "筛选 · 发生起日",
    "date_to": "筛选 · 发生止日",
    "metric_keys": "筛选 · 所选指标",
    "comparison": "筛选 · 对比方式",
    "reference_run_ref": "筛选 · 对比基准排产编号",
    "selected_entry_ref": "筛选 · 当前记录编号",
    "range_start": "筛选 · 统计时段开始",
    "range_end": "筛选 · 统计时段结束",
    "resource_window_days": "筛选 · 统计天数",
    "state": "筛选 · 状态",
    "sort": "筛选 · 排序项",
    "order": "筛选 · 排序方向",
}
HISTORY_FIELD_LABELS = {
    "availability": "资料是否齐全",
    "start_date": "排产起日",
    "end_date": "排产止日",
    "ready_check": "齐套检查",
    "material_strategy": "物料齐套规则",
    "hold_window": "不重排时段",
    "missing_resource_policy": "缺设备人员规则",
    "completed_policy": "执行记录规则",
    "quantity": "数量",
    "due_date": "交期",
    "priority": "优先级",
    "ready_status": "齐套状态",
    "ready_date": "齐套日期",
    "status": "状态",
    "seq": "工序顺序",
    "source": "安排类型",
    "op_type_id": "工种",
    "setup_hours": "准备定额",
    "unit_hours": "单件加工定额",
    "machine_id": "指定设备",
    "operator_id": "指定人员",
    "supplier_id": "外协供应商",
    "ext_days": "外协周期",
    "target_quantity": "目标数量",
    "remaining_quantity": "剩余数量",
    "objective": "优化目标",
    "search_depth_tier": "搜索深度",
    "batch_member": "参排批次",
    "operation_member": "应排工序",
    "frozen_member": "冻结不重排工序",
    "part_no": "所属零件",
    "sort_strategy": "排产规则",
    "priority_weight": "优先级权重",
    "due_weight": "交期权重",
    "ready_weight": "齐套权重",
    "dispatch_mode": "工序派工方式",
    "dispatch_rule": "工序派工规则",
    "auto_assign_enabled": "未指定设备或人员时，系统自动分配",
    "algo_mode": "算法模式",
    "graph_analysis_mode": "工序关联优化",
    "objective_name": "目标名称",
    "primary_objective": "主目标",
    "target_objectives": "同时探索方向",
    "material_ref": "物料",
    "available_qty": "可用量",
    "required_qty": "需求量",
    "use_operation_ref": "用料工序",
    "reviewed_quantity": "已核对批次数量",
    "quantity_review_required": "待重新核对用料",
    "end_sequence": "外协段末序",
    "group_ref": "外协组",
    "merge_mode": "外协周期计算方式",
    "sequence": "外协工序序号",
    "start_sequence": "外协段首序",
    "total_days": "整段周期（天）",
    "supplier_facts": "供应商资料",
    "default_days": "默认外协周期（天）",
    "internal_work_type_eligible": "工种可用于自制",
    "resource_ref": "设备或人员",
    "work_type_ref": "设备支持工种",
    "work_type_eligible": "人员具备该工种资格",
    "max_concurrent_machines": "同时看机上限",
    "authorization": "人员设备授权",
    "is_primary": "主操设备",
    "skill_rank": "技能等级",
    "effective_hours": "当日有效工时",
    "allow_normal": "允许普通件",
    "allow_urgent": "允许急件",
    "efficiency": "时段效率",
    "end": "时段结束",
    "start": "时段开始",
    "pinned": "批次钉死",
    "execution_state": "执行状态",
    "first_actual_start": "首次实际开工时间",
    "confirmed_finish": "已确认完工时间",
    "known_completed_quantity": "已知累计完工数量",
    "quantity_complete": "报工数量已达目标",
    "records_complete": "报工必填项已齐全",
    "target_basis": "目标数量依据",
    "finish_estimate": "预计完工时间",
    "open_pause_ref": "未恢复的暂停编号",
    "open_pause_at": "暂停时间",
    "actual_start": "实际开始时间",
    "actual_end": "实际结束时间",
    "actual_machine_ref": "实际设备",
    "actual_operator_ref": "实际人员",
    "completed_quantity": "本次报工完工数量",
    "effective_processing_hours": "本次有效加工工时",
    "reserved_wall_hours": "原正式计划占用时长（小时）",
    "end_time": "正式安排结束",
    "start_time": "正式安排开始",
}
_OBJECTIVE_LABELS = {key: spec.candidate_label for key, spec in OBJECTIVE_SPECS.items()}
_OBJECTIVE_FIELDS = frozenset(("objective", "objective_name", "primary_objective"))
HISTORY_SCORE_FIELD_LABELS = {
    "failed_ops": "未安排工序",
    "overdue_count": "超期批次",
    "total_tardiness_hours": "总拖期",
    "weighted_tardiness_hours": "加权拖期",
    "makespan_hours": "排产总时长",
    "changeover_count": "工种切换",
}
_ATC_RULE = re.compile(r"^atc:k=([0-9.]+)$")
_CONDITION_VALUE_LABELS = {
    "sort_strategy": SORT_STRATEGY_LABELS,
    "dispatch_mode": DISPATCH_MODE_LABELS,
    "algo_mode": {"greedy": "快速计算", "improve": "精细计算"},
    "graph_analysis_mode": {"off": "关闭", "report": "不参与排产", "on": "参与排产"},
    "search_depth_tier": SEARCH_DEPTH_TIER_LABELS,
    "auto_assign_enabled": YES_NO_LABELS,
    "freeze_window_enabled": YES_NO_LABELS,
    "material_strategy": {"strict": "等整批物料齐套", "stage": "按工序物料齐套"},
    "missing_resource_policy": {"auto_assign": "自动分配", "exclude": "暂不排"},
    "completed_policy": {"preserve_actuals": "保留开工和完工记录"},
    "priority": BATCH_PRIORITY_LABELS,
    "ready_status": READY_STATUS_LABELS,
    "source": SOURCE_TYPE_LABELS,
    "merge_mode": MERGE_MODE_LABELS,
    "is_primary": YES_NO_LABELS,
    "execution_state": EXECUTION_STATE_TEXT,
    "target_basis": EFFORT_QUANTITY_BASIS_LABELS,
    "status": {"active": "启用", "inactive": "停用", "maintain": "停机"},
}
_CONDITION_TIME_FIELDS = frozenset(
    (
        "start",
        "end",
        "start_time",
        "end_time",
        "actual_start",
        "actual_end",
        "first_actual_start",
        "confirmed_finish",
        "finish_estimate",
        "open_pause_at",
    )
)
_TIME_PATHS = frozenset(
    (
        "occurred_at",
        "times.accepted_at",
        "times.started_at",
        "times.finished_at",
        "times.adopted_at",
        "times.schedule_time",
        "reading_context.resource_window.start",
        "reading_context.resource_window.end",
    )
)

ENTRY_FIELDS = (
    ("历史记录编号", "entry_ref"),
    ("记录分类", "timeline"),
    ("来源类型", "source_kind"),
    ("记录名称", "label"),
    ("记录状态", "state"),
    ("发生时间", "occurred_at"),
    ("时间来源", "time_basis"),
    ("正式计划版本", "identity.plan_version"),
    ("排产提交时间", "times.accepted_at"),
    ("计算开始时间", "times.started_at"),
    ("计算结束时间", "times.finished_at"),
    ("方案采用时间", "times.adopted_at"),
    ("正式记录时间", "times.schedule_time"),
    ("排产时正式计划版本", "baseline.version"),
    ("结果状态", "source.state"),
    ("结果缺项说明", "source.reason.message"),
    ("批次数", "scope.batch_count"),
    ("工序数", "scope.operation_count"),
    ("计划生产总数", "scope.batch_quantity.value"),
    ("计划生产总数已统计部分", "scope.batch_quantity.known_subtotal"),
    ("计划生产总数单位", "scope.batch_quantity.unit"),
    ("应排需求（小时）", "scope.demand_hours"),
    ("统计时段方式", "reading_context.resource_window.mode"),
    ("统计时段开始", "reading_context.resource_window.start"),
    ("统计时段结束", "reading_context.resource_window.end"),
    ("统计天数", "reading_context.resource_window.days"),
    ("统计时段状态", "reading_context.resource_window.state"),
    ("统计时段缺项说明", "reading_context.resource_window.reason.message"),
)
METRIC_FIELDS = (
    ("统计状态", "state"),
    ("统计范围", "scope"),
    ("对比基准", "comparison_baseline_label"),
    ("已统计数", "known_count"),
    ("待确认数", "unknown_count"),
    ("总数", "total_count"),
    ("班表内已排工时（小时）", "numerator_hours"),
    ("班表可排总工时（小时）", "denominator_hours"),
    ("待确认工序数", "unknown_workload_count"),
    ("指标缺项说明", "reason.message"),
)
ENTRY_MEMBER_FIELDS = (
    ("计划生产总数覆盖批次", "scope.batch_quantity.covered_batch_refs", "批次"),
    ("范围批次", "scope.batch_refs", "批次"),
    ("范围工序", "scope.operation_refs", "工序"),
    ("统计时段设备", "reading_context.resource_window.cohort.machine_refs", "设备"),
    ("统计时段人员", "reading_context.resource_window.cohort.operator_refs", "人员"),
)
METRIC_MEMBER_FIELDS = (
    ("指标覆盖批次", "covered_batch_refs", "批次"),
    ("指标覆盖工序", "covered_operation_refs", "工序"),
    ("指标覆盖资源", "covered_resource_refs", "资源"),
    ("指标结案批次", "closed_out_batch_refs", "批次"),
)
MEMBER_HEADERS = ("成员项", "成员名称", "成员类别", "成员数量", "成员顺序", "成员编号")
ENTRY_HEADERS = (
    ("记录类型",)
    + tuple(label for label, _path in ENTRY_FIELDS)
    + ("指标标识", "指标", "单位", "数值", "已统计部分")
    + tuple(label for label, _path in METRIC_FIELDS)
    + MEMBER_HEADERS
)
PAIR_HEADERS = ("记录分类", "当前记录编号", "对比基准编号")
SIDE_HEADERS = ("已保存", "状态", "保存值", "缺项说明")
DETAIL_HEADERS = (
    PAIR_HEADERS
    + ("记录类型", "类别名称", "资料名称", "对比项", "对比结果")
    + tuple(prefix + label for prefix in ("对比基准", "当前记录") for label in SIDE_HEADERS)
    + ("说明",)
)
DEFINITION_HEADERS = ("指标标识", "指标", "分组", "单位", "显示精度", "改善方向", "统计范围", "数据来源", "常用指标")
SCOPE_HEADERS = ("项目", "数值或说明")
ISSUE_HEADERS = ("历史记录编号", "缺项类别", "涉及项", "状态", "说明")


def _at(document, path):
    for field in path.split("."):
        if document is None:
            return None
        document = document[field]
    return document


def _label(mapping, value):
    return mapping[value] if value is not None else None


def _entry_ref(entry):
    return entry["entry_ref"] if entry is not None else None


def _pair_common(data):
    selected, reference = data["selection"]["entry"], data["selection"]["reference"]
    return [
        _label(_TIMELINE_LABELS, data["filters"]["timeline"]),
        _entry_ref(selected),
        _entry_ref(reference),
    ]


def _display_number(value, unit):
    return percent_number(value) if value is not None and unit == "%" else value


def _entry_cell(entry, path):
    value = _at(entry, path)
    if path in _TIME_PATHS:
        return local_time_text(value)
    if path == "timeline":
        return _label(_TIMELINE_LABELS, value)
    if path == "source_kind":
        return _label(_SOURCE_KIND_LABELS, value)
    if path == "state":
        return _label(_STATE_LABELS, value)
    if path == "time_basis":
        return _label(HISTORY_TIME_BASIS_LABELS, value)
    if path in ("source.state", "reading_context.resource_window.state"):
        return _label(_AVAILABILITY_LABELS, value)
    if path == "reading_context.resource_window.mode":
        return _label(_WINDOW_MODE_LABELS, value)
    return _native_value(value)


def _metric_cell(metric, path):
    value = _at(metric, path)
    if path == "state":
        return _label(_METRIC_STATE_LABELS, value)
    if path == "scope":
        return _label(METRIC_SCOPE_LABELS, value)
    return _native_value(value)


def entry_rows(data):
    definitions = {row["key"]: row for row in data["metric_definitions"]}
    for entry in data["entries"]:
        identity = [_entry_cell(entry, path) for _label_text, path in ENTRY_FIELDS]
        for key in data["filters"]["metric_keys"]:
            metric, definition = entry["metrics"][key], definitions[key]
            yield (
                ["指标值"]
                + identity
                + [
                    key,
                    definition["label"],
                    metric["unit"],
                    _display_number(metric["value"], metric["unit"]),
                    _display_number(metric["known_subtotal"], metric["unit"]),
                ]
                + [_metric_cell(metric, path) for _label_text, path in METRIC_FIELDS]
                + [None] * len(MEMBER_HEADERS)
            )
        yield from entry_member_rows(entry, definitions, data["filters"]["metric_keys"])


def entry_member_rows(entry, definitions, metric_keys):
    """Preserve each coverage collection and member without packing arbitrary scope into one cell."""
    # Member rows link to their scalar history/metric row via 历史记录编号 and 指标标识.
    # 成员数量 distinguishes all three states: None (unknown), 0 (known empty set), >0 (non-empty set).
    identity = [
        _entry_cell(entry, path) if path in ("entry_ref", "timeline") else None for _label_text, path in ENTRY_FIELDS
    ]
    metric_blanks = [None] * len(METRIC_FIELDS)
    scopes = [
        ("范围成员", None, None, entry, ENTRY_MEMBER_FIELDS),
        *(
            ("指标覆盖成员", key, definitions[key]["label"], entry["metrics"][key], METRIC_MEMBER_FIELDS)
            for key in metric_keys
        ),
    ]
    for record_type, metric_key, metric_label, source, fields in scopes:
        prefix = [record_type] + identity + [metric_key, metric_label, None, None, None] + metric_blanks
        for label, path, kind in fields:
            values = _at(source, path)
            count = None if values is None else len(values)
            members = enumerate(values, 1) if values else ((None, None),)
            for index, reference in members:
                yield prefix + [path, label, kind, count, index, reference]


def _dispatch_rule_label(value):
    match = _ATC_RULE.match(value)
    if match is not None:
        return f"{DISPATCH_RULE_LABELS['atc']}（交期视野 {match.group(1)}）"
    return DISPATCH_RULE_LABELS[value]


def _condition_value(field, value):
    if value is None:
        return None
    if isinstance(value, bool):
        return boolean_text(value)
    if field == "due_date":
        return "未指定交期" if value == "9999-12-31" else value
    if field == "dispatch_rule":
        return _dispatch_rule_label(value)
    if field in _OBJECTIVE_FIELDS:
        if isinstance(value, dict):
            order = " → ".join(HISTORY_SCORE_FIELD_LABELS[item] for item in value["field_order"])
            return f"{_OBJECTIVE_LABELS[value['name']]}（评分顺序：{order}）"
        return _OBJECTIVE_LABELS[value]
    if field == "target_objectives":
        return " · ".join(_OBJECTIVE_LABELS[item] for item in value)
    if field in _CONDITION_TIME_FIELDS and isinstance(value, str):
        return local_time_text(value)
    mapping = _CONDITION_VALUE_LABELS.get(field)
    if mapping is not None:
        return mapping[value]
    return _native_value(value)


def _side_condition_value(field, side):
    if not side["present"] or side["state"] != "known":
        return None
    if side["display_value"] is not None:
        return _native_value(side["display_value"])
    if field == "hold_window":
        value = side["value"]
        if value is None:
            return "不设"
        return f"{local_time_text(value['start'])} 至 {local_time_text(value['end'])}"
    return _condition_value(field, side["value"])


def _side_values(field, side):
    return [
        boolean_text(side["present"]),
        _label(_SIDE_STATE_LABELS, side["state"]),
        _side_condition_value(field, side),
        _at(side, "reason.message"),
    ]


def detail_rows(data, section):
    common, comparison = _pair_common(data), data["comparison"]
    pair = data["selection"]
    if pair["entry"] is None or pair["reference"] is None:
        conclusion = comparison["conclusion"]
        explanation = (
            conclusion["reason"]["message"]
            if conclusion["reason"] is not None
            else "查看生产条件和排产算法设置的逐项对比，请先选定当前记录和对比基准。"
        )
        yield (
            common
            + ["说明", None, None, None, _label(_CONCLUSION_STATE_LABELS, conclusion["state"])]
            + [None] * (len(SIDE_HEADERS) * 2)
            + [explanation]
        )
        return
    group = comparison[section]
    categories = {category["key"]: category["label"] for category in group["categories"]}
    for row in group["rows"]:
        field = row["field"]
        yield (
            common
            + [
                "对比项",
                categories[row["category"]],
                row["entity"]["label"],
                HISTORY_FIELD_LABELS[field],
                _label(HISTORY_PAIR_STATE_LABELS, row["state"]),
            ]
            + _side_values(field, row["before"])
            + _side_values(field, row["after"])
            + [None]
        )


def definition_rows(data):
    for definition in data["metric_definitions"]:
        yield [
            definition["key"],
            definition["label"],
            _label(METRIC_GROUP_LABELS, definition["group"]),
            definition["unit"],
            definition["precision"],
            _label(_IMPROVEMENT_LABELS, definition["improvement"]),
            _label(METRIC_SCOPE_LABELS, definition["scope"]),
            _label(METRIC_SOURCE_LABELS, definition["source"]),
            boolean_text(definition["common"]),
        ]


def _filter_display(key, value, definitions):
    if value is None:
        return None
    if key == "timeline":
        return _label(_TIMELINE_LABELS, value)
    if key == "comparison":
        return _label(_COMPARISON_MODE_LABELS, value)
    if key == "state":
        return _label(_STATE_LABELS, value)
    if key == "sort":
        return _label(_SORT_LABELS, value)
    if key == "order":
        return _label(_ORDER_LABELS, value)
    if key in ("range_start", "range_end"):
        return local_time_text(value)
    if key == "metric_keys":
        return "、".join(definitions[item]["label"] for item in value)
    return _native_value(value)


def scope_rows(data, as_of: str, sections):
    selection, comparison = data["selection"], data["comparison"]
    definitions = {row["key"]: row for row in data["metric_definitions"]}
    fields = [
        ("导出时间", local_time_text(as_of)),
        ("明细范围", "当前筛选的全部记录"),
        ("当前记录编号", _entry_ref(selection["entry"])),
        ("对比基准编号", _entry_ref(selection["reference"])),
        ("历次排产记录数", data["totals"]["run"]),
        ("已采用方案记录数", data["totals"]["official"]),
        ("当前筛选记录数", data["totals"]["filtered"]),
    ]
    conclusion = comparison["conclusion"] if comparison is not None else None
    if conclusion is not None and (
        "entries" in sections or selection["entry"] is None or selection["reference"] is None
    ):
        fields += [
            ("比较结论状态", _label(_CONCLUSION_STATE_LABELS, conclusion["state"])),
            ("比较结论", conclusion["message"]),
            ("比较原因说明", _at(conclusion, "reason.message")),
        ]
    if "conditions" in sections:
        fields.append(("生产条件状态", _label(HISTORY_PAIR_STATE_LABELS, comparison["conditions"]["state"])))
    if "configurations" in sections:
        fields.append(("排产算法设置状态", _label(HISTORY_PAIR_STATE_LABELS, comparison["configurations"]["state"])))
    if "conditions" in sections or "configurations" in sections:
        fields.append(("对比方向", "对比基准 → 当前记录"))
    has_entries = "entries" in sections
    if has_entries:
        fields += [
            ("百分比显示方式", "导出数值按百分数显示（如 85 表示 85%）；已排工时与可排总工时按小时显示"),
            ("计算耗时单位", "秒"),
            ("指标说明", "指标计算方式表列出全部历史指标的计算说明"),
            ("记录类型说明", "历史记录表包含指标值、范围成员、指标覆盖成员三类行，按历史记录编号和指标标识关联"),
            ("成员数量说明", "成员数量为空表示未知，0 表示空集合，大于 0 时按成员顺序逐行列出成员编号"),
        ]
    else:
        fields.append(("指标说明", "指标计算方式表列出全部历史指标的计算说明"))
    for key, value in data["filters"].items():
        if key not in ("page", "size", "condition_page", "condition_size"):
            fields.append((_FILTER_LABELS[key], _filter_display(key, value, definitions)))
    rw = data["resource_window"]
    fields += [
        ("统计时段 · 方式", _label(_WINDOW_MODE_LABELS, rw["mode"])),
        ("统计时段 · 开始", local_time_text(rw["start"])),
        ("统计时段 · 结束", local_time_text(rw["end"])),
        ("统计时段 · 天数", rw["days"]),
    ]
    if "configurations" in sections and comparison["objective"] is not None:
        fields.append(("比较 · 优化目标状态", _label(HISTORY_PAIR_STATE_LABELS, comparison["objective"]["state"])))
    if "entries" in sections and ("conditions" in sections or "configurations" in sections):
        deltas = comparison["metric_deltas"]
        comparable = sum(1 for item in deltas.values() if item["state"] == "comparable")
        fields.append(("比较 · 可直接对比指标数", comparable))
        fields.append(("比较 · 不可直接对比指标数", len(deltas) - comparable))
    for label, value in fields:
        yield [label, _native_value(value)]


def issue_rows(data, sections):
    definitions = {row["key"]: row for row in data["metric_definitions"]}
    if "entries" in sections:
        for entry in data["entries"]:
            ref = entry["entry_ref"]
            source = entry["source"]
            for reason in entry["issues"]:
                yield [
                    ref,
                    _ISSUE_CATEGORY_LABELS["entry"],
                    None,
                    _label(_AVAILABILITY_LABELS, source["state"]),
                    reason["message"],
                ]
            # 范围与批次总量恒完整、没有缺项原因（metrics._scope）；条目层面会缺项的只有统计时段。
            window = entry["reading_context"]["resource_window"]
            if window["reason"] is not None:
                yield [
                    ref,
                    _ISSUE_CATEGORY_LABELS["resource_window"],
                    None,
                    _label(_AVAILABILITY_LABELS, window["state"]),
                    window["reason"]["message"],
                ]
            for key in data["filters"]["metric_keys"]:
                metric = entry["metrics"][key]
                if metric["reason"] is not None or metric["state"] in ("partial", "unavailable"):
                    yield [
                        ref,
                        _ISSUE_CATEGORY_LABELS["metric"],
                        definitions[key]["label"],
                        _label(_METRIC_STATE_LABELS, metric["state"]),
                        _at(metric["reason"], "message"),
                    ]
    comparison = data["comparison"]
    if comparison is not None:
        for comp_section in ("conditions", "configurations"):
            if comp_section not in sections:
                continue
            for row in comparison[comp_section]["rows"]:
                for name, entry in (("before", data["selection"]["reference"]), ("after", data["selection"]["entry"])):
                    side = row[name]
                    if side["reason"] is not None:
                        yield [
                            _entry_ref(entry),
                            _ISSUE_CATEGORY_LABELS[comp_section + "." + name],
                            HISTORY_FIELD_LABELS[row["field"]],
                            _label(_SIDE_STATE_LABELS, side["state"]),
                            side["reason"]["message"],
                        ]
        conclusion = comparison["conclusion"]
        if (
            conclusion is not None
            and conclusion["reason"] is not None
            and ("entries" in sections or data["selection"]["entry"] is None or data["selection"]["reference"] is None)
        ):
            yield [
                _entry_ref(data["selection"]["entry"]),
                _ISSUE_CATEGORY_LABELS["comparison"],
                None,
                _label(_CONCLUSION_STATE_LABELS, conclusion["state"]),
                conclusion["reason"]["message"],
            ]


def write_history_export(data, as_of: str, fmt, section):
    sections = tuple(SECTION_TITLES) if section == "all" else (section,)
    tables, count = {}, 0

    def counted(rows):
        nonlocal count
        for row in rows:
            count += 1
            yield row

    for name in sections:
        if name == "entries":
            headers, rows = ENTRY_HEADERS, entry_rows(data)
        else:
            headers, rows = DETAIL_HEADERS, detail_rows(data, name)
        tables[SECTION_TITLES[name]] = headers, counted(rows)
    if fmt == "csv":
        headers, rows = next(iter(tables.values()))
        stream = csv_stream(headers, rows)
    else:
        tables["指标计算方式"] = DEFINITION_HEADERS, definition_rows(data)
        tables["比较范围"] = SCOPE_HEADERS, scope_rows(data, as_of, sections)
        tables["数据缺项"] = ISSUE_HEADERS, issue_rows(data, sections)
        stream = _xlsx(tables)
    return SpooledFileDownload(
        FILENAME + "." + fmt, CSV_CONTENT_TYPE if fmt == "csv" else XLSX_CONTENT_TYPE, stream, count
    )


def _native_value(value):
    if isinstance(value, bool):
        return boolean_text(value)
    return canonical_json(value) if isinstance(value, (dict, list, tuple)) else value


def _xlsx(tables):
    import openpyxl

    workbook = openpyxl.Workbook(write_only=True)
    try:
        for title, (headers, rows) in tables.items():
            sheet = workbook.create_sheet(title)
            configure_export_sheet(sheet, [24] * len(headers))
            append_excel_row(sheet, headers)
            for number, row in enumerate(rows, 1):
                check_capacity(number, "xlsx")
                append_excel_row(sheet, row, headers=headers, row_number=number + 1)
            preserve_carriage_returns(sheet)
        return save_workbook_stream(workbook)
    finally:
        close_write_only_sheets(workbook.worksheets)
        workbook.close()
