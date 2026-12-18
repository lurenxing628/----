"""Latest twenty eligible completed operations, median and strict relative deviation."""

from collections import Counter
from fractions import Fraction
from statistics import median
from typing import Any, Dict, Mapping, NamedTuple, Optional

from core.models.duration import HOUR_US, us_to_hours
from core.models.workbench_calibration import (
    MAX_SAMPLES,
    METHOD_VERSION,
    MIN_SAMPLES,
    SUGGESTION_BELOW_PRECISION_CODE,
    issue,
)

from .samples import quantize, quantize_us

#: 建议行里整数微秒的定额键与它们的公开小时键。
_SUGGESTION_HOURS = {"old_unit_us": "old_unit_hours", "suggested_unit_us": "suggested_unit_hours"}
#: 样本里整数微秒的单件工时键与它的公开小时键。
_SAMPLE_HOURS = {"unit_us": "unit_hours"}


class SampleSummary(NamedTuple):
    """一组样本汇总进建议行的字段（建议定额是整数微秒 ``suggested_unit_us``），以及未量化的精确中位数小时。"""

    fields: Dict[str, Any]
    raw_suggested: Optional[Fraction]


def public_unit_hours(row: Mapping[str, Any], names: Mapping[str, str]) -> Dict[str, Any]:
    """``row`` 的公开形状：``names`` 里整数微秒的定额键换成对应的小时键（``us_to_hours``，空值仍是空），
    键序与其余值照原样。"""
    public: Dict[str, Any] = {}
    for key, value in row.items():
        if key in names:
            public[names[key]] = None if value is None else us_to_hours(value)
        else:
            public[key] = value
    return public


def public_suggestion(row: Mapping[str, Any]) -> Dict[str, Any]:
    """建议行对外：原定额 ``old_unit_hours`` 与建议定额 ``suggested_unit_hours`` 按小时给出。"""
    return public_unit_hours(row, _SUGGESTION_HOURS)


def public_sample(sample: Mapping[str, Any]) -> Dict[str, Any]:
    """样本对外：单件工时 ``unit_hours`` 按小时给出；采用依据里存的是整数微秒 ``unit_us``。"""
    return public_unit_hours(sample, _SAMPLE_HOURS)


def calibration_method_spec() -> Dict[str, Any]:
    return {
        "version": METHOD_VERSION,
        "min_samples": MIN_SAMPLES,
        "max_samples": MAX_SAMPLES,
        "rule_summary": (
            f"取最近 {MAX_SAMPLES} 条来源与版本已确认的整道完工记录，"
            f"至少 {MIN_SAMPLES} 条才生成中位数建议。原定额为 0 或未填写时都不算相对偏差。"
        ),
    }


def sample_shortfall_message(eligible_count: int) -> Optional[str]:
    if eligible_count >= MIN_SAMPLES:
        return None
    missing = MIN_SAMPLES - eligible_count
    if eligible_count > 0:
        return f"当前已有 {eligible_count} 条可用完工记录，还差 {missing} 条达到 {MIN_SAMPLES} 条建议门槛。"
    return f"同模板、同版本暂无可用完工记录，还差 {MIN_SAMPLES} 条达到建议门槛。"


def _select_recent(samples):
    eligible = sorted((row for row in samples if row["eligible"]),
                      key=lambda row: (row["confirmed_finish"], row["sample_ref"]), reverse=True)
    selected = eligible[:MAX_SAMPLES]
    selected_refs = {row["sample_ref"] for row in selected}
    for row in samples:
        row["selected"] = row["sample_ref"] in selected_refs
        if row["eligible"]:
            row["exclusion_reasons"] = [] if row["selected"] else [
                issue("outside_recent_20", f"这条完工记录不在最近 {MAX_SAMPLES} 条整道完工记录里。")
            ]
    return selected, len(eligible)


