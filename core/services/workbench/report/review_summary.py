"""Statistics over one immutable operation cohort; unknown hours stay null."""

from __future__ import annotations

import math
from collections import Counter
from datetime import datetime
from statistics import median

from core.models.hours import public_hours, sum_hours


def hour_fields(records):
    """Exact reported hours of a set of compact report records: the total only when every record's hours are known."""
    hours = sum_hours(row.effective_processing_hours for row in records)
    return {
        "effective_processing_hours": public_hours(hours.total),
        "known_effective_processing_hours": public_hours(hours.known),
        "unknown_hour_events": hours.unknown,
    }


def _completion_summary(operations):
    due = [row for row in operations if row["due"]]
    complete = [row for row in due if row["complete"]]
    on_time = [
        row for row in complete if row["finish_deviation_minutes"] is not None and row["finish_deviation_minutes"] <= 10
    ]
    return {
        "due": len(due),
        "confirmed_due": len(complete),
        "due_on_time": len(on_time),
        "completion_rate": len(complete) / len(due) if due else None,
        "on_time_rate": len(on_time) / len(due) if due else None,
    }


def _deviation_summary(operations):
    deviations = sorted(
        row["finish_deviation_minutes"] for row in operations if row["finish_deviation_minutes"] is not None
    )
    return {
        "median_finish_minutes": median(deviations) if deviations else None,
        "p90_finish_minutes": deviations[max(0, math.ceil(len(deviations) * 0.9) - 1)] if deviations else None,
        "finish_sample": len(deviations),
        "tolerance_minutes": 10,
    }


INSIGHT_FIELDS = (
    "finish_late",
    "unclosed_due",
    "production_reports",
    "processing_hours_applicable",
    "effective_processing_hours",
    "known_effective_processing_hours",
    "unknown_hour_events",
)


def _operation_hours(operations, reports):
    hour_operations = {row["operation_ref"] for row in operations if row["processing_hours_applicable"]}
    return {
        "processing_hours_applicable": None if not operations else bool(hour_operations),
        **hour_fields(report for report in reports if report.operation_ref in hour_operations),
    }


def summary(operations, reports):
    """``reports`` 是这些工序的全部有效报工（紧凑报工记录序列）：逐次报工数按它数，
    工时合计（未知工时、已知小计）只按其中适用有效工时的工序报工算（外协不计有效工时，``processing_hours_apply``）。
    资源分组行排除外协、可见页只是一段，都不能代替它。"""
    return {
        "operations": len(operations),
        "production_reports": len(reports),
        **_completion_summary(operations),
        **_deviation_summary(operations),
        "unclosed_due": sum(row["unclosed"] for row in operations),
        "late_open": sum(row["late_open"] for row in operations),
        "finish_late": sum(row["finish_late"] for row in operations),
        "unreported": sum(row["execution_state"] == "unreported" for row in operations),
        "reported_operations": sum(row["production_report_count"] > 0 for row in operations),
        **_operation_hours(operations, reports),
    }


def insights(operations, reports):
    """图表「记录要点」卡片的整道工序 cohort 摘要（与趋势/偏差图及点击钻取工序明细同源）。"""
    return {
        "finish_late": sum(row["finish_late"] for row in operations),
        "unclosed_due": sum(row["unclosed"] for row in operations),
        "production_reports": len(reports),
        **_operation_hours(operations, reports),
    }


def insights_from_summary(summary_data):
    """顶层摘要本身已是整道工序 cohort 时直接投影，避免重复遍历。"""
    return {field: summary_data[field] for field in INSIGHT_FIELDS}


def _trend(operations, as_of: datetime):
    cutoff_day = as_of.date().isoformat()
    planned = Counter(row["planned_end"][:10] for row in operations if row["planned_end"])
    actual = Counter(row["confirmed_finish"][:10] for row in operations if row["confirmed_finish"])
    planned_count, actual_count, result = 0, 0, []
    for day in sorted(set(planned) | set(actual)):
        planned_count += planned[day]
        actual_count += actual[day]
        result.append({"date": day, "planned": planned_count, "actual": actual_count if day <= cutoff_day else None})
    return result


def charts(operations, as_of: datetime, chart_insights):
    completed = [row for row in operations if row["finish_deviation_minutes"] is not None]
    finish = [
        {"label": label, "count": sum(test(row["finish_deviation_minutes"]) for row in completed)}
        for label, test in (
            ("提前超过 10 分钟", lambda value: value < -10),
            ("按时（偏差不超过 10 分钟）", lambda value: -10 <= value <= 10),
            ("晚完成超过 10 分钟", lambda value: value > 10),
        )
    ]
    unclosed_elapsed = [row["elapsed_since_planned_minutes"] for row in operations if row["unclosed"]]
    aging = [
        {"label": label, "count": sum(test(elapsed) for elapsed in unclosed_elapsed)}
        for label, test in (
            ("到期 10 分钟内", lambda value: value <= 10),
            ("超过 10 分钟到 1 小时", lambda value: 10 < value <= 60),
            ("超过 1 小时到 1 天", lambda value: 60 < value <= 1440),
            ("超过 1 天", lambda value: value > 1440),
        )
    ]
    return {"finish": finish, "aging": aging, "trend": _trend(operations, as_of), "insights": chart_insights}
