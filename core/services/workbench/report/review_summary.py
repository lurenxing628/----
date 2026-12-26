"""Statistics over one immutable operation cohort; unknown hours stay null."""

from __future__ import annotations

import math
from collections import Counter
from datetime import datetime
from fractions import Fraction
from typing import Sequence

from core.models.hours import public_hours, sum_hours
from core.services.workbench.facts.execution_values import (
    DAY_US,
    HOUR_US,
    LATE_TOLERANCE_US,
    rounded_minutes,
)


def hour_fields(records):
    """Exact reported hours of a set of compact report records: the total only when every record's hours are known."""
    hours = sum_hours(row.effective_processing_hours for row in records)
    return {
        "effective_processing_hours": public_hours(hours.total),
        "known_effective_processing_hours": public_hours(hours.known),
        "unknown_hour_events": hours.unknown,
    }


def _exact_median_us(sorted_values: Sequence[int]) -> Fraction:
    n = len(sorted_values)
    mid = n // 2
    if n % 2 == 1:
        return Fraction(sorted_values[mid], 1)
    return Fraction(sorted_values[mid - 1] + sorted_values[mid], 2)


def _completion_summary(entries):
    due = [entry for entry in entries if entry.operation["due"]]
    complete = [entry for entry in due if entry.operation["complete"]]
    on_time = [
        entry
        for entry in complete
        if entry.finish_deviation_us is not None and entry.finish_deviation_us <= LATE_TOLERANCE_US
    ]
    return {
        "due": len(due),
        "confirmed_due": len(complete),
        "due_on_time": len(on_time),
        "completion_rate": len(complete) / len(due) if due else None,
        "on_time_rate": len(on_time) / len(due) if due else None,
    }


def _deviation_summary(entries):
    deviations = sorted(entry.finish_deviation_us for entry in entries if entry.finish_deviation_us is not None)
    return {
        "median_finish_minutes": rounded_minutes(_exact_median_us(deviations)) if deviations else None,
        "p90_finish_minutes": (
            rounded_minutes(deviations[math.ceil(len(deviations) * 0.9) - 1]) if deviations else None
        ),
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


def _operation_hours(entries, reports):
    hour_operations = {
        entry.operation["operation_ref"] for entry in entries if entry.operation["processing_hours_applicable"]
    }
    return {
        "processing_hours_applicable": None if not entries else bool(hour_operations),
        **hour_fields(report for report in reports if report.operation_ref in hour_operations),
    }


def summary(entries, reports):
    """``entries`` 是筛中的 ``ScopedOperation`` 序列，``reports`` 是这些工序的全部有效报工（紧凑报工记录序列）：
    逐次报工数按它数，工时合计（未知工时、已知小计）只按其中适用有效工时的工序报工算（外协不计有效工时，
    ``processing_hours_apply``）；到期按时率、中位数与 P90 全部基于原始微秒差计算后再舍入。"""
    return {
        "operations": len(entries),
        "production_reports": len(reports),
        **_completion_summary(entries),
        **_deviation_summary(entries),
        "unclosed_due": sum(entry.operation["unclosed"] for entry in entries),
        "late_open": sum(entry.operation["late_open"] for entry in entries),
        "finish_late": sum(entry.operation["finish_late"] for entry in entries),
        "unreported": sum(entry.operation["execution_state"] == "unreported" for entry in entries),
        "reported_operations": sum(entry.operation["production_report_count"] > 0 for entry in entries),
        **_operation_hours(entries, reports),
    }


def insights(entries, reports):
    """图表「记录要点」卡片的整道工序 cohort 摘要（与趋势/偏差图及点击钻取工序明细同源）。"""
    return {
        "finish_late": sum(entry.operation["finish_late"] for entry in entries),
        "unclosed_due": sum(entry.operation["unclosed"] for entry in entries),
        "production_reports": len(reports),
        **_operation_hours(entries, reports),
    }


def insights_from_summary(summary_data):
    """顶层摘要本身已是整道工序 cohort 时直接投影，避免重复遍历。"""
    return {field: summary_data[field] for field in INSIGHT_FIELDS}


def _trend(entries, as_of: datetime):
    cutoff_day = as_of.date().isoformat()
    planned = Counter(entry.operation["planned_end"][:10] for entry in entries if entry.operation["planned_end"])
    actual = Counter(
        entry.operation["confirmed_finish"][:10] for entry in entries if entry.operation["confirmed_finish"]
    )
    planned_count, actual_count, result = 0, 0, []
    for day in sorted(set(planned) | set(actual)):
        planned_count += planned[day]
        actual_count += actual[day]
        result.append({"date": day, "planned": planned_count, "actual": actual_count if day <= cutoff_day else None})
    return result


def charts(entries, as_of: datetime, chart_insights):
    completed = [entry.finish_deviation_us for entry in entries if entry.finish_deviation_us is not None]
    finish = [
        {"label": label, "count": sum(test(value) for value in completed)}
        for label, test in (
            ("提前超过 10 分钟", lambda value: value < -LATE_TOLERANCE_US),
            ("按时（偏差不超过 10 分钟）", lambda value: -LATE_TOLERANCE_US <= value <= LATE_TOLERANCE_US),
            ("晚完工超过 10 分钟", lambda value: value > LATE_TOLERANCE_US),
        )
    ]
    unclosed_elapsed = [
        entry.elapsed_since_planned_us
        for entry in entries
        if entry.operation["unclosed"] and entry.elapsed_since_planned_us is not None
    ]
    aging = [
        {"label": label, "count": sum(test(elapsed) for elapsed in unclosed_elapsed)}
        for label, test in (
            ("到期 10 分钟内", lambda value: value <= LATE_TOLERANCE_US),
            ("超过 10 分钟到 1 小时", lambda value: LATE_TOLERANCE_US < value <= HOUR_US),
            ("超过 1 小时到 1 天", lambda value: HOUR_US < value <= DAY_US),
            ("超过 1 天", lambda value: value > DAY_US),
        )
    ]
    return {"finish": finish, "aging": aging, "trend": _trend(entries, as_of), "insights": chart_insights}
