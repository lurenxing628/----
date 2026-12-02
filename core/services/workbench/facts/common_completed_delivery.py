"""Pair delivery differences over the exact shared completed batch set."""

from typing import Any, Dict, List, Mapping

from core.services.workbench.facts.delivery_projection import (
    delivery_pair_comparable,
    delivery_summary,
    known_delivery_batch_refs,
)


def _common_completed_refs(
    old: Mapping[str, Mapping[str, Any]], after: Mapping[str, Mapping[str, Any]],
) -> List[str]:
    return sorted(
        ref
        for ref in set(old) & set(after)
        if old[ref]["schedule_complete"]
        and after[ref]["schedule_complete"]
        and old[ref]["delivery_source"] != "closed_out_actual"
        and after[ref]["delivery_source"] != "closed_out_actual"
    )


def _delta_overrides(
    refs: List[str], before: Mapping[str, Any], after: Mapping[str, Any],
) -> Dict[str, Any]:
    """交付差值在共同排齐集合上的共同原因，按此顺序判：空集合的两侧汇总也是“不适用”，所以空集合先判。
    值班台与推荐两条比较链都把它盖到 ``metric_delta`` 的结果上；没有共同原因时不改，保留原值、方向与原因。"""
    if not refs:
        return {"state": "unavailable", "value": None, "direction": "neutral",
                "reason": {"code": "common_completed_set_empty", "message": "没有两份安排都已排齐工序的批次。"}}
    if before["state"] == after["state"] == "not_applicable":
        return {"state": "not_applicable", "direction": "neutral",
                "reason": {"code": "common_due_unspecified", "message": "两份安排都已排齐工序的批次均未填写交期。"}}
    if before["invalid_due_count"] or after["invalid_due_count"]:
        return {"reason": {"code": "common_due_invalid",
                           "message": "两份安排都已排齐工序的批次里有交期格式有误的，无法比较交期。"}}
    return {}


def _summarize_common_completed(
    old: Mapping[str, Mapping[str, Any]],
    after: Mapping[str, Mapping[str, Any]],
    refs: List[str],
    comparable: bool,
) -> Dict[str, Any]:
    old_rows = [old[ref] for ref in refs]
    new_rows = [after[ref] for ref in refs]
    old_summary, new_summary = delivery_summary(old_rows), delivery_summary(new_rows)
    previous, selected = old_summary["total_tardiness_hours"], new_summary["total_tardiness_hours"]
    old_overdue, new_overdue = old_summary["overdue_count"], new_summary["overdue_count"]
    # ``delta_overrides`` 留在顶层：``common_delivery`` 会原样交给批次接口，内部的差值改写不进公开摘要。
    return {
        "common_completed_batch_refs": refs,
        "comparable": comparable,
        "delta_overrides": _delta_overrides(refs, old_summary, new_summary),
        "covered_batch_refs": {
            "before": known_delivery_batch_refs(old_rows),
            "after": known_delivery_batch_refs(new_rows),
        },
        "common_delivery": {
            "before": old_summary,
            "after": new_summary,
            "delay_delta_hours": None if not comparable or previous is None or selected is None else selected - previous,
            "overdue_delta_count": None if not comparable or old_overdue is None or new_overdue is None else new_overdue - old_overdue,
        },
    }


def common_completed_delivery_from_maps(
    old: Mapping[str, Mapping[str, Any]], after: Mapping[str, Mapping[str, Any]],
) -> Dict[str, Any]:
    """Use selected minus reference from pre-indexed batch maps, without substituting partial batch finishes."""
    refs = _common_completed_refs(old, after)
    comparable = all(delivery_pair_comparable(old[ref], after[ref]) for ref in refs)
    return _summarize_common_completed(old, after, refs, comparable)


def common_completed_delivery_with_comparability(
    old: Mapping[str, Mapping[str, Any]],
    after: Mapping[str, Mapping[str, Any]],
    comparable_by_ref: Mapping[str, bool],
) -> Dict[str, Any]:
    """Use selected minus reference from pre-indexed batch maps and precomputed per-batch comparability."""
    refs = _common_completed_refs(old, after)
    comparable = all(comparable_by_ref[ref] for ref in refs)
    return _summarize_common_completed(old, after, refs, comparable)
