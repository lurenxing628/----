"""Resource values and units from the same filtered decision projection."""

from typing import Any, List

from core.models.workbench_resource_file import DISPLAY_NAMES
from core.models.workbench_terms import (
    ACTUAL_WORK_STATE_LABELS,
    DECISION_GRAIN_LABELS,
    RESOURCE_STATE_LABELS,
    RESOURCE_VIEW_LABELS,
)
from core.services.workbench.facts.export_cells import boolean_text, local_time_text
from core.services.workbench.facts.table_cells import percent_number

from .decision_export_cells import STATE_LABELS, issue_text

RESOURCE_MEASURES = (
    ("available_hours", "可排总时长（小时）", False),
    ("occupied_hours", "班表内已占时间（小时）", False),
    ("summed_load_hours", "班内工序总工时（小时）", False),
    ("outside_calendar_hours", "非工作时段时长（小时）", False),
    ("overlap_hours", "班内冲突时长（小时）", False),
    ("utilization_ratio", "班表内占用比例（%）", True),
    ("demand_ratio", "工序合计占用比例（%）", True),
    ("peak_utilization", "时段占用比例（%）", True),
    ("span_occupied_hours", "全部已占时间（小时）", False),
    ("span_summed_hours", "工序总工时（小时）", False),
    ("span_overlap_hours", "总冲突时长（小时）", False),
    ("overlap_span_hours", "排程冲突覆盖时长（小时）", False),
)
_COMMON = (
    "资源编码",
    "资源类型",
    "资源名称",
    "资源视角",
    "范围开始",
    "范围结束",
    "资源粒度",
    "高负荷阈值（%）",
    "筛选时段开始",
    "筛选时段结束",
)
_MEASURES = tuple(
    prefix + label for _field, label, _ratio in RESOURCE_MEASURES for prefix in ("对比基准", "所选", "变化")
)
_WINDOW_MEASURES = tuple(
    prefix + ("单日最高占用率（%）" if field == "peak_utilization" else label)
    for field, label, _ratio in RESOURCE_MEASURES
    for prefix in ("对比基准", "所选", "变化")
)
_STATE = (
    "对比基准覆盖状态",
    "所选覆盖状态",
    "对比基准高负荷",
    "所选高负荷",
    "对比基准非工作时段报工",
    "所选非工作时段报工",
    "对比基准排在非工作时段",
    "所选排在非工作时段",
    "对比基准存在冲突",
    "所选存在冲突",
    "对比基准班表待确认天数",
    "所选班表待确认天数",
    "对比基准零容量天数",
    "所选零容量天数",
    "对比基准安排段数",
    "所选安排段数",
    "对比基准安排工序数",
    "所选安排工序数",
    "对比基准已知可排时长（小时）",
    "所选已知可排时长（小时）",
    "对比基准已知班内占用（小时）",
    "所选已知班内占用（小时）",
    "对比基准已知班内工序总工时（小时）",
    "所选已知班内工序总工时（小时）",
    "对比基准缺项",
    "所选缺项",
    "对比基准高负荷时段数",
    "所选高负荷时段数",
    "对比基准需求超载时段数",
    "所选需求超载时段数",
    "对比基准班表完整状态",
    "所选班表完整状态",
    "对比基准现场报工状态",
    "所选现场报工状态",
    "非工作时段计算方式",
    "冲突计算方式",
)
_COVERAGE = (
    "正式归档工序数",
    "所选覆盖正式工序数",
    "所选完整覆盖正式范围",
    "所选缺失正式工序数",
    "所选其他未安排工序数",
    "所选缺料未安排工序数",
)
RESOURCE_HEADERS = (
    _COMMON
    + _WINDOW_MEASURES
    + _STATE
    + _COVERAGE
    + (
        "筛选时段峰占用比例（%）",
        "筛选时段单日最高占用率（%）",
        "筛选时段高负荷数",
        "筛选时段需求超载数",
        "筛选时段班表内冲突数",
        "筛选时段高负荷区间",
    )
)
RESOURCE_DAY_HEADERS = (
    _COMMON
    + ("日期", "时段开始", "时段结束")
    + _MEASURES
    + _STATE
    + (
        "对比基准单日最高占用率（%）",
        "所选单日最高占用率（%）",
        "对比基准冲突段数",
        "所选冲突段数",
        "对比基准冲突工序数",
        "所选冲突工序数",
    )
)
RESOURCE_CONFLICT_HEADERS = _COMMON + (
    "日期",
    "比较侧",
    "冲突开始",
    "冲突结束",
    "批次号",
    "工序名称",
)
COVERAGE_OPERATION_HEADERS = (
    "比较侧",
    "分类",
    "批次号",
    "工序号",
    "工序名称",
    "分件编号",
)
_COVERAGE_KINDS = (
    ("missing_formal_operation_refs", "缺失正式"),
    ("unplanned_operation_refs", "其他未安排"),
    ("deferred_operation_refs", "缺料未安排"),
)


def _scope(data, resource):
    """``data`` is one ``resource_export_document``."""
    scope = data["scope"]
    filters = data["filters"]
    period = data["filter_scope"]
    codes = data["resource_codes"]
    return [
        codes.get(resource["ref"]),
        DISPLAY_NAMES[resource["kind"]],
        resource["label"],
        RESOURCE_VIEW_LABELS[scope["resource_view"]],
        local_time_text(scope["range_start"]),
        local_time_text(scope["range_end"]),
        DECISION_GRAIN_LABELS[filters["grain"]],
        percent_number(filters["pressure_threshold"]),
        local_time_text(period["start"]),
        local_time_text(period["end"]),
    ]


