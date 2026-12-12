"""Daily pressure over an explicit local range, reusing calendar interval algebra."""

from fractions import Fraction
from typing import Optional

DEFAULT_PRESSURE_THRESHOLD = 0.9


def pressure_threshold(threshold: float) -> Fraction:
    """Convert an admitted threshold float to an exact rational (e.g. ``0.8`` -> ``Fraction(4, 5)``)."""
    return Fraction(str(threshold))


def pressure_signal(ratio: Optional[Fraction], unknown: bool, threshold: Fraction) -> Optional[bool]:
    """唯一的高负荷判定：可计算的占用比达到关注线为 True；有未测量的潜在工作时为 None；否则为 False。"""
    return True if ratio is not None and ratio >= threshold else None if unknown else False


def pressure_from_index(index, resource, calendar, *, include_days=True):
    """Adapt the common result to the daily-pressure read protocol; each day is the canonical window row."""
    window, days = index.window_with_days(resource, calendar) if include_days else (index.window(resource, calendar), [])
    state = {"complete": "available", "not_applicable": "available", "partial": "partial", "unavailable": "unavailable"}[window["state"]]
    return {"state": state, "days": days,
            "peak_utilization": window["peak_utilization"],
            "reason": window["issues"][0]["code"] if window["issues"] else None,
            "zero_capacity_days": window["zero_capacity_days"], "unknown_days": window["unknown_days"],
            "window_metrics": window}


def pressure_summary(summaries, *, zero_capacity_resources, work_available: bool):
    """资源压力头条：设备、人员两组 ``resource_summary`` 直接相加。

    身份缺口已按资源类型计入各组：任一组高负荷总数未知（身份缺口、班表缺日或占用未读），头条总数也未知，
    不把缺口算成 0；没有占用事实时整条头条不可用。"""
    counts = [summary["high_pressure_count"] for summary in summaries]
    count = sum(counts) if work_available and None not in counts else None
    return {
        "state": "unavailable" if not work_available else "available" if count is not None else "partial",
        "threshold": DEFAULT_PRESSURE_THRESHOLD,
        "count": count,
        "known_count": sum(summary["known_high_pressure_count"] for summary in summaries) if work_available else None,
        "unknown_resources": sum(summary["unknown_day_resource_count"] for summary in summaries),
        "zero_capacity_resources": zero_capacity_resources,
        "resource_count": sum(summary["resource_count"] for summary in summaries) if work_available else None,
        "basis": "same_range_daily_peak_available_occupancy",
    }
