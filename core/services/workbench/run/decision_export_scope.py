"""方案对比工作簿的两张附页：「指标计算方式」与「比较范围」（含导出时所选明细页签的筛选条件），以及各明细的工作表名。"""

from core.models.objective import OBJECTIVE_SPECS
from core.models.workbench_resource_file import DISPLAY_NAMES
from core.models.workbench_terms import (
    COMPARISON_MODE_LABELS,
    DECISION_ALLOCATION_FILTER_LABELS,
    DECISION_BATCH_SORT_LABELS,
    DECISION_CHANGE_KIND_LABELS,
    DECISION_CHANGEOVER_SORT_LABELS,
    DECISION_DELIVERY_FILTER_LABELS,
    DECISION_EVENT_SIDE_FILTER_LABELS,
    DECISION_FILTER_FIELD_LABELS,
    DECISION_GRAIN_LABELS,
    DECISION_OPERATION_SORT_LABELS,
    DECISION_PREPARATION_SORT_LABELS,
    DECISION_PRESSURE_FILTER_LABELS,
    DECISION_PROCESS_SORT_LABELS,
    DECISION_RESOURCE_SORT_LABELS,
    DECISION_WORK_SCOPE_LABELS,
    METRIC_GROUP_LABELS,
    METRIC_SCOPE_LABELS,
    METRIC_SOURCE_LABELS,
    PLAN_IMPACT_COLOR_TIER_LABELS,
    RESOURCE_VIEW_LABELS,
    SORT_DIRECTION_LABELS,
)
from core.services.workbench.facts.export_cells import boolean_text, detail_text, local_time_text
from core.services.workbench.facts.table_cells import percent_number

from .decision_export_cells import baseline_ref

#: 各明细页签导出的工作表名；资源时段按所选粒度出一张。计算过程分六张表，筛选页签写页面的页签名。
DETAIL_TITLES = {
    "batches": "批次影响",
    "operations": "工序变化",
    "resources": "资源影响",
    "preparation": "准备需求",
    "changeovers": "工种切换",
    "process": "计算过程",
}
PERIOD_TITLES = {"day": "资源逐日", "hour": "资源小时", "shift": "资源班次", "week": "资源逐周"}
DEFINITION_HEADERS = ("指标", "分组", "单位", "精度", "改善方向", "范围", "来源", "常用指标", "指标版本")
#: 查看基准状态。页面没有同一格的词（只在缺基准时写整句提示），沿用导出现有写法。
_BASELINE_STATE = {"available": "已保存", "absent": "排产时无正式计划", "selection_required": "需要选择基准"}
_IMPROVEMENT = {"lower": "越低越好", "higher": "越高越好", "neutral": "按实际需求判断"}
_SORT_LABELS = {
    "batches": DECISION_BATCH_SORT_LABELS,
    "operations": DECISION_OPERATION_SORT_LABELS,
    "resources": DECISION_RESOURCE_SORT_LABELS,
    "preparation": DECISION_PREPARATION_SORT_LABELS,
    "changeovers": DECISION_CHANGEOVER_SORT_LABELS,
}
_VALUE_LABELS = {
    "change_kind": DECISION_CHANGE_KIND_LABELS,
    "delivery_filter": DECISION_DELIVERY_FILTER_LABELS,
    "color_tier": PLAN_IMPACT_COLOR_TIER_LABELS,
    "order": SORT_DIRECTION_LABELS,
    "resource_kind": DISPLAY_NAMES,
    "grain": DECISION_GRAIN_LABELS,
    "pressure_filter": DECISION_PRESSURE_FILTER_LABELS,
    "work_scope": DECISION_WORK_SCOPE_LABELS,
    "allocation_state": DECISION_ALLOCATION_FILTER_LABELS,
    "event_side": DECISION_EVENT_SIDE_FILTER_LABELS,
}
_REFS = frozenset(("batch_ref", "resource_ref", "selected_batch_ref", "machine_ref", "process_candidate_ref"))
_TIMES = frozenset(("display_start", "display_end", "bucket_start", "bucket_end"))


def _threshold_text(ratio):
    """关注线照页面下拉的写法（RunDecisionResources.jsx 的 '≥' + F.percent）：百分数保留一位小数。比例经 ``percent_number``
    换成百分数，0.57 写 57.0，不会写成 56.99999999999999。"""
    return "≥" + format(percent_number(ratio), ".1f") + "%"


def definition_rows(data):
    for item in data["metric_definitions"]:
        yield [
            item["label"],
            METRIC_GROUP_LABELS[item["group"]],
            item["unit"],
            item["precision"],
            _IMPROVEMENT[item["improvement"]],
            METRIC_SCOPE_LABELS[item["scope"]],
            METRIC_SOURCE_LABELS[item["source"]],
            boolean_text(item["common"]),
            item["metric_version"],
        ]


def filter_title(section, filters):
    """导出所选明细页签的工作表名；资源时段的表名随筛选的粒度。"""
    return PERIOD_TITLES[filters["grain"]] if section == "resource-days" else DETAIL_TITLES[section]


def _filter_value(section, filters, names, key):
    value = filters[key]
    if key in _REFS:
        return names[key]
    if key in _TIMES:
        return local_time_text(value)
    if key == "pressure_threshold":
        return _threshold_text(value)
    if key == "objective":
        return OBJECTIVE_SPECS[value].process_label
    if key == "sort":
        return DECISION_PROCESS_SORT_LABELS[value] if section == "process" else _SORT_LABELS[section][value]
    return _VALUE_LABELS[key][value]


