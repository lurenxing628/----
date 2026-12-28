"""Latest twenty eligible completed operations, median and strict relative deviation."""

import heapq
from collections import Counter
from fractions import Fraction
from statistics import median
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Tuple

from core.models.duration import HOUR_US, us_to_hours
from core.models.workbench_calibration import (
    MAX_SAMPLES,
    METHOD_VERSION,
    MIN_SAMPLES,
    SUGGESTION_BELOW_PRECISION_CODE,
    CalibrationTemplate,
)

from .samples import EligibleSample, SampleOutcome, quantize, quantize_us

#: 建议行里整数微秒的定额键与它们的公开小时键。
_SUGGESTION_HOURS = {"old_unit_us": "old_unit_hours", "suggested_unit_us": "suggested_unit_hours"}
#: 样本里整数微秒的单件工时键与它的公开小时键。
_SAMPLE_HOURS = {"unit_us": "unit_hours"}

OUTSIDE_RECENT_MESSAGE = f"这条完工记录不在最近 {MAX_SAMPLES} 条整道完工记录里。"
_BELOW_PRECISION_MESSAGE = (
    "建议单件工时大于 0，但按 3 位小数显示为 0。为避免把非零工时写成 0，本次不能采用；请核对工时和数量精度。"
)


class CalibrationIssue(NamedTuple):
    """Immutable code/message pair shared across cached calibration suggestions and constraints."""

    code: str
    message: str

    def to_dict(self) -> Dict[str, str]:
        return {"code": self.code, "message": self.message}


class CalibrationExclusionCount(NamedTuple):
    """Immutable exclusion-reason count retained on a compact calibration suggestion."""

    code: str
    message: str
    count: int

    def to_dict(self) -> Dict[str, Any]:
        return {"code": self.code, "message": self.message, "count": self.count}


