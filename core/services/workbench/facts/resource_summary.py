"""Whole-cohort totals from the shared resource windows, without a second clock.

Every hour measure of a window row is carried as exact integer microseconds (``us_key(field)``) beside the hours it
publishes; totals, differences and ratios read the microseconds and convert once.
"""

from fractions import Fraction
from math import sqrt
from typing import Any, Dict, List, Optional

from core.models.duration import us_to_hours

HOUR_FIELDS = (
    "available_hours",
    "occupied_hours",
    "summed_load_hours",
    "outside_calendar_hours",
    "overlap_hours",
    "span_occupied_hours",
    "span_summed_hours",
    "span_overlap_hours",
    "overlap_span_hours",
)


def us_key(field: str) -> str:
    """The exact microsecond twin of an ``*_hours`` field (``occupied_hours`` -> ``occupied_us``)."""
    return field[: -len("hours")] + "us"


def put_hours(result: Dict[str, Any], field: str, value_us: Optional[int]) -> None:
    """Publish one hour measure: exact microseconds as ``us_key(field)`` beside hours as ``field``."""
    result[field] = None if value_us is None else us_to_hours(value_us)
    result[us_key(field)] = value_us


FLAG_FIELDS = {
    "high_pressure_count": "high_pressure",
    "off_shift_actual_work_count": "off_shift_actual_work",
    "zero_capacity_reservation_count": "zero_capacity_reservation",
    "conflict_resource_count": "conflict",
}


def resource_metric_known(row: Dict[str, Any], field: str) -> bool:
    """Whether one resource's window row holds the fact the resource metric ``field`` reads."""
    if field in FLAG_FIELDS:
        return row[FLAG_FIELDS[field]] is not None
    if field == "unknown_day_resource_count":
        return True
    if field == "used_resource_count":
        return row["operation_count"] is not None
    if field == "utilization_ratio":
        return row["available_hours"] is not None and row["occupied_hours"] is not None
    if field == "balance_cv":
        return row["available_hours"] is not None and (row["available_hours"] == 0 or row["occupied_hours"] is not None)
    return row[field] is not None


def _issues(items):
    result, seen = [], set()
    for item in items:
        value = {"code": item["code"], "message": item["message"]}
        if item.get("field") is not None:
            value["field"] = item["field"]
        key = (value["code"], value["message"], value.get("field"))
        if key not in seen:
            result.append(value)
            seen.add(key)
    return result


def _sum_us(values, *, empty=False) -> Optional[int]:
    """A group's hour total adds its rows' microseconds as integers: equal workloads stay equal however they are
    split, and the occupancy and demand ratios divide these same totals via ``Fraction``."""
    known = [value for value in values if value is not None]
    return sum(known) if known or empty else None


def _count(values):
    known = sum(value is True for value in values)
    return (None if None in values else known), known


def _known(row, field, work_available=True):
    """One row's known-day subtotal of ``field`` (an hour field's microseconds, or ``task_count``,
    ``operation_count``, ``peak_utilization``)."""
    if field != "available_hours" and (not work_available or not row["work_available"]):
        return None
    return row[us_key("known_" + field)] if field in HOUR_FIELDS else row["known_" + field]


def _full_window_pairs(rows):
    """Balance compares complete resource windows, including their idle capacity."""
    return [
        row
        for row in rows
        if row["work_available"] and row["available_hours"] is not None and row["occupied_hours"] is not None
    ]


def _known_day_totals_us(rows, field):
    """Ratio subtotals share the known calendar days; incomplete work stays excluded."""
    values = [(_known(row, field), _known(row, "available_hours")) for row in rows if row["work_available"]]
    pairs = [
        (numerator, denominator)
        for numerator, denominator in values
        if numerator is not None and denominator is not None
    ]
    return _sum_us([numerator for numerator, _ in pairs]), _sum_us([denominator for _, denominator in pairs])


def _ratio(numerator_us: Optional[int], denominator_us: Optional[int]) -> Optional[float]:
    return (
        float(Fraction(numerator_us, denominator_us))
        if numerator_us is not None and denominator_us is not None and denominator_us > 0
        else None
    )