def _filter_description(section, filters, names):
    """所选明细页签的每个筛选条件写成“项目：值”，写页面上显示的字：所选对象写 ``names`` 里读取时带出的名称（批次号、
    资源与设备名称、候选名称），关注线写百分数，时段写时刻；没选的条件不写。"""
    if filters is None:
        return "完整比较范围"
    return detail_text(
        [
            [
                (label, _filter_value(section, filters, names, key))
                for key, label in DECISION_FILTER_FIELD_LABELS[section].items()
                if filters[key] is not None
            ]
        ]
    )


def scope_rows(data, snapshot):
    scope, baseline, section, filters = (
        data["scope"],
        data["baseline"],
        data["export_filter_section"],
        data["export_filters"],
    )
    entries = [
        ("排产编号", data["run"]["run_ref"]),
        ("归档编号", data["capture_ref"]),
        ("读取编号", snapshot["snapshot_ref"]),
        ("读取时间", local_time_text(snapshot["as_of"])),
        ("比较模式", COMPARISON_MODE_LABELS[scope["comparison_mode"]]),
        ("查看基准编号", baseline_ref(baseline)),
        ("查看基准状态", _BASELINE_STATE[baseline["state"]]),
        ("正式基准版本", baseline["version"]),
        ("正式来源候选编号", baseline["source_candidate_ref"]),
        ("所选方案编号", scope["selected_candidate_ref"]),
        ("推荐方案编号", data["recommendation"]["candidate_ref"]),
        ("范围起点（含）", local_time_text(scope["range_start"])),
        ("推荐版本", data["recommendation"]["recommendation_version"]),
        ("范围终点（不含）", local_time_text(scope["range_end"])),
        ("批次数", scope["batch_count"]),
        ("工序数", scope["operation_count"]),
        ("差值方向", "候选减查看基准"),
        ("资源视角", RESOURCE_VIEW_LABELS[scope["resource_view"]]),
        ("共同设备数", len(scope["resource_refs"]["machine"])),
        ("共同人员数", len(scope["resource_refs"]["operator"])),
        (
            "资源占用计算方式",
            "保存安排区间与归档可排窗口的交集；安排跨度跨非工作时段（含计划保留与已保存班外实绩）单列",
        ),
        ("资源冲突计算方式", "归档可排窗口内同时占用同一资源的不同永久工序"),
        (
            "非工作时段实绩",
            "仅核对已保存的现场报工实绩段：已知班表内有实绩落在非工作时段记为是；无安排来源，或实绩落入未知班表日且无已知班外命中留空；正常跨午休、跨夜、跨周末的计划预约一律记为否",
        ),
        (
            "零容量时段预约",
            "针对非实绩的正时长自制计划预约，先按整道预约完整区间核对归档冻结班表：整道完全落在已知班表内且与可排时段交集为 0 记为是；无安排来源，或存在未知班表日且无已知可排交集留空；与可排时段有正交集一律记为否，再按显示时段归入相交日格与时段格",
        ),
        ("周占用比例计算方式", "所选周内班表内占用工时之和除以可排工时之和；日峰值和高负荷日保留"),
        ("小时筛选范围", "当前显示小时区间；完整比较窗口单列"),
        ("筛选页签", None if section is None else filter_title(section, filters)),
        ("筛选条件", _filter_description(section, filters, data["export_filter_names"])),
        ("明细范围", "筛选结果全部页"),
        ("标准工时计算方式", "保存的工时定额乘以其对应的加工目标数量"),
        ("所需工时计算方式", "计算时保存的准备和加工所需标准工时；原加工目标与本次报工目标数量分别保留"),
        (
            "工种切换计算方式",
            "同一设备上相邻两段非零实占的工种不同，后一段实占开始时间在所选范围内（含开始、不含结束）",
        ),
        ("不计工种切换的工序", "外协工序，以及保存记录中明确的零工时工序"),
        (
            "准备工时统计范围",
            "本次所选批次；新安排、其他未安排、缺料未安排分别汇总；原安排、已开工和已完工工序分别列出",
        ),
        ("准备差值方向", "候选减基准，中性展示实际需求与安排覆盖变化"),
        ("推荐方案比较范围", "计算时推荐的方案与当前查看基准比较；交期差值只比较双方工序都已排齐的批次"),
        ("推荐工序安排范围", "本次所选批次的工序安排及未安排工序，包含所选时间范围之外及明细其他页的工序"),
        (
            "推荐依据来源",
            "计算时保存的主目标、目标方向、本轮推荐候选编号、各方向代表候选编号与缺项原因、各方向评分指标顺序、"
            "主目标保存评分和选择原因",
        ),
    ]
    if "export_process" in data:
        objectives = "、".join(
            OBJECTIVE_SPECS[name].process_label for name in data["export_process"]["export_objectives"]
        )
        entries += [
            ("过程范围", "本轮共同计算；本次导出的优化方向：" + objectives),
            (
                "过程工序统计范围",
                "已排工序成员数、排齐批次成员数和首次排齐标记，按评价范围统计；业务未安排工序见“整份对照：推荐与全部方案明细”导出里的“工序安排”“剩余需求”两张表。",
            ),
            ("过程计数方式", "进度、首次发现、评分改善与阶段起止都按排法计算序号记录；只有共同总耗时按毫秒记录"),
            ("进步事件", "进步事件记录排法计算序号、阶段、评价范围、业务主值和评分。"),
            ("排法计算次数", "排法计算预算次数按本次搜索深度给出；已用排法计算次数与复用排法计算次数分别统计"),
        ]
    return entries
