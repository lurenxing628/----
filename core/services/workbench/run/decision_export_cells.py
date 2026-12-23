"""Cell texts shared by every decision export table."""

from core.models.workbench_terms import DECISION_DIRECTION_LABELS, RECOMMENDATION_STATE_LABELS
from core.services.workbench.facts.export_cells import messages_text

#: 覆盖与资料状态（应排范围、交付覆盖、指标覆盖、工序变化覆盖、班表与切换事件）的中文叫法；页面没有同一格的词，沿用导出现有写法。
STATE_LABELS = {"complete": "完整", "partial": "部分", "unavailable": "缺少资料", "not_applicable": "范围无适用对象"}


def delta_direction_text(delta):
    """变化方向格：两侧都不适用写“本范围不适用”；其余差值为空（含 ``different_coverage``，其状态列已写“比较范围不同”）
    按导出列契约写“完整差值待确认”，有数（含 0）写方向词表的中文。``neutral`` 既交给没有差值的比较，也交给不评好坏的
    真实变化，只看方向会把前者说成“变化”。"""
    if delta["state"] == "not_applicable":
        return RECOMMENDATION_STATE_LABELS["not_applicable"]
    return "完整差值待确认" if delta["value"] is None else DECISION_DIRECTION_LABELS[delta["direction"]]


def issue_text(value):
    """缺项格，原因已带中文说明：一条原因（``{code, message, …}``）写它的说明；若干条原因用“；”连接，一条也没有写“无”；
    没有记录的保持空。"""
    if value is None:
        return None
    if isinstance(value, dict):
        return value["message"]
    return messages_text([item["message"] for item in value])


def overview_difference_cells(metric, delta):
    """总览一行的差值三格：差值状态、变化方向（``delta_direction_text``）与缺项说明。缺项说明把指标自己的原因与差值的
    原因（``metric_delta`` 只在不适用、缺值或范围不同时带原因）按先后去重，用“；”连接；两者都没有时保持空。"""
    messages = dict.fromkeys(
        reason["message"] for reason in (metric["reason"], delta.get("reason")) if reason is not None
    )
    return (
        RECOMMENDATION_STATE_LABELS[delta["state"]],
        delta_direction_text(delta),
        "；".join(messages) if messages else None,
    )


def code_issue_text(codes, labels):
    """缺项格，原因是代号：每个代号按这一列自己的词表 ``labels`` 写中文，多条用“；”连接，一条也没有写“无”。"""
    return messages_text([labels[code] for code in codes])


def baseline_ref(baseline):
    return baseline["candidate_ref"] if baseline["kind"] == "candidate" else baseline["baseline_ref"]