def _measure_values(before, after, deltas):
    values = []
    for field, _label, ratio in RESOURCE_MEASURES:
        for value in (before[field], after[field], deltas[field]):
            values.append(percent_number(value) if ratio and value is not None else value)
    return values


def _state_values(before, after):
    values: List[Any] = [RESOURCE_STATE_LABELS[side["state"]] for side in (before, after)]
    for field in ("high_pressure", "off_shift_actual_work", "zero_capacity_reservation", "conflict"):
        values.extend(boolean_text(side[field]) for side in (before, after))
    for field in (
        "unknown_days",
        "zero_capacity_days",
        "task_count",
        "operation_count",
        "known_available_hours",
        "known_occupied_hours",
        "known_summed_load_hours",
    ):
        values.extend(side[field] for side in (before, after))
    values += [issue_text(side["issues"]) for side in (before, after)]
    for field in ("high_pressure_period_count", "demand_overload_period_count"):
        values.extend(side[field] for side in (before, after))
    values += [STATE_LABELS[side["calendar_state"]] for side in (before, after)]
    values += [ACTUAL_WORK_STATE_LABELS[side["actual_work_state"]] for side in (before, after)]
    return values + [
        "安排与非工作时段的交集（含计划保留与已保存班外报工）",
        "归档可排时段内超出资源同时看机上限的计划工序冲突（不含纯历史并行）",
    ]


def resource_rows(documents):
    for data in documents:
        coverage = data["coverage"]
        # 受理时没有正式版本：正式范围的三个数留空，完整覆盖写“不适用”（页面写“排产时尚无正式计划。”）。
        formal = (
            [None, None, "不适用", None]
            if coverage["formal_state"] == "absent"
            else [
                coverage["formal_operation_count"],
                coverage["covered_formal_operation_count"],
                boolean_text(coverage["formal_coverage_complete"]),
                coverage["missing_formal_operation_count"],
            ]
        )
        suffix = formal + [coverage["unplanned_operation_count"], coverage["deferred_operation_count"]]
        for row in data["items"]:
            resource = {"ref": row["resource_ref"], "kind": row["resource_kind"], "label": row["label"]}
            before, after = row["before"], row["after"]
            filtered = row["filter_summary"]
            peaks = [
                percent_number(filtered[field]) if filtered[field] is not None else None
                for field in ("period_peak_utilization", "daily_peak_utilization")
            ]
            counts = [
                filtered[field]
                for field in ("high_pressure_period_count", "demand_overload_period_count", "conflict_period_count")
            ]
            high_periods = (
                "；".join(
                    f"{local_time_text(period['start'])} / {local_time_text(period['end'])}"
                    for period in filtered["high_pressure_periods"]
                )
                or None
            )
            yield (
                _scope(data, resource)
                + _measure_values(before, after, row["deltas"])
                + _state_values(before, after)
                + suffix
                + peaks
                + counts
                + [high_periods]
            )


def _coverage_sides(baseline):
    return (("before", "对比基准"), ("after", "所选")) if baseline["state"] == "available" else (("after", "所选"),)


def coverage_operation_refs(source):
    """Both sides' saved coverage identities and the set of operation refs whose labels must be materialized."""
    coverage = {
        "before": source.resources.coverage_operation_refs("reference"),
        "after": source.resources.coverage_operation_refs(source.selected_ref),
    }
    wanted_refs = {
        ref
        for side, _ in _coverage_sides(source.baseline)
        for field, _ in _COVERAGE_KINDS
        for ref in coverage[side][field]
    }
    return coverage, wanted_refs


def coverage_operation_rows(source, coverage, labels_by_ref):
    """Keep every saved coverage operation with readable business identity in its own Excel row."""
    baseline = source.baseline
    for side, side_label in _coverage_sides(baseline):
        for field, category in _COVERAGE_KINDS:
            for ref in coverage[side][field]:
                labels = labels_by_ref[ref]
                yield [
                    side_label,
                    category,
                    labels["batch_label"],
                    labels["sequence"],
                    labels["process_label"],
                    labels["piece_id"],
                ]


def resource_day_rows(data):
    common = _scope(data, data["resource"])
    for row in data["items"]:
        before, after = row["before"], row["after"]
        operations = [
            len({ref for conflict in side["conflicts"] for ref in conflict["operation_refs"]})
            if side["conflict"] is not None
            else None
            for side in (before, after)
        ]
        counts = [len(side["conflicts"]) if side["conflict"] is not None else None for side in (before, after)]
        daily_peaks = [
            percent_number(side["daily_peak_utilization"]) if side["daily_peak_utilization"] is not None else None
            for side in (before, after)
        ]
        yield (
            common
            + [row["date"], local_time_text(row["start"]), local_time_text(row["end"])]
            + _measure_values(before, after, row["deltas"])
            + _state_values(before, after)
            + daily_peaks
            + counts
            + operations
        )


def resource_conflict_rows(data):
    """Each conflict membership retains its paired operation with readable batch and process identity."""
    common = _scope(data, data["resource"])
    for row in data["items"]:
        for side, side_label in (("before", "对比基准"), ("after", "所选")):
            tasks = {task["row_ref"]: task for task in row[side]["tasks"]}
            for conflict in row[side]["conflicts"]:
                for row_ref in conflict["row_refs"]:
                    task = tasks[row_ref]
                    yield common + [
                        row["date"],
                        side_label,
                        local_time_text(conflict["start"]),
                        local_time_text(conflict["end"]),
                        task["batch_label"],
                        task["process_label"],
                    ]
