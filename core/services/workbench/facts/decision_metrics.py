"""One metric catalog and coverage-aware values for the run decision overview."""

from fractions import Fraction
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Tuple

from core.models.duration import us_to_hours
from core.models.workbench_changeover import CHANGEOVER_METRIC_VERSION
from core.models.workbench_run_baseline import baseline_reason
from core.shared.local_datetime import datetime_to_us

from .delivery_projection import known_delivery_batch_refs
from .preflight_dependencies import material_deferred_ids
from .preparation_projection import (
    PREPARATION_METRIC_VERSION,
    PREPARATION_METRICS,
    preparation_delta,
    public_preparation_delta,
)
from .resource_projection import RESOURCE_METRIC_VERSION

METRIC_VERSION = PREPARATION_METRIC_VERSION
OPERATOR_UTIL_METRIC_VERSION = "decision-operator-util-v1"
COVERAGE_MEMBER_FIELDS = (
    "covered_batch_refs",
    "covered_operation_refs",
    "covered_resource_refs",
    "closed_out_batch_refs",
)

# The saved resource statistics use the optimizer's schedule span. Calendar-window
# capacity statistics belong to the resource-impact stage and have their own scope.
_CATALOG = (
    ("expected_operation_count", "应排工序", "completeness", "工序", 0, "neutral", "full_admission", "admission", True),
    (
        "scheduled_operation_count",
        "已排工序",
        "completeness",
        "工序",
        0,
        "higher",
        "full_admission",
        "candidate_tasks",
        True,
    ),
    (
        "unplanned_operation_count",
        "其他未安排工序",
        "completeness",
        "工序",
        0,
        "lower",
        "full_admission",
        "candidate_tasks",
        True,
    ),
    (
        "deferred_operation_count",
        "缺料未安排工序",
        "completeness",
        "工序",
        0,
        "neutral",
        "full_admission",
        "admission",
        True,
    ),
    ("overdue_count", "超期批次", "delivery", "批次", 0, "lower", "full_admission", "archived_delivery", True),
    ("total_tardiness_hours", "总拖期", "delivery", "小时", 2, "lower", "full_admission", "archived_delivery", True),
    ("makespan_hours", "安排总时长", "time", "小时", 2, "lower", "full_candidate", "saved_algorithm", True),
    (
        "weighted_tardiness_hours",
        "算法加权拖期",
        "time",
        "小时",
        2,
        "lower",
        "saved_algorithm_batches",
        "saved_algorithm",
        False,
    ),
    ("elapsed_seconds", "计算用时", "time", "秒", 2, "neutral", "candidate_search", "saved_algorithm", True),
    ("changeover_count", "算法工种切换", "preparation", "次", 0, "lower", "full_candidate", "saved_algorithm", False),
    (
        "machine_used_count",
        "算法使用设备",
        "resources",
        "台",
        0,
        "neutral",
        "saved_schedule_resources",
        "saved_algorithm",
        False,
    ),
    (
        "operator_used_count",
        "算法使用人员",
        "resources",
        "人",
        0,
        "neutral",
        "saved_schedule_resources",
        "saved_algorithm",
        False,
    ),
    (
        "machine_busy_hours_total",
        "算法设备占用",
        "resources",
        "小时",
        2,
        "neutral",
        "saved_schedule_resources",
        "saved_algorithm",
        False,
    ),
    (
        "operator_busy_hours_total",
        "算法人员占用",
        "resources",
        "小时",
        2,
        "neutral",
        "saved_schedule_resources",
        "saved_algorithm",
        False,
    ),
    (
        "machine_util_avg",
        "算法设备占用率",
        "resources",
        "%",
        1,
        "neutral",
        "saved_schedule_resources",
        "saved_algorithm",
        False,
    ),
    (
        "operator_util_avg",
        "算法人员占用率",
        "resources",
        "%",
        1,
        "neutral",
        "saved_schedule_resources",
        "saved_algorithm",
        False,
    ),
    (
        "changed_operation_count",
        "调整工序",
        "stability",
        "工序",
        0,
        "lower",
        "full_admission",
        "candidate_comparison",
        True,
    ),
    (
        "machine_change_count",
        "换设备工序",
        "stability",
        "工序",
        0,
        "lower",
        "full_admission",
        "candidate_comparison",
        True,
    ),
)
RESOURCE_METRICS = (
    ("available_hours", "可排总时长", "小时", 2, "neutral", False),
    ("occupied_hours", "班内已占", "小时", 2, "neutral", False),
    ("summed_load_hours", "班内工序区间累加", "小时", 2, "neutral", False),
    ("outside_calendar_hours", "非工作时段时长", "小时", 2, "neutral", False),
    ("overlap_hours", "班内排程冲突", "小时", 2, "lower", False),
    ("utilization_ratio", "占用比例", "%", 1, "neutral", False),
    ("high_pressure_count", "高负荷资源", "项", 0, "lower", True),
    ("off_shift_actual_work_count", "非工作时段报工", "项", 0, "neutral", False),
    ("zero_capacity_reservation_count", "排在非工作时段", "项", 0, "lower", False),
    ("conflict_resource_count", "班表内安排冲突", "项", 0, "lower", False),
    ("unknown_day_resource_count", "班表未知资源", "项", 0, "lower", False),
    ("balance_cv", "占用分布差异", "比值", 3, "lower", False),
    ("used_resource_count", "范围内使用资源", "项", 0, "neutral", False),
)


