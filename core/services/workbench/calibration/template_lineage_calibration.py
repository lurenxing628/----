"""One evaluation per instance and one sample group per exact template identity."""

from collections import defaultdict
from datetime import datetime
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

from core.models.workbench_calibration import CalibrationCandidate, issue

from .method import (
    OUTSIDE_RECENT_MESSAGE,
    CalibrationExclusionCount,
    CalibrationIssue,
    CalibrationSuggestion,
    SampleSummary,
    build_suggestion_record,
    summarize_samples,
)
from .samples import (
    SampleOutcome,
    project_instance_lineage,
    review_sample,
    review_state_sample,
    template_snapshot_text,
)

_UNBOUND_CONSTRAINT = CalibrationIssue("template_lineage_missing", "部分完工记录未关联工艺模板，未参与校准。")


class CalibrationEvaluation(NamedTuple):
    """Immutable evaluated state calibration facts without cross-request sample maps or cell caches."""

    rows: Tuple[CalibrationSuggestion, ...]
    source_constraints: Tuple[CalibrationIssue, ...]
    max_confirmed_finish: Optional[datetime]


class SingleTemplateCalibration(NamedTuple):
    """Evaluated suggestion record, version snapshots, samples, and constraints for one template."""

    suggestion: CalibrationSuggestion
    template_snapshot: str
    sample_revisions: List[Dict[str, Any]]
    linked_samples: List[Dict[str, Any]]
    unbound_samples: List[Dict[str, Any]]
    source_constraints: Tuple[CalibrationIssue, ...]


def _identity(value: Any) -> Any:
    return value


def _merge_exclusions(
    first: Tuple[CalibrationExclusionCount, ...],
    second: Tuple[CalibrationExclusionCount, ...],
    intern: Callable[[Any], Any] = _identity,
) -> Tuple[CalibrationExclusionCount, ...]:
    if not first:
        return second
    counts: Dict[str, int] = defaultdict(int)
    messages: Dict[str, str] = {}
    for item in first:
        counts[item.code] += item.count
        messages[item.code] = item.message
    for item in second:
        counts[item.code] += item.count
        messages[item.code] = item.message
    return intern(
        tuple(
            intern(CalibrationExclusionCount(intern(code), intern(messages[code]), intern(count)))
            for code, count in sorted(counts.items())
        )
    )


def _make_value_interner() -> Callable[[Any], Any]:
    """Build-time value pool keyed by (type, value) so bool/int/str/tuple values share immutable instances."""
    pool: Dict[Tuple[type, Any], Any] = {}

    def intern(value: Any) -> Any:
        key = (type(value), value)
        existing = pool.get(key)
        if existing is not None:
            return existing
        pool[key] = value
        return value

    return intern


def project_state_calibration(templates, instances, *, as_of: datetime) -> CalibrationEvaluation:
    """全部模板的紧凑不可变建议记录、来源限制与样本最大完工时刻（不常驻全量 samples_by_ref）。"""
    by_ref = {row.operation_ref: row for row in templates}
    samples_by_template: Dict[str, List[SampleOutcome]] = defaultdict(list)
    unbound: Dict[str, List[SampleOutcome]] = defaultdict(list)
    max_confirmed_finish: Optional[datetime] = None

    for row in instances:
        outcome, template_ref, confirmed_finish_dt = review_state_sample(
            row,
            by_ref=by_ref,
            as_of=as_of,
            has_effective_pause=bool(row["has_effective_pause"]),
        )
        if confirmed_finish_dt is not None and (
            max_confirmed_finish is None or confirmed_finish_dt > max_confirmed_finish
        ):
            max_confirmed_finish = confirmed_finish_dt
        if template_ref is not None:
            samples_by_template[template_ref].append(outcome)
        else:
            unbound[row["part_no"]].append(outcome)

    intern = _make_value_interner()
    unbound_summaries: Dict[str, SampleSummary] = {
        part_no: summarize_samples(values, intern=intern) for part_no, values in unbound.items()
    }

    suggestions: List[CalibrationSuggestion] = []
    for template in templates:
        summary = summarize_samples(samples_by_template.get(template.operation_ref, ()), intern=intern)
        missing = unbound_summaries.get(template.part_no)
        if missing is not None:
            summary = summary._replace(
                candidate_count=summary.candidate_count + missing.candidate_count,
                excluded_count=summary.excluded_count + missing.excluded_count,
                exclusion_reasons=_merge_exclusions(summary.exclusion_reasons, missing.exclusion_reasons, intern),
            )
        suggestions.append(build_suggestion_record(template, summary, intern=intern))

    constraints: Tuple[CalibrationIssue, ...] = (_UNBOUND_CONSTRAINT,) if any(unbound.values()) else ()
    return CalibrationEvaluation(
        rows=tuple(suggestions),
        source_constraints=constraints,
        max_confirmed_finish=max_confirmed_finish,
    )


def project_single_template_calibration(
    template, instances, projections, *, as_of: datetime
) -> SingleTemplateCalibration:
    """一道模板的不可变建议记录（定额为整数微秒）与它的样本明细。"""
    linked: List[Dict[str, Any]] = []
    unbound: List[Dict[str, Any]] = []
    linked_outcomes: List[SampleOutcome] = []
    unbound_outcomes: List[SampleOutcome] = []
    for row in instances:
        ref = row["operation_ref"]
        origin, problems = project_instance_lineage(row)
        candidate = CalibrationCandidate(
            projections[ref],
            row["batch_id"],
            row["op_code"],
            row["source"],
            origin,
        )
        sample, outcome = review_sample(
            candidate,
            template=template,
            as_of=as_of,
            problems=problems,
            has_effective_pause=candidate.execution.has_effective_pause,
        )
        if origin is not None:
            linked.append(sample)
            linked_outcomes.append(outcome)
        else:
            unbound.append(sample)
            unbound_outcomes.append(outcome)

    summary = summarize_samples(linked_outcomes)
    selected_refs = set(summary.sample_refs)
    for sample in linked:
        is_selected = sample["sample_ref"] in selected_refs
        sample["selected"] = is_selected
        if sample["eligible"] and not is_selected:
            sample["exclusion_reasons"] = [issue("outside_recent_20", OUTSIDE_RECENT_MESSAGE)]
    if unbound_outcomes:
        missing = summarize_samples(unbound_outcomes)
        summary = summary._replace(
            candidate_count=summary.candidate_count + missing.candidate_count,
            excluded_count=summary.excluded_count + missing.excluded_count,
            exclusion_reasons=_merge_exclusions(summary.exclusion_reasons, missing.exclusion_reasons),
        )
    suggestion = build_suggestion_record(template, summary)
    linked_by_ref = {sample["sample_ref"]: sample for sample in linked}
    selected_samples = [linked_by_ref[ref] for ref in suggestion.sample_refs]
    sample_revisions = [
        {
            "sample_ref": sample["sample_ref"],
            "sample_revision": sample["sample_revision"],
            "template_revision": sample["template_revision"],
            "report_revision_refs": sample["report_revision_refs"],
        }
        for sample in selected_samples
    ]
    constraints: Tuple[CalibrationIssue, ...] = (_UNBOUND_CONSTRAINT,) if unbound else ()
    return SingleTemplateCalibration(
        suggestion=suggestion,
        template_snapshot=template_snapshot_text(template.operation_ref, template.revision),
        sample_revisions=sample_revisions,
        linked_samples=linked,
        unbound_samples=unbound,
        source_constraints=constraints,
    )
