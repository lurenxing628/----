"""One evaluation per instance and one sample group per exact template identity."""

from collections import defaultdict
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple

from core.models.workbench_calibration import CalibrationCandidate, issue

from .method import (
    OUTSIDE_RECENT_MESSAGE,
    CalibrationExclusionCount,
    CalibrationIssue,
    CalibrationSuggestion,
    SampleAccumulator,
    SampleSummary,
    build_suggestion_record,
)
from .samples import (
    project_instance_lineage,
    review_sample,
    review_state_sample,
)

_UNBOUND_CONSTRAINT = CalibrationIssue("template_lineage_missing", "部分完工记录未关联工艺模板，未参与校准。")


class CalibrationEvaluation(NamedTuple):
    """Immutable evaluated state calibration facts without cross-request sample maps or cell caches."""

    rows: Tuple[CalibrationSuggestion, ...]
    source_constraints: Tuple[CalibrationIssue, ...]
    max_confirmed_finish: Optional[datetime]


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


class CalibrationStateAccumulator:
    """Bounded streaming state evaluator: keeps at most 20 eligible samples per template plus exact counters."""

    def __init__(self, templates, *, as_of: datetime) -> None:
        self.templates = list(templates)
        self._by_ref = {row.operation_ref: row for row in self.templates}
        self.as_of = as_of
        self._linked: Dict[str, SampleAccumulator] = {}
        self._unbound: Dict[str, SampleAccumulator] = {}
        self.max_confirmed_finish: Optional[datetime] = None

    def add_chunk(self, rows: Iterable[Dict[str, Any]]) -> None:
        by_ref = self._by_ref
        as_of = self.as_of
        linked = self._linked
        unbound = self._unbound
        max_cf = self.max_confirmed_finish
        for row in rows:
            outcome, lineage, confirmed_finish_dt = review_state_sample(
                row,
                by_ref=by_ref,
                as_of=as_of,
                has_effective_pause=bool(row["has_effective_pause"]),
            )
            if confirmed_finish_dt is not None and (max_cf is None or confirmed_finish_dt > max_cf):
                max_cf = confirmed_finish_dt
            if lineage is not None:
                template_ref = lineage.template_operation_ref
                acc = linked.get(template_ref)
                if acc is None:
                    acc = linked[template_ref] = SampleAccumulator()
                acc.add(outcome)
            else:
                part_no = row["part_no"]
                acc = unbound.get(part_no)
                if acc is None:
                    acc = unbound[part_no] = SampleAccumulator()
                acc.add(outcome)
        self.max_confirmed_finish = max_cf

    def finalize(self) -> CalibrationEvaluation:
        intern = _make_value_interner()
        empty_summary = SampleAccumulator().summarize(intern=intern)
        unbound_summaries: Dict[str, SampleSummary] = {
            part_no: acc.summarize(intern=intern) for part_no, acc in self._unbound.items()
        }
        suggestions: List[CalibrationSuggestion] = []
        for template in self.templates:
            acc = self._linked.get(template.operation_ref)
            summary = empty_summary if acc is None else acc.summarize(intern=intern)
            missing = unbound_summaries.get(template.part_no)
            if missing is not None:
                summary = summary._replace(
                    candidate_count=summary.candidate_count + missing.candidate_count,
                    excluded_count=summary.excluded_count + missing.excluded_count,
                    exclusion_reasons=_merge_exclusions(summary.exclusion_reasons, missing.exclusion_reasons, intern),
                )
            suggestions.append(build_suggestion_record(template, summary, intern=intern))

        constraints: Tuple[CalibrationIssue, ...] = (_UNBOUND_CONSTRAINT,) if self._unbound else ()
        return CalibrationEvaluation(
            rows=tuple(suggestions),
            source_constraints=constraints,
            max_confirmed_finish=self.max_confirmed_finish,
        )


def build_single_template_suggestion(
    template,
    linked_summary: SampleSummary,
    unbound_summary: Optional[SampleSummary],
) -> Tuple[CalibrationSuggestion, Tuple[CalibrationIssue, ...]]:
    """Build one template's suggestion and unbound constraint from pre-accumulated linked & unbound summaries."""
    summary = linked_summary
    has_unbound = unbound_summary is not None and unbound_summary.candidate_count > 0
    if has_unbound:
        assert unbound_summary is not None
        summary = summary._replace(
            candidate_count=summary.candidate_count + unbound_summary.candidate_count,
            excluded_count=summary.excluded_count + unbound_summary.excluded_count,
            exclusion_reasons=_merge_exclusions(summary.exclusion_reasons, unbound_summary.exclusion_reasons),
        )
    constraints: Tuple[CalibrationIssue, ...] = (_UNBOUND_CONSTRAINT,) if has_unbound else ()
    return build_suggestion_record(template, summary), constraints


def project_template_samples(
    template,
    rows: Sequence[Dict[str, Any]],
    projections: Dict[str, Any],
    *,
    selected_refs: Sequence[str],
    as_of: datetime,
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    """Project a bounded subset of candidate rows (visible detail page or selected adoption samples) without full scan."""
    selected_set = frozenset(selected_refs)
    by_ref: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        ref = row["operation_ref"]
        origin, problems = project_instance_lineage(row)
        candidate = CalibrationCandidate(
            projections[ref],
            row["batch_id"],
            row["op_code"],
            row["source"],
            origin,
        )
        sample = review_sample(
            candidate,
            template=template,
            as_of=as_of,
            problems=problems,
            has_effective_pause=candidate.execution.has_effective_pause,
        )
        is_selected = ref in selected_set
        sample["selected"] = is_selected
        if origin is not None and sample["eligible"] and not is_selected:
            sample["exclusion_reasons"] = [issue("outside_recent_20", OUTSIDE_RECENT_MESSAGE)]
        by_ref[ref] = sample
    sample_revisions = [
        {
            "sample_ref": by_ref[ref]["sample_ref"],
            "sample_revision": by_ref[ref]["sample_revision"],
            "template_revision": by_ref[ref]["template_revision"],
            "report_revision_refs": by_ref[ref]["report_revision_refs"],
        }
        for ref in selected_refs
        if ref in by_ref
    ]
    return by_ref, sample_revisions