def _build_metric_definitions() -> Tuple[Dict[str, Any], ...]:
    names = ("key", "label", "group", "unit", "precision", "improvement", "scope", "source", "common")
    resources = [
        (
            kind + "_" + key,
            "高负荷" + prefix if key == "high_pressure_count" else prefix + label,
            "resources",
            count_unit if unit == "项" else unit,
            precision,
            improvement,
            "fixed_resource_window",
            "archived_resource_calendar",
            common,
        )
        for kind, prefix, count_unit in (("machine", "设备", "台"), ("operator", "人员", "人"))
        for key, label, unit, precision, improvement, common in RESOURCE_METRICS
    ]
    preparation = [
        (key, label, "preparation", "小时", 3, "neutral", "full_admission", "runtime_operation_effort", common)
        for key, label, _field, _group, common in PREPARATION_METRICS
    ]
    events = (
        (
            "type_changeover_count",
            "工种切换次数",
            "preparation",
            "次",
            0,
            "lower",
            "fixed_changeover_window",
            "archived_changeover_events",
            True,
        ),
        (
            "changed_machine_count",
            "有切换设备数",
            "preparation",
            "台",
            0,
            "lower",
            "fixed_changeover_window",
            "archived_changeover_events",
            False,
        ),
    )
    return tuple(
        {
            **dict(zip(names, row)),
            "metric_version": (
                RESOURCE_METRIC_VERSION
                if row[7] == "archived_resource_calendar"
                else CHANGEOVER_METRIC_VERSION
                if row[7] == "archived_changeover_events"
                else OPERATOR_UTIL_METRIC_VERSION
                if row[0] == "operator_util_avg"
                else METRIC_VERSION
            ),
        }
        for row in _CATALOG + tuple(resources) + tuple(preparation) + events
    )


_METRIC_DEFINITIONS = _build_metric_definitions()
READONLY_METRIC_DEFINITIONS: Tuple[Mapping[str, Any], ...] = tuple(MappingProxyType(row) for row in _METRIC_DEFINITIONS)
METRIC_DEFINITIONS_BY_KEY: Mapping[str, Mapping[str, Any]] = MappingProxyType(
    {row["key"]: row for row in READONLY_METRIC_DEFINITIONS}
)


def metric_definitions() -> List[Dict[str, Any]]:
    return [dict(row) for row in _METRIC_DEFINITIONS]


def metric_value(
    value,
    *,
    total=1,
    unknown=0,
    subtotal=None,
    state=None,
    scope="full_admission",
    reason=None,
    covered_refs=None,
    metric_version=METRIC_VERSION,
    member_unit: str,
):
    result = {
        "value": value,
        "state": state or ("partial" if unknown and total > unknown else "unavailable" if unknown else "complete"),
        "known_subtotal": value if subtotal is None else subtotal,
        "known_count": total - unknown,
        "unknown_count": unknown,
        "total_count": total,
        "scope": scope,
        "metric_version": metric_version,
        "member_unit": member_unit,
        "reason": reason,
    }
    if covered_refs is not None:
        result["covered_batch_refs"] = sorted(covered_refs)
    return result


def admission_operation_refs(facts, settings):
    """Every captured operation of the admitted batches."""
    selected = set(settings["batch_refs"])
    return {ref for ref in facts.operations if facts.operation_batch_ref(ref) in selected}


def admission_deferred_refs(facts, settings, refs, disposition: Dict[str, Dict[str, Any]]):
    """The admitted operations ``refs`` left pending for material under their dispositions."""
    deferred_ids = material_deferred_ids(disposition.values(), settings)
    return {ref for ref in refs if facts.operations[ref] in deferred_ids}