def _balance(rows):
    """Capacity-weighted CV of the positive-capacity resources' occupancy ratios, exact until the final root.

    With each resource's restored integer capacity ``c`` and occupancy ``o`` (``C = Σc``, ``O = Σo``), the weighted
    variance over the squared mean ``O / C`` is ``CV² = C × Σ(o² / c) / O² − 1``. ``Fraction`` keeps that exact, so
    scaling every resource's work alike keeps the same CV instead of a rounding tail."""
    positive = [(row["available_us"], row["occupied_us"]) for row in rows if row["available_us"] > 0]
    capacity = sum(c for c, _ in positive)
    occupied = sum(o for _, o in positive)
    if not capacity:
        return None, "no_positive_capacity"
    if not occupied:
        return None, "no_occupied_resources"
    return sqrt(capacity * sum(Fraction(o * o, c) for c, o in positive) / occupied**2 - 1), None


def _balance_fields(rows, identity_unknown, work_available):
    pairs = _full_window_pairs(rows if work_available else [])
    known, reason = _balance(pairs)
    complete = (
        work_available
        and not identity_unknown
        and all(
            row["available_hours"] is not None
            and (row["available_hours"] == 0 or row["work_available"] and row["occupied_hours"] is not None)
            for row in rows
        )
    )
    if not complete:
        state = "partial" if pairs else "unavailable"
        value = None
        reason_value = {
            "code": "resource_balance_incomplete",
            "message": "部分资源的完整容量或占用缺项，均衡度显示覆盖不足。",
        }
    else:
        state, value = ("complete", known) if known is not None else ("not_applicable", None)
        reasons = {
            "no_positive_capacity": "共同资源集合在此时间范围没有正容量，均衡度不适用。",
            "no_occupied_resources": "共同时间范围内没有资源占用，均衡度不适用。",
        }
        reason_value = {"code": reason, "message": reasons[reason]} if reason else None
    return {"balance_cv": value, "known_balance_cv": known, "balance_state": state, "balance_reason": reason_value}


def resource_summary(windows, *, kind, identity_issues=(), work_available=True):
    """Sum complete facts and known lower bounds independently over ``kind``'s resources of a fixed cohort."""
    rows = [row for row in windows if row["resource_kind"] == kind]
    identity = [item for item in identity_issues if item["kind"] == kind]
    workload_unknown = not work_available or bool(identity) or any(not row["work_available"] for row in rows)
    result: Dict[str, Any] = {
        "resource_count": len(rows),
        "known_capacity_count": sum(row["available_hours"] is not None for row in rows),
        "unknown_capacity_count": sum(row["available_hours"] is None for row in rows),
        "unknown_workload_count": len(identity),
        "unknown_workload_resource_count": len(rows)
        if identity or not work_available
        else sum(not row["work_available"] for row in rows),
    }
    totals_us: Dict[str, Optional[int]] = {}
    for field in HOUR_FIELDS:
        values = [row[us_key(field)] for row in rows]
        total_us = None if (field != "available_hours" and workload_unknown) or None in values else sum(values)
        totals_us[field] = total_us
        put_hours(result, field, total_us)
        put_hours(
            result,
            "known_" + field,
            _sum_us(
                [_known(row, field, work_available) for row in rows],
                empty=not rows and (field == "available_hours" or work_available and not identity),
            ),
        )
    for field in ("task_count", "operation_count"):
        values = [row[field] for row in rows]
        result[field] = None if workload_unknown or None in values else sum(values)
        known_counts = [value for value in (_known(row, field, work_available) for row in rows) if value is not None]
        result["known_" + field] = (
            sum(known_counts) if known_counts or not rows and work_available and not identity else None
        )
    used = [
        None if row["operation_count"] is None or not row["work_available"] else row["operation_count"] > 0
        for row in rows
    ]
    result["used_resource_count"], _ = _count(used)
    if identity or not work_available:
        result["used_resource_count"] = None
    result["known_used_resource_count"] = (
        sum((_known(row, "operation_count") or 0) > 0 for row in rows) if work_available else None
    )
    for field, flag in FLAG_FIELDS.items():
        result[field], result["known_" + field] = _count([row[flag] for row in rows])
        if identity or not work_available:
            result[field] = None
        if not work_available:
            result["known_" + field] = None
    unknown_day_count = sum(row["unknown_days"] > 0 for row in rows)
    result["unknown_day_resource_count"] = result["known_unknown_day_resource_count"] = unknown_day_count
    peak_rows = [row for row in rows if row["available_hours"] != 0]
    peaks = [row["peak_utilization"] for row in peak_rows]
    known_peaks = [_known(row, "peak_utilization", work_available) for row in rows]
    peak_unknown = any(row["available_hours"] is None or not row["work_available"] for row in peak_rows)
    result["peak_utilization"] = (
        None if identity or not work_available or peak_unknown or None in peaks or not peaks else max(peaks)
    )
    result["known_peak_utilization"] = max((value for value in known_peaks if value is not None), default=None)
    numerator_us, denominator_us = totals_us["occupied_hours"], totals_us["available_hours"]
    known_numerator_us, known_denominator_us = _known_day_totals_us(rows if work_available else [], "occupied_hours")
    known_load_us, known_load_capacity_us = _known_day_totals_us(rows if work_available else [], "summed_load_hours")
    put_hours(result, "numerator_hours", numerator_us)
    put_hours(result, "denominator_hours", denominator_us)
    put_hours(result, "known_numerator_hours", known_numerator_us)
    put_hours(result, "known_denominator_hours", known_denominator_us)
    result.update(
        utilization_ratio=_ratio(numerator_us, denominator_us),
        demand_ratio=_ratio(totals_us["summed_load_hours"], denominator_us),
        known_utilization_ratio=_ratio(known_numerator_us, known_denominator_us),
        known_demand_ratio=_ratio(known_load_us, known_load_capacity_us),
    )
    result.update(_balance_fields(rows, bool(identity), work_available))
    unknown = (
        workload_unknown
        or result["unknown_capacity_count"] > 0
        or any(row["state"] in ("partial", "unavailable") for row in rows)
    )
    known = any(result["known_" + field] is not None for field in HOUR_FIELDS)
    result["state"] = (
        ("unavailable" if identity or not work_available else "not_applicable")
        if not rows
        else ("complete" if not unknown else "partial" if known else "unavailable")
    )
    result["issues"] = _issues([item for row in rows for item in row["issues"]] + identity)
    return result


