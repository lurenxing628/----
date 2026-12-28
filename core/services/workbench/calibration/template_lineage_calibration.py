"""One evaluation per instance and one sample group per exact template identity."""

from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple

from core.models.workbench_calibration import CalibrationCandidate, issue

from .method import (
    OUTSIDE_RECENT_MESSAGE,
    CalibrationSuggestion,
    SampleAccumulator,
    build_suggestion_record,
)
from .samples import (
    project_instance_lineage,
    review_sample,
    review_state_sample,
)


class CalibrationEvaluation(NamedTuple):
    """Immutable evaluated state calibration facts without cross-request sample maps or cell caches."""

    rows: Tuple[CalibrationSuggestion, ...]
    max_confirmed_finish: Optional[datetime]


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
        self.max_confirmed_finish: Optional[datetime] = None

    def add_chunk(self, rows: Iterable[Dict[str, Any]]) -> None:
        by_ref = self._by_ref
        as_of = self.as_of
        linked = self._linked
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
            template_ref = lineage.template_operation_ref
            acc = linked.get(template_ref)
            if acc is None:
                acc = linked[template_ref] = SampleAccumulator()
            acc.add(outcome)
        self.max_confirmed_finish = max_cf

    def finalize(self) -> CalibrationEvaluation:
        intern = _make_value_interner()
        empty_summary = SampleAccumulator().summarize(intern=intern)
        suggestions: List[CalibrationSuggestion] = []
        for template in self.templates:
            acc = self._linked.get(template.operation_ref)
            summary = empty_summary if acc is None else acc.summarize(intern=intern)
            suggestions.append(build_suggestion_record(template, summary, intern=intern))

        return CalibrationEvaluation(
            rows=tuple(suggestions),
            max_confirmed_finish=self.max_confirmed_finish,
        )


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
        if sample["eligible"] and not is_selected:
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