def closed_out_delivery_batch_refs(items) -> List[str]:
    return sorted(row["batch_ref"] for row in items if row["delivery_source"] == "closed_out_actual")


def delivery_coverage(summary, items):
    """``summary`` is ``items``' delivery summary, a group of the request that projected them
    (``DeliveryRequest.summary``)."""
    coverage = {
        **summary,
        "state": "complete" if summary["incomplete_batch_count"] == 0 else "partial",
        "delivery_state": summary["state"],
    }
    return coverage, delivery_metric_values(
        summary,
        covered_refs=known_delivery_batch_refs(items),
        closed_out_refs=closed_out_delivery_batch_refs(items),
    )


def delivery_summary_from_coverage(coverage: Mapping[str, Any]) -> Dict[str, Any]:
    """Restore ``delivery_summary``'s public fields from archived ``coverage['delivery']``."""
    return {
        **{key: value for key, value in coverage.items() if key not in ("state", "delivery_state")},
        "state": coverage["delivery_state"],
    }


def delivery_metric_values(summary, covered_refs=None, closed_out_refs=None):
    unknown = summary["unknown_due_count"]
    reason = (
        {
            "code": "delivery_evidence_incomplete",
            "message": "部分批次的工序安排或交期资料缺失，已列出资料齐全批次的结果。",
        }
        if unknown
        else None
    )
    result = {}
    for key, subtotal in (
        ("overdue_count", summary["known_overdue_count"]),
        ("total_tardiness_hours", summary["known_tardiness_hours"]),
    ):
        result[key] = metric_value(
            summary[key],
            total=summary["due_evaluation_count"],
            unknown=unknown,
            subtotal=subtotal,
            state=summary["state"],
            reason=reason,
            covered_refs=covered_refs,
            member_unit="batch",
        )
        if key == "total_tardiness_hours":
            result[key]["value_us"] = summary["total_tardiness_us"]
        result[key].update(
            {
                name: summary[name]
                for name in ("due_eligible_count", "excluded_due_count", "invalid_due_count", "due_evaluation_count")
            }
        )
        result[key]["closed_out_batch_refs"] = list(closed_out_refs or ())
    return result


def candidate_metrics(
    candidate, arranged, facts, batch_refs, *, saved, delivery_items, delivery_summary, operation_scope
):
    """``saved`` is the catalog card's ``metrics`` of the same archive (``candidate_projection.metrics``)."""
    refs, deferred, skipped, closed_out = operation_scope
    active_refs = refs - closed_out
    deferred_active = deferred & active_refs
    expected = active_refs - deferred_active
    scheduled = arranged.keys() & expected
    missing = expected - scheduled
    state = "partial" if missing or skipped else "complete"
    schedulable = {
        "state": state,
        "expected_count": len(expected),
        "scheduled_count": len(scheduled),
        "missing_count": len(missing),
        "skipped_count": len(skipped),
        "deferred_count": len(deferred_active),
    }
    coverage, values = delivery_coverage(delivery_summary, delivery_items)
    for definition in _METRIC_DEFINITIONS:
        key = definition["key"]
        if key in values or key not in saved:
            continue
        item = saved[key]
        if key == "elapsed_seconds":
            values[key] = metric_value(
                None,
                total=0,
                state="not_applicable",
                scope=definition["scope"],
                reason=item["reason"],
                member_unit="record",
            )
            continue
        value = item["value"]
        if key == "weighted_tardiness_hours":
            incomplete = candidate["artifact"]["metrics"]["completion"]["incomplete_batch_ids"]
            # The decode reports incomplete only batches it scheduled, every one an archived batch with its ref.
            closed_out_batch_refs = {facts.operation_batch_ref(ref) for ref in closed_out}
            solver_batches = set(batch_refs) - closed_out_batch_refs
            if not solver_batches:
                values[key] = metric_value(
                    None,
                    total=0,
                    unknown=0,
                    state="not_applicable",
                    scope=definition["scope"],
                    covered_refs=(),
                    member_unit="batch",
                )
            else:
                known = solver_batches - {facts.entity_ref("batch", batch_id) for batch_id in incomplete}
                values[key] = metric_value(
                    value,
                    subtotal=value,
                    total=len(solver_batches),
                    unknown=len(solver_batches) - len(known),
                    scope=definition["scope"],
                    covered_refs=known,
                    state="unavailable" if value is None else None,
                    member_unit="batch",
                )
            continue
        values[key] = metric_value(
            value,
            unknown=int(value is None),
            scope=definition["scope"],
            reason=item["reason"] if value is None else None,
            metric_version=definition["metric_version"],
            member_unit="record",
        )
    for key, value in (
        ("expected_operation_count", len(expected)),
        ("scheduled_operation_count", len(scheduled)),
        ("unplanned_operation_count", len(missing)),
        ("deferred_operation_count", len(deferred_active)),
    ):
        values[key] = metric_value(value, total=len(active_refs), unknown=0, state="complete", member_unit="operation")
    return {"schedulable": schedulable, "delivery": coverage}, values


