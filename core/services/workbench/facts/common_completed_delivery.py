"""Pair delivery differences over the exact shared completed batch set."""

from typing import Any, Dict, Iterable, List, Mapping, Tuple

from core.services.workbench.facts.decision_metrics import (
    METRIC_DEFINITIONS_BY_KEY,
    delivery_metric_values,
    metric_delta,
)
from core.services.workbench.facts.delivery_projection import (
    delivery_summaries,
    empty_delivery_summary,
    known_delivery_batch_refs,
)


def common_completed_refs(
    old: Mapping[str, Mapping[str, Any]],
    after: Mapping[str, Mapping[str, Any]],
) -> List[str]:
    """The batches both sides' delivery rows schedule completely by plan (not closed out), in permanent ref order."""
    return sorted(
        ref
        for ref in set(old) & set(after)
        if old[ref]["schedule_complete"]
        and after[ref]["schedule_complete"]
        and old[ref]["delivery_source"] != "closed_out_actual"
        and after[ref]["delivery_source"] != "closed_out_actual"
    )


def _cohort_reason(refs, old_summary, new_summary):
    """共同排齐集合自身决定的差值原因；None 时照 ``metric_delta`` 原样（缺值、交付依据不同等）。空集合没有可对照的
    批次；两侧都未指定交期是不适用。``Batches.due_date`` 约束保证落库交期只能是规范日期或 NULL，集合里交期无效的
    批次只会是未填交期，原因码 ``common_due_invalid``。"""
    if not refs:
        return {"code": "common_completed_set_empty", "message": "没有两份安排都已排齐工序的批次。"}
    if old_summary["state"] == new_summary["state"] == "not_applicable":
        return {"code": "common_due_unspecified", "message": "两份安排都已排齐工序的批次均未填写交期。"}
    if old_summary["invalid_due_count"] or new_summary["invalid_due_count"]:
        return {"code": "common_due_invalid", "message": "两份安排都已排齐工序的批次里有未记录交期的，无法比较交期。"}
    return None


def common_completed_delivery_from_summaries(
    refs: List[str],
    old_summary: Dict[str, Any],
    new_summary: Dict[str, Any],
    *,
    old_covered_refs: Iterable[str],
    new_covered_refs: Iterable[str],
    comparable: bool,
) -> Dict[str, Any]:
    """共同排齐集合 ``refs`` 上的交付结果，一次定型交出：集合本身、两条交付差值 ``metric_deltas`` 与公开摘要
    ``common_delivery``（批次明细与推荐比较共用）。空集合没有可对照的批次，两侧汇总定型为“缺少资料”（不是本范围
    未指定交期），``metric_delta`` 随之给出缺值差值；两侧都未指定交期时它给出不适用差值。差值只换上集合自身的原因
    （``_cohort_reason``），状态、数值与方向照 ``metric_delta`` 原样。"""
    if not refs:
        old_summary = {**old_summary, "state": "unavailable"}
        new_summary = {**new_summary, "state": "unavailable"}
    old_values = delivery_metric_values(old_summary, covered_refs=old_covered_refs)
    new_values = delivery_metric_values(new_summary, covered_refs=new_covered_refs)
    cohort_reason = _cohort_reason(refs, old_summary, new_summary)
    metric_deltas = {}
    for key in ("overdue_count", "total_tardiness_hours"):
        delta = metric_delta(
            METRIC_DEFINITIONS_BY_KEY[key], new_values[key], old_values[key], delivery_comparable=comparable
        )
        if cohort_reason is not None:
            delta["reason"] = cohort_reason
        metric_deltas[key] = delta
    common_state = new_summary["state"] if old_summary["state"] == new_summary["state"] else "partial"
    # ``metric_delta`` 只在缺值、不适用与可归因的范围不同时给出原因，可比较的差值没有原因键。
    common_reason = metric_deltas["total_tardiness_hours"].get("reason")
    return {
        "common_completed_batch_refs": refs,
        "metric_deltas": metric_deltas,
        "common_delivery": {
            "scope": "common_completed_batches",
            "state": common_state,
            "batch_count": len(refs),
            "before": old_summary,
            "after": new_summary,
            "delay_delta_hours": metric_deltas["total_tardiness_hours"]["value"],
            "overdue_delta_count": metric_deltas["overdue_count"]["value"],
            "reason": common_reason,
        },
    }


def empty_common_completed_delivery() -> Dict[str, Any]:
    """The common-completed delivery result when no batch is completed on both sides."""
    empty = empty_delivery_summary()
    return common_completed_delivery_from_summaries(
        [], empty, empty, old_covered_refs=(), new_covered_refs=(), comparable=True
    )


def common_completed_delivery_over(
    refs: List[str],
    old: Mapping[str, Mapping[str, Any]],
    after: Mapping[str, Mapping[str, Any]],
    comparable_by_ref: Mapping[str, bool],
    summaries: Tuple[Dict[str, Any], Dict[str, Any]],
) -> Dict[str, Any]:
    """The common completed delivery over ``refs`` (``common_completed_refs`` of the pre-indexed batch maps), selected
    minus reference, from both sides' ``summaries`` over the cohort's rows and precomputed per-batch comparability."""
    old_summary, new_summary = summaries
    return common_completed_delivery_from_summaries(
        refs,
        old_summary,
        new_summary,
        old_covered_refs=known_delivery_batch_refs([old[ref] for ref in refs]),
        new_covered_refs=known_delivery_batch_refs([after[ref] for ref in refs]),
        comparable=all(comparable_by_ref[ref] for ref in refs),
    )


def common_completed_delivery_with_comparability(
    old: Mapping[str, Mapping[str, Any]],
    after: Mapping[str, Mapping[str, Any]],
    comparable_by_ref: Mapping[str, bool],
) -> Dict[str, Any]:
    """``common_completed_delivery_over`` the common completed cohort, both sides summarized in one delivery request
    (``delivery_summaries``)."""
    refs = common_completed_refs(old, after)
    old_summary, new_summary = delivery_summaries([old[ref] for ref in refs], [after[ref] for ref in refs])
    return common_completed_delivery_over(refs, old, after, comparable_by_ref, (old_summary, new_summary))