def _exclusion_counts(samples):
    counts = Counter(code for row in samples for code in {reason["code"] for reason in row["exclusion_reasons"]})
    messages = {reason["code"]: reason["message"] for row in samples for reason in row["exclusion_reasons"]}
    return [{"code": code, "message": messages[code], "count": count} for code, count in sorted(counts.items())]


def summarize_samples(samples, exact_unit_hours: Mapping[str, Fraction]) -> SampleSummary:
    selected, eligible_count = _select_recent(samples)
    values = [exact_unit_hours[row["sample_ref"]] for row in selected]
    raw_suggested = median(values) if len(values) >= MIN_SAMPLES else None
    fields = {
        "sample_count": len(selected),
        "eligible_sample_count": eligible_count,
        "candidate_count": len(samples),
        "excluded_count": len(samples) - len(selected),
        "sample_refs": [row["sample_ref"] for row in selected],
        "suggested_unit_us": quantize_us(raw_suggested) if raw_suggested is not None else None,
        "exclusion_reasons": _exclusion_counts(samples),
    }
    return SampleSummary(fields=fields, raw_suggested=raw_suggested)


def _deviation(old: Optional[Fraction], raw_suggested: Optional[Fraction]):
    deviation = (raw_suggested - old) / old * 100 if old and raw_suggested is not None else None
    basis = "old_unknown" if old is None else "old_zero" if not old else "suggestion_unavailable" if raw_suggested is None else "relative"
    percent = float(quantize(deviation)) if deviation is not None else None
    return {"deviation_percent": percent, "absolute_deviation_percent": abs(percent) if percent is not None else None,
            "deviation_basis": basis, "over_20_percent": bool(deviation is not None and abs(deviation) > 20)}


def build_suggestion(template, summary: SampleSummary, *, generated_at):
    """一道模板的建议行（定额是整数微秒，对外经 ``public_suggestion``）：原定额 ``Fraction(unit_us, HOUR_US)`` 与
    未量化的中位数精确比较偏差。"""
    summary_fields = summary.fields
    old = None if template.old_unit_us is None else Fraction(template.old_unit_us, HOUR_US)
    suggested_us = summary_fields["suggested_unit_us"]
    raw_suggested = summary.raw_suggested
    eligible_count = summary_fields["eligible_sample_count"]
    reasons = []
    if template.source != "internal":
        # 先判模板来源资格：外协或来源未确认模板不参与自制加工工时校准，不生成「还差 N 条」差额提示。
        missing_sample_count = None
        shortfall_message = None
        source_message = (
            "外协工序不参与自制加工工时校准，不能采用。"
            if template.source == "external"
            else "当前模板不是已确认的自制加工工序，不能采用。"
        )
        reasons.append(issue("processing_basis_unconfirmed", source_message))
    else:
        missing_sample_count = max(0, MIN_SAMPLES - eligible_count)
        shortfall_message = sample_shortfall_message(eligible_count)
        if suggested_us is None:
            reasons.append(issue("insufficient_samples", shortfall_message))
        if raw_suggested is not None and raw_suggested > 0 and suggested_us == 0:
            reasons.append(issue(
                SUGGESTION_BELOW_PRECISION_CODE,
                "建议单件工时的原始中位数大于 0，但按 3 位小数显示为 0。为避免把非零工时永久写成 0，本次不能采用；请核对工时和数量精度。",
            ))
    return {"suggestion_ref": template.operation_ref,
            "template_operation_ref": template.operation_ref, "template_revision": template.revision,
            "part_ref": template.part_ref,
            "part_no": template.part_no, "part_name": template.part_name, "sequence": template.sequence,
            "operation_label": template.operation_label, "source": template.source,
            "old_unit_us": template.old_unit_us, **summary_fields,
            "missing_sample_count": missing_sample_count,
            "sample_gap_message": shortfall_message,
            "status": "suggested" if suggested_us is not None else "insufficient_data",
            **_deviation(old, raw_suggested),
            "method_version": METHOD_VERSION, "generated_at": generated_at,
            "blocked_reasons": reasons}