class CalibrationSuggestion(NamedTuple):
    """Compact immutable suggestion row cached in ``CalibrationEvaluatedChassis``; zero per-row dicts or prebuilt cells."""

    template_operation_ref: str
    template_revision: int
    part_ref: str
    part_no: str
    part_name: str
    sequence: int
    operation_label: str
    source: str
    old_unit_us: Optional[int]
    sample_count: int
    eligible_sample_count: int
    candidate_count: int
    excluded_count: int
    sample_refs: Tuple[str, ...]
    suggested_unit_us: Optional[int]
    exclusion_reasons: Tuple[CalibrationExclusionCount, ...]
    missing_sample_count: Optional[int]
    sample_gap_message: Optional[str]
    status: str
    exact_deviation: Optional[Fraction]
    deviation_percent: Optional[float]
    absolute_deviation_percent: Optional[float]
    deviation_basis: str
    over_20_percent: bool
    blocked_reasons: Tuple[CalibrationIssue, ...]

    @property
    def old_unit_hours(self) -> Optional[float]:
        return None if self.old_unit_us is None else us_to_hours(self.old_unit_us)

    @property
    def suggested_unit_hours(self) -> Optional[float]:
        return None if self.suggested_unit_us is None else us_to_hours(self.suggested_unit_us)

    def to_list_item(self, *, generated_at: str) -> Dict[str, Any]:
        return {
            "suggestion_ref": self.template_operation_ref,
            "template_operation_ref": self.template_operation_ref,
            "template_revision": self.template_revision,
            "part_ref": self.part_ref,
            "part_no": self.part_no,
            "part_name": self.part_name,
            "sequence": self.sequence,
            "operation_label": self.operation_label,
            "source": self.source,
            "old_unit_hours": self.old_unit_hours,
            "sample_count": self.sample_count,
            "eligible_sample_count": self.eligible_sample_count,
            "candidate_count": self.candidate_count,
            "excluded_count": self.excluded_count,
            "suggested_unit_hours": self.suggested_unit_hours,
            "missing_sample_count": self.missing_sample_count,
            "sample_gap_message": self.sample_gap_message,
            "status": self.status,
            "deviation_percent": self.deviation_percent,
            "absolute_deviation_percent": self.absolute_deviation_percent,
            "deviation_basis": self.deviation_basis,
            "over_20_percent": self.over_20_percent,
            "method_version": METHOD_VERSION,
            "generated_at": generated_at,
            "blocked_reasons": [reason.to_dict() for reason in self.blocked_reasons],
        }

    def to_export_dict(
        self,
        *,
        template_snapshot: str,
        sample_revisions: List[Dict[str, Any]],
        as_of: str,
        generated_at: str,
    ) -> Dict[str, Any]:
        return {
            "suggestion_ref": self.template_operation_ref,
            "template_operation_ref": self.template_operation_ref,
            "template_revision": self.template_revision,
            "part_ref": self.part_ref,
            "part_no": self.part_no,
            "part_name": self.part_name,
            "sequence": self.sequence,
            "operation_label": self.operation_label,
            "source": self.source,
            "old_unit_hours": self.old_unit_hours,
            "sample_count": self.sample_count,
            "eligible_sample_count": self.eligible_sample_count,
            "candidate_count": self.candidate_count,
            "excluded_count": self.excluded_count,
            "sample_refs": list(self.sample_refs),
            "suggested_unit_hours": self.suggested_unit_hours,
            "exclusion_reasons": [reason.to_dict() for reason in self.exclusion_reasons],
            "missing_sample_count": self.missing_sample_count,
            "sample_gap_message": self.sample_gap_message,
            "status": self.status,
            "deviation_percent": self.deviation_percent,
            "absolute_deviation_percent": self.absolute_deviation_percent,
            "deviation_basis": self.deviation_basis,
            "over_20_percent": self.over_20_percent,
            "method_version": METHOD_VERSION,
            "generated_at": generated_at,
            "blocked_reasons": [reason.to_dict() for reason in self.blocked_reasons],
            "template_snapshot": template_snapshot,
            "sample_revisions": sample_revisions,
            "as_of": as_of,
        }

    def to_adoption_dict(
        self,
        *,
        template_snapshot: str,
        sample_revisions: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """采用依据的整数微秒建议快照（省略展示提示与生成时刻，供写票绑定和持久审计）。"""
        return {
            "suggestion_ref": self.template_operation_ref,
            "template_operation_ref": self.template_operation_ref,
            "template_revision": self.template_revision,
            "part_ref": self.part_ref,
            "part_no": self.part_no,
            "part_name": self.part_name,
            "sequence": self.sequence,
            "operation_label": self.operation_label,
            "source": self.source,
            "old_unit_us": self.old_unit_us,
            "sample_count": self.sample_count,
            "eligible_sample_count": self.eligible_sample_count,
            "candidate_count": self.candidate_count,
            "excluded_count": self.excluded_count,
            "sample_refs": list(self.sample_refs),
            "suggested_unit_us": self.suggested_unit_us,
            "exclusion_reasons": [reason.to_dict() for reason in self.exclusion_reasons],
            "missing_sample_count": self.missing_sample_count,
            "status": self.status,
            "deviation_percent": self.deviation_percent,
            "absolute_deviation_percent": self.absolute_deviation_percent,
            "deviation_basis": self.deviation_basis,
            "over_20_percent": self.over_20_percent,
            "method_version": METHOD_VERSION,
            "template_snapshot": template_snapshot,
            "sample_revisions": sample_revisions,
        }


class SampleSummary(NamedTuple):
    """Unified immutable sample summary shared by bulk state and single-template calibration."""

    sample_count: int
    eligible_sample_count: int
    candidate_count: int
    excluded_count: int
    sample_refs: Tuple[str, ...]
    suggested_unit_us: Optional[int]
    exclusion_reasons: Tuple[CalibrationExclusionCount, ...]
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


def _identity(value: Any) -> Any:
    return value


class SampleAccumulator:
    """Bounded streaming accumulator: retains only top MAX_SAMPLES eligible samples by (confirmed_finish, sample_ref)."""

    __slots__ = ("candidate_count", "eligible_count", "_top_eligible", "_counts", "_messages")

    def __init__(self) -> None:
        self.candidate_count: int = 0
        self.eligible_count: int = 0
        self._top_eligible: List[Tuple[str, str, EligibleSample]] = []
        self._counts: Counter = Counter()
        self._messages: Dict[str, str] = {}

    def add(self, outcome: SampleOutcome) -> None:
        self.candidate_count += 1
        if isinstance(outcome, EligibleSample):
            self.eligible_count += 1
            entry = (outcome.confirmed_finish, outcome.sample_ref, outcome)
            if len(self._top_eligible) < MAX_SAMPLES:
                heapq.heappush(self._top_eligible, entry)
            elif entry[:2] > self._top_eligible[0][:2]:
                heapq.heapreplace(self._top_eligible, entry)
            return
        seen_codes = set()
        for reason in outcome.exclusion_reasons:
            code = reason["code"]
            if code not in seen_codes:
                seen_codes.add(code)
                self._counts[code] += 1
                self._messages[code] = reason["message"]

    def summarize(self, *, intern: Callable[[Any], Any] = _identity) -> SampleSummary:
        selected = [
            item for _, _, item in sorted(self._top_eligible, key=lambda pair: (pair[0], pair[1]), reverse=True)
        ]
        raw_suggested = median([item.exact_unit_hours for item in selected]) if len(selected) >= MIN_SAMPLES else None
        counts = dict(self._counts)
        messages = dict(self._messages)
        overflow = self.eligible_count - len(selected)
        if overflow > 0:
            counts["outside_recent_20"] = counts.get("outside_recent_20", 0) + overflow
            messages["outside_recent_20"] = OUTSIDE_RECENT_MESSAGE
        exclusions = intern(
            tuple(
                intern(CalibrationExclusionCount(intern(code), intern(messages[code]), intern(count)))
                for code, count in sorted(counts.items())
            )
        )
        return SampleSummary(
            sample_count=len(selected),
            eligible_sample_count=self.eligible_count,
            candidate_count=self.candidate_count,
            excluded_count=self.candidate_count - len(selected),
            sample_refs=tuple(item.sample_ref for item in selected),
            suggested_unit_us=quantize_us(raw_suggested) if raw_suggested is not None else None,
            exclusion_reasons=exclusions,
            raw_suggested=raw_suggested,
        )


def _deviation(
    old: Optional[Fraction], raw_suggested: Optional[Fraction]
) -> Tuple[Optional[Fraction], Optional[float], Optional[float], str, bool]:
    deviation = (raw_suggested - old) / old * 100 if old and raw_suggested is not None else None
    basis = (
        "old_unknown"
        if old is None
        else "old_zero"
        if not old
        else "suggestion_unavailable"
        if raw_suggested is None
        else "relative"
    )
    percent = float(quantize(deviation)) if deviation is not None else None
    return (
        deviation,
        percent,
        abs(percent) if percent is not None else None,
        basis,
        bool(deviation is not None and abs(deviation) > 20),
    )


def build_suggestion_record(
    template: CalibrationTemplate,
    summary: SampleSummary,
    *,
    intern: Callable[[Any], Any] = _identity,
) -> CalibrationSuggestion:
    """一道模板的紧凑不可变建议记录（定额为整数微秒）：原定额 ``Fraction(unit_us, HOUR_US)`` 与未量化中位数精确比较偏差。"""
    old = None if template.old_unit_us is None else Fraction(template.old_unit_us, HOUR_US)
    reasons: List[CalibrationIssue] = []
    if template.source != "internal":
        # 先判模板来源资格：外协或来源未确认模板不参与自制加工工时校准，不生成「还差 N 条」差额提示。
        missing_sample_count: Optional[int] = None
        shortfall_message: Optional[str] = None
        source_message = (
            "外协工序不参与自制加工工时校准，不能采用。"
            if template.source == "external"
            else "当前模板不是已确认的自制加工工序，不能采用。"
        )
        reasons.append(intern(CalibrationIssue(intern("processing_basis_unconfirmed"), intern(source_message))))
    else:
        missing_sample_count = max(0, MIN_SAMPLES - summary.eligible_sample_count)
        raw_shortfall = sample_shortfall_message(summary.eligible_sample_count)
        shortfall_message = None if raw_shortfall is None else intern(raw_shortfall)
        if summary.suggested_unit_us is None:
            assert shortfall_message is not None
            reasons.append(intern(CalibrationIssue(intern("insufficient_samples"), shortfall_message)))
        if summary.raw_suggested is not None and summary.raw_suggested > 0 and summary.suggested_unit_us == 0:
            reasons.append(
                intern(CalibrationIssue(intern(SUGGESTION_BELOW_PRECISION_CODE), intern(_BELOW_PRECISION_MESSAGE)))
            )
    exact_deviation, deviation_percent, abs_deviation_percent, deviation_basis, over_20 = _deviation(
        old, summary.raw_suggested
    )
    return CalibrationSuggestion(
        template_operation_ref=template.operation_ref,
        template_revision=intern(template.revision),
        part_ref=intern(template.part_ref),
        part_no=intern(template.part_no),
        part_name=intern(template.part_name),
        sequence=intern(template.sequence),
        operation_label=intern(template.operation_label),
        source=intern(template.source),
        old_unit_us=None if template.old_unit_us is None else intern(template.old_unit_us),
        sample_count=intern(summary.sample_count),
        eligible_sample_count=intern(summary.eligible_sample_count),
        candidate_count=intern(summary.candidate_count),
        excluded_count=intern(summary.excluded_count),
        sample_refs=summary.sample_refs,
        suggested_unit_us=None if summary.suggested_unit_us is None else intern(summary.suggested_unit_us),
        exclusion_reasons=intern(summary.exclusion_reasons),
        missing_sample_count=None if missing_sample_count is None else intern(missing_sample_count),
        sample_gap_message=shortfall_message,
        status=intern("suggested" if summary.suggested_unit_us is not None else "insufficient_data"),
        exact_deviation=None if exact_deviation is None else intern(exact_deviation),
        deviation_percent=deviation_percent,
        absolute_deviation_percent=abs_deviation_percent,
        deviation_basis=intern(deviation_basis),
        over_20_percent=over_20,
        blocked_reasons=intern(tuple(reasons)),
    )