def _contribution(field, old, new):
    """One resource's own share of the change of its kind's ``field`` total between two sides' windows, counted as
    ``resource_summary`` counts that total; None for the occupancy ratio of a resource without capacity on a side."""
    if field in HOUR_FIELDS:
        return new[us_key(field)] - old[us_key(field)]
    if field in FLAG_FIELDS:
        return int(new[FLAG_FIELDS[field]]) - int(old[FLAG_FIELDS[field]])
    if field == "used_resource_count":
        return int(new["operation_count"] > 0) - int(old["operation_count"] > 0)
    # The one remaining resource metric, utilization_ratio.
    old_cap_us, new_cap_us = old["available_us"], new["available_us"]
    if old_cap_us > 0 and new_cap_us > 0:
        return Fraction(new["occupied_us"], new_cap_us) - Fraction(old["occupied_us"], old_cap_us)
    return None


def supporting_resource_refs(resources, before_window, after_window, definition, delta) -> List[str]:
    """Up to three resources, in the order of ``resources`` (the comparison's common catalog), whose own change moves
    ``definition``'s resource total the way its comparable, non-zero ``delta`` went; ``before_window(ref)`` and
    ``after_window(ref)`` return each side's window row for one resource ref and are called only for comparable,
    non-zero per-resource differences. A comparable difference already means every resource of the kind has both
    sides' facts: ``resource_summary`` leaves a total unknown when any row lacks it. Both sides measure each resource
    on its one archived calendar, so the unknown-day count never differs. The capacity-weighted balance has no
    per-resource share, so it names none."""
    if delta["state"] != "comparable" or delta["value"] == 0:
        return []
    kind, field = definition["key"].split("_", 1)
    if field == "balance_cv":
        return []
    positive = delta["value"] > 0
    result = []
    for resource in resources:
        if resource["kind"] != kind:
            continue
        ref = resource["ref"]
        diff = _contribution(field, before_window(ref), after_window(ref))
        if diff is not None and (diff > 0 if positive else diff < 0):
            result.append(ref)
            if len(result) == 3:
                break
    return result