def project_official_core_metrics(
    tasks,
    operation_refs,
    deferred_refs,
    available,
    delivery_items,
    delivery_summary,
    *,
    task_intervals,
    closed_out_refs,
):
    """Project the saved official arrangement without reading its source archive.

    ``tasks`` is the already-selected official rows for ``operation_refs``; both the coverage metrics and the
    operation-change metrics count the admission's active operations (``closed_out_refs`` left the plan whole),
    matching the candidates' operation coverage scope. Without an official plan at admission (``available`` false)
    every value it cannot know gives that one reason; a saved plan lacks only its algorithm metrics, and its span
    while it arranged none of these operations."""
    refs = frozenset(operation_refs)
    coverage, delivery_values = delivery_coverage(delivery_summary, delivery_items)
    absent_reason = baseline_reason("no_admission_baseline")
    reason = (
        {"code": "official_algorithm_metric_missing", "message": "排产时的正式计划未保存这项计算指标。"}
        if available
        else absent_reason
    )
    values = {
        definition["key"]: metric_value(
            None,
            state="unavailable",
            unknown=1,
            scope=definition["scope"],
            reason=reason,
            metric_version=definition["metric_version"],
            member_unit="record",
        )
        for definition in _METRIC_DEFINITIONS
    }
    values.update(delivery_values)
    active_refs = refs - closed_out_refs
    deferred = set(deferred_refs) & active_refs
    expected = active_refs - deferred
    scheduled = {task["operation_ref"] for task in tasks} & expected
    missing = expected - scheduled
    state = "unavailable" if not available else "partial" if missing else "complete"
    counts = {
        "state": state,
        "expected_count": len(expected),
        "scheduled_count": len(scheduled) if available else None,
        "missing_count": len(missing) if available else None,
        "skipped_count": 0,
        "deferred_count": len(deferred),
    }
    active = len(active_refs)
    for key, value in (
        ("expected_operation_count", len(expected)),
        ("scheduled_operation_count", len(scheduled)),
        ("unplanned_operation_count", len(missing)),
        ("deferred_operation_count", len(deferred)),
        ("changed_operation_count", 0),
        ("machine_change_count", 0),
    ):
        values[key] = metric_value(
            value if available else None,
            total=active,
            unknown=0 if available else active,
            state="complete" if available else "unavailable",
            reason=None if available else absent_reason,
            member_unit="operation",
        )
    spans = (
        [task_intervals[task["row_ref"]] for task in tasks if task["operation_ref"] in active_refs]
        if available and tasks
        else []
    )
    span_us = (
        datetime_to_us(max(end for _, end in spans)) - datetime_to_us(min(start for start, _ in spans))
        if spans
        else None
    )
    span = None if span_us is None else us_to_hours(span_us)
    makespan_reason = (
        absent_reason if not available else baseline_reason("no_comparable_operations") if span is None else None
    )
    makespan = metric_value(
        span, unknown=int(span is None), scope="full_candidate", reason=makespan_reason, member_unit="record"
    )
    makespan["value_us"] = span_us
    values["makespan_hours"] = makespan
    return values, {"schedulable": counts, "delivery": coverage}


def unavailable_operation_change_metrics(operation_refs, *, scope="full_admission"):
    """Operation-change metrics while the admission captured no official plan to compare against: each of
    ``operation_refs`` is unknown, counted in their ``scope``."""
    item = baseline_reason("no_admission_baseline")
    return {
        key: metric_value(
            None,
            unknown=len(operation_refs),
            total=len(operation_refs),
            reason=item,
            scope=scope,
            member_unit="operation",
        )
        for key in ("changed_operation_count", "machine_change_count")
    }


def _missing_side_reason(selected, previous):
    """The reason of the side actually missing its value: among the sides without a value that give a reason, one
    not merely not applicable first, else the first (a side only not applicable gives its own reason when the other
    has a value or none); none when no such side gives one."""
    missing = [side for side in (selected, previous) if side["value"] is None and side["reason"] is not None]
    return next(
        (side["reason"] for side in missing if side["state"] != "not_applicable"),
        missing[0]["reason"] if missing else None,
    )


