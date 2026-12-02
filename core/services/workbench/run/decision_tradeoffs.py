"""Deterministic business wording for the existing coverage-aware differences."""

from decimal import ROUND_HALF_UP, Decimal

_GROUP_PRIORITY = {"completeness": 0, "delivery": 1, "resources": 2, "preparation": 3, "stability": 4, "time": 5}


def _number(value, unit, precision):
    """差值说明里紧跟“增加 / 减少”的数，与页面差值格（``RunDecisionMetrics.jsx`` 的 ``deltaText``）同一规则、同一拼法：
    取原始差值的绝对值，百分数乘 100 成百分点（不经下载用的 ``percent_number``）；按显示位数四舍五入、半位向远离零进位，
    千位分组，只去小数部分的尾零，数前空一格；非零值舍入后为零写“不到 ”加最小步长，紧贴动词。调用方只对非零差值取数。"""
    step = Decimal(1).scaleb(-precision)
    magnitude = Decimal(str(abs(value) * 100 if unit == "%" else abs(value))).quantize(step, rounding=ROUND_HALF_UP)
    if not magnitude:
        return "不到 " + str(step)
    text = format(magnitude, ",f")
    return " " + (text.rstrip("0").rstrip(".") if precision else text)


def _change(label, value, unit, precision):
    """“〈指标名〉增加 / 减少 N〈单位〉。”，百分数的单位写“个百分点”。调用方只对非零差值取句。"""
    return label + ("减少" if value < 0 else "增加") + _number(value, unit, precision) + " " + ("个百分点" if unit == "%" else unit) + "。"


def tradeoff_entry(definition, delta, *, scope, supporting_refs, compared_batch_refs):
    """Keep different coverage and missing values visible; never rank units together.

    ``delta`` carries ``metric_delta``'s five keys (a comparable difference, and a work-demand difference over
    different coverage from ``preparation_delta``, always has a number) and an optional
    ``reason``. ``compared_batch_refs`` is the sorted common completed set (empty for non-delivery metrics);
    ``supporting_refs`` holds at most three drill targets.

    A work-demand difference over different coverage only proves that the two sides counted different operations, so
    its sentence states that and the actual change; it points to the details only when the supports name the
    recommended candidate's remaining operations (kind ``preparation``), not when they are the bare collection entry."""
    state, value = delta["state"], delta["value"]
    reason = delta.get("reason")
    label, unit, precision, source = definition["label"], definition["unit"], definition["precision"], definition["source"]
    if state == "different_coverage" and source == "runtime_operation_effort":
        text = "两侧计入的工序不同，" + (label + "的工时合计相同。" if value == 0 else _change(label, value, unit, precision))
        if any(ref["kind"] == "preparation" for ref in supporting_refs):
            text += "推荐方案未安排工序及已保存的工时见明细。"
    elif state == "different_coverage":
        text = label + "的两侧评价范围不同，按各自范围列出。"
    elif state == "unavailable":
        text = label + "：" + reason["message"] if reason else label + "缺少可比较的保存数值。"
    elif state == "not_applicable":
        text = label + "在当前范围不适用。"
    elif value == 0:
        text = label + "与当前基准相同。"
    else:
        text = _change(label, value, unit, precision)
    return {"metric_key": definition["key"], "label": label, "unit": unit, "precision": precision,
            **{key: delta[key] for key in ("value", "reference_value", "selected_value", "state", "direction")},
            "scope": scope, "source": source, "metric_version": definition["metric_version"], "reason": reason, "text": text,
            "compared_batch_count": len(compared_batch_refs), "sample_compared_batch_refs": compared_batch_refs[:3],
            "supporting_refs": supporting_refs}


def aggregate_tradeoffs(entries, definitions):
    order = {row["key"]: (_GROUP_PRIORITY[row["group"]], index) for index, row in enumerate(definitions)}
    eligible = sorted(entries, key=lambda row: order[row["metric_key"]])
    # The actual event metric is the primary business cost. The optimizer's
    # full-span statistic stays in all differences with its own source label.
    has_actual = any(row["metric_key"] == "type_changeover_count" and row["direction"] in ("better", "worse") for row in entries)
    main = [row for row in eligible if not (has_actual and row["metric_key"] == "changeover_count")]
    return {"benefits": [row for row in main if row["direction"] == "better"][:3],
            "costs": [row for row in main if row["direction"] == "worse"][:3], "all_differences": entries}
