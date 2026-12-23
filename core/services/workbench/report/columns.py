"""Report topics and catalog export titles: single source of truth for columns, summary items, sort keys, row source and titles."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Dict, List, Mapping, Tuple

OPERATION_COLUMNS: Tuple[Tuple[str, str], ...] = (
    ("batch_label", "批次"),
    ("operation_label", "工序"),
    ("planned_start", "计划开工"),
    ("planned_end", "计划完工"),
    ("actual_start", "实际开工"),
    ("confirmed_finish", "已确认整道完工"),
    ("execution_label", "执行情况"),
    ("finish_deviation_minutes", "完工偏差（分钟）"),
    ("elapsed_since_planned_minutes", "到期未确认已过（分钟）"),
    ("known_completed_quantity", "已知累计完成数量"),
    ("effective_processing_hours", "有效加工工时（小时）"),
    ("operation_ref", "工序编号"),
    ("batch_ref", "批次编号"),
    ("remaining_quantity", "剩余数量"),
    ("unknown_record_count", "数量未知记录"),
    ("known_effective_processing_hours", "已知加工工时小计（小时）"),
    ("data_quality", "数据完整性"),
    ("completion_basis", "完成依据"),
    ("production_report_count", "逐次报工数"),
    ("unknown_hour_events", "工时未知记录"),
)
RECORD_COLUMNS: Tuple[Tuple[str, str], ...] = (
    ("record_kind_label", "记录类型"),
    ("batch_label", "批次"),
    ("operation_label", "工序"),
    ("event_time", "实际记录时间"),
    ("completed_quantity", "本次完成数量"),
    ("effective_processing_hours", "有效加工工时（小时）"),
    ("machine_label", "实际设备"),
    ("operator_label", "实际人员"),
    ("remark", "备注"),
    ("operation_ref", "工序编号"),
    ("report_no", "报工单号"),
    ("report_ref", "报工编号"),
    ("revision_ref", "当前版本编号"),
    ("actual_start", "实际开工"),
    ("actual_end", "本次实际结束"),
    ("recorded_at", "登记时间"),
    ("recorded_at_time_basis", "登记时间说明"),
    ("recorded_against_plan_ref", "原报工计划编号"),
    ("recorded_against_task_ref", "原报工任务编号"),
    ("machine_ref", "实际设备编号"),
    ("operator_ref", "实际人员编号"),
    ("correction_history", "完整更正记录"),
    ("source", "报工来源"),
    ("local_operator", "记录人"),
    ("declared_operator", "经办人"),
)
RESOURCE_COLUMNS: Tuple[Tuple[str, str], ...] = (
    ("resource_label", "实际资源"),
    ("operations", "涉及工序"),
    ("batches", "涉及批次"),
    ("effective_processing_hours", "有效加工工时（小时）"),
    ("unknown_hour_events", "工时未知记录"),
    ("production_reports", "逐次报工数"),
    ("known_effective_processing_hours", "已知加工工时小计（小时）"),
    ("resource_ref", "资源编号"),
)
QUALITY_COLUMNS: Tuple[Tuple[str, str], ...] = (
    ("batch_label", "批次"),
    ("operation_label", "工序"),
    ("execution_label", "执行情况"),
    ("data_quality", "数据完整性"),
    ("data_gaps_text", "数据缺口"),
    ("operation_ref", "工序编号"),
    ("production_report_count", "逐次报工数"),
    ("unknown_record_count", "数量未知记录"),
    ("records_complete", "报工内容完整"),
)
# 现场分析摘要各项的展示规格（键、中文名、单位），顺序即导出顺序。键与数值由 review_summary.summary() 算出、
# 原样交给接口；专题 XLSX「范围与计算方式」页按这里写“中文名（单位）”，单位为 % 的两个完成率写成百分数。
SUMMARY_FIELDS: Tuple[Tuple[str, str, str], ...] = (
    ("operations", "范围内工序", "道"),
    ("production_reports", "逐次报工数", "条"),
    ("due", "已到期工序", "道"),
    ("confirmed_due", "到期已确认完成工序", "道"),
    ("due_on_time", "到期按时完成工序", "道"),
    ("completion_rate", "到期工序完成率", "%"),
    ("on_time_rate", "到期工序按时完成率", "%"),
    ("median_finish_minutes", "完工偏差中位数", "分钟"),
    ("p90_finish_minutes", "完工偏差第 90 百分位", "分钟"),
    ("finish_sample", "完工偏差样本", "道"),
    ("tolerance_minutes", "完工判定容差", "分钟"),
    ("unclosed_due", "到期未确认完成", "道"),
    ("late_open", "超时未确认完成", "道"),
    ("finish_late", "已确认晚完成", "道"),
    ("unreported", "待报工工序", "道"),
    ("reported_operations", "有报工记录的工序", "道"),
    ("effective_processing_hours", "有效加工工时", "小时"),
    ("known_effective_processing_hours", "已知加工工时小计", "小时"),
    ("unknown_hour_events", "工时未知记录", "条"),
)


@dataclass(frozen=True)
class ReportTopicSpec:
    """现场分析五专题的唯一规格：标题、可见与导出列、允许排序字段及行来源。"""

    title: str
    columns: Tuple[Tuple[str, str], ...]
    sorts: Tuple[str, ...]
    row_source: str


DEFAULT_REPORT_TOPIC = "delivery"

# 严格按工作台导航序排列：delivery, records, machines, people, quality。
REPORT_TOPICS: Mapping[str, ReportTopicSpec] = MappingProxyType(
    {
        "delivery": ReportTopicSpec(
            title="工序完成情况",
            columns=OPERATION_COLUMNS,
            sorts=("batch_label", "planned_end", "finish_deviation_minutes", "effective_processing_hours"),
            row_source="operations",
        ),
        "records": ReportTopicSpec(
            title="报工记录",
            columns=RECORD_COLUMNS,
            sorts=("event_time", "batch_label", "completed_quantity", "effective_processing_hours"),
            row_source="records",
        ),
        "machines": ReportTopicSpec(
            title="设备工时",
            columns=RESOURCE_COLUMNS,
            sorts=("resource_label", "production_reports", "effective_processing_hours"),
            row_source="machines",
        ),
        "people": ReportTopicSpec(
            title="人员工时",
            columns=RESOURCE_COLUMNS,
            sorts=("resource_label", "production_reports", "effective_processing_hours"),
            row_source="people",
        ),
        "quality": ReportTopicSpec(
            title="数据完整性",
            columns=QUALITY_COLUMNS,
            sorts=("batch_label", "production_report_count", "data_quality"),
            row_source="operations",
        ),
    }
)


CATALOG_TITLES: Mapping[str, str] = MappingProxyType(
    {
        "overdue": "超期批次",
        "utilization": "资源负荷",
        "downtime": "停机影响",
    }
)


def export_title(topic: str) -> str:
    spec = REPORT_TOPICS.get(topic)
    return spec.title if spec is not None else CATALOG_TITLES[topic]


def public_columns(topic: str) -> List[Dict[str, str]]:
    return [{"key": key, "label": label} for key, label in REPORT_TOPICS[topic].columns]