def ratio_difference(after_num_us: int, after_den_us: int, before_num_us: int, before_den_us: int) -> float:
    """Exact difference of two microsecond ratios, converted to float once."""
    return float(Fraction(after_num_us, after_den_us) - Fraction(before_num_us, before_den_us))


def metric_difference(definition, selected_metric: Mapping[str, Any], previous_metric: Mapping[str, Any]):
    """``selected - previous`` of two comparable metrics of ``definition``, the one difference every comparison takes.
    Saved delivery and calendar hours carry their exact microseconds (``value_us``), so they subtract integers and
    convert once; archived resource utilization ratios subtract exact ``Fraction`` ratios of their microsecond
    numerator and denominator."""
    if definition["source"] in ("archived_delivery", "archived_resource_calendar") and definition["unit"] == "小时":
        return us_to_hours(selected_metric["value_us"] - previous_metric["value_us"])
    if (
        definition["key"] == "makespan_hours"
        and selected_metric.get("value_us") is not None
        and previous_metric.get("value_us") is not None
    ):
        return us_to_hours(selected_metric["value_us"] - previous_metric["value_us"])
    if definition["source"] == "archived_resource_calendar" and definition["unit"] == "%":
        return ratio_difference(
            selected_metric["numerator_us"],
            selected_metric["denominator_us"],
            previous_metric["numerator_us"],
            previous_metric["denominator_us"],
        )
    return selected_metric["value"] - previous_metric["value"]


def metric_delta(
    definition,
    selected,
    previous,
    *,
    work_scope_comparable=True,
    makespan_comparable=True,
    delivery_comparable=True,
):
    """The difference of two sides' values of ``definition``. Two sides both not applicable leave a not-applicable
    difference with their reason; a side without a value leaves no difference, with the reason of the side missing
    it (``_missing_side_reason``), work demand included: its two sides' whole microseconds subtract exactly
    (``preparation_delta``) and the difference is published in hours once (``public_preparation_delta``). Every
    difference carries each side's own state (``reference_state`` / ``selected_state``): a side without a value reads
    whether that side alone is not applicable or unknown."""
    sides = {"reference_state": previous["state"], "selected_state": selected["state"]}
    if definition["source"] == "runtime_operation_effort":
        result = {**public_preparation_delta(preparation_delta(selected, previous)), **sides}
        if result["state"] == "unavailable":
            result["reason"] = _missing_side_reason(selected, previous)
        return result
    value, reference = selected["value"], previous["value"]
    if definition["source"] == "archived_changeover_events":
        same_base_coverage = selected["covered_operation_refs"] == previous["covered_operation_refs"]
    else:
        same_base_coverage = (
            selected["total_count"] == previous["total_count"]
            and selected.get("covered_batch_refs") == previous.get("covered_batch_refs")
            and selected.get("closed_out_batch_refs", []) == previous.get("closed_out_batch_refs", [])
            and selected.get("covered_resource_refs") == previous.get("covered_resource_refs")
        )
    same_coverage = same_base_coverage
    if definition["key"] == "makespan_hours":
        same_coverage = same_coverage and makespan_comparable
    elif definition["key"] == "changeover_count":
        same_coverage = same_coverage and work_scope_comparable
    if definition["group"] == "delivery":
        same_coverage = same_coverage and delivery_comparable
    state = (
        "not_applicable"
        if selected["state"] == previous["state"] == "not_applicable"
        else "unavailable"
        if value is None or reference is None
        else "comparable"
        if same_coverage
        else "different_coverage"
    )
    difference = metric_difference(definition, selected, previous) if state == "comparable" else None
    improvement = definition["improvement"]
    direction = (
        "neutral"
        if difference is None
        else "equal"
        if difference == 0
        else "neutral"
        if improvement == "neutral"
        else ("better" if (difference < 0) == (improvement == "lower") else "worse")
    )
    result: Dict[str, Any] = {
        "value": difference,
        "state": state,
        "direction": direction,
        "reference_value": reference,
        "selected_value": value,
        **sides,
    }
    if state == "not_applicable":
        result["reason"] = selected["reason"]
    elif state == "unavailable":
        result["reason"] = _missing_side_reason(selected, previous)
    elif state == "different_coverage" and same_base_coverage:
        if definition["group"] == "delivery" and not delivery_comparable:
            result["reason"] = {"code": "delivery_basis_changed", "message": "交付依据或实绩时间不同"}
        elif (definition["key"] == "makespan_hours" and not makespan_comparable) or (
            definition["key"] == "changeover_count" and not work_scope_comparable
        ):
            result["reason"] = {"code": "work_scope_changed", "message": "比较的工序范围不同"}
    return result
