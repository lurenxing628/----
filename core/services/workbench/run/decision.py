"""All same-run candidates under one admission archive and one viewing reference."""

from typing import AbstractSet, NamedTuple, Optional

from core.models.enums import PlanImpactReferenceKind
from core.services.workbench.facts.decision_metrics import (
    COVERAGE_MEMBER_FIELDS,
    METRIC_DEFINITIONS_BY_KEY,
    metric_definitions,
    metric_delta,
    metric_value,
    unavailable_operation_change_metrics,
)
from core.services.workbench.facts.decision_read_models import ALL_RESOURCE_METRIC_KEYS
from core.services.workbench.facts.plan_impacts import impact_attribution
from core.services.workbench.facts.preparation_projection import public_preparation_metric

from .decision_recommendation import recommendation
from .decision_session import DecisionLoad, decision_snapshot_scope, decision_source, sealed_load
from .decision_source import STABILITY_METRIC_KEYS, AdmittedDecisionQuery

CORE_METRIC_KEYS = (
    "expected_operation_count",
    "scheduled_operation_count",
    "unplanned_operation_count",
    "deferred_operation_count",
    "overdue_count",
    "total_tardiness_hours",
    "makespan_hours",
    "weighted_tardiness_hours",
    "elapsed_seconds",
    "changeover_count",
    "machine_used_count",
    "operator_used_count",
    "machine_busy_hours_total",
    "operator_busy_hours_total",
    "machine_util_avg",
    "operator_util_avg",
)
# The coverage the summary keeps for its candidates and its baseline.
CORE_COVERAGE = ("schedulable", "delivery")


def operation_change_metrics_from_sql(source, candidate_ref):
    counts = source.pair_impact_aggregate(candidate_ref)
    if counts is None:
        # 与选侧 SQL 对比同一口径：只数受理时仍在计划里的工序，整批结案退出的不计。
        # 仅有候选的运行进入此处，同次候选模式必有可用基准；不可用只发生在排产时无正式计划。
        return unavailable_operation_change_metrics(source.active_operation_refs)
    return {
        key: metric_value(counts[column], total=counts["total"], member_unit="operation")
        for key, column in (("changed_operation_count", "changed"), ("machine_change_count", "machines"))
    }


def load_run_decision(conn, run_ref, *, bind_snapshot, admitted_query: AdmittedDecisionQuery) -> DecisionLoad:
    source, snapshot = _bound_source(conn, run_ref, bind_snapshot, admitted_query)
    materialize_overview(source)
    return sealed_load(source, snapshot, decision_overview)


def load_run_decision_summary(conn, run_ref, *, bind_snapshot, admitted_query: AdmittedDecisionQuery) -> DecisionLoad:
    source, snapshot = _bound_source(conn, run_ref, bind_snapshot, admitted_query)
    materialize_summary(source)
    return sealed_load(source, snapshot, decision_summary)


def _bound_source(conn, run_ref, bind_snapshot, admitted_query: AdmittedDecisionQuery):
    source = decision_source(conn, run_ref, admitted_query=admitted_query)
    source.preload_official()
    return source, bind_snapshot(decision_snapshot_scope(source), source.state())


def _core_candidates(source, *, include_evaluations: bool = True):
    return [
        source.saved_candidate(row["candidate_ref"], include_evaluations=include_evaluations) for row in source.rows
    ]


class _MetricNeeds(NamedTuple):
    """What one enrichment measures beyond the saved core metrics."""

    wanted: Optional[AbstractSet[str]]
    resource_keys: AbstractSet[str]
    preparation: bool
    changeovers: bool
    changes: bool


def _metric_needs(metric_keys) -> _MetricNeeds:
    """What enriching ``metric_keys`` (None: every metric) measures."""
    wanted = None if metric_keys is None else set(metric_keys)
    definitions = METRIC_DEFINITIONS_BY_KEY if wanted is not None else {}
    return _MetricNeeds(
        wanted,
        ALL_RESOURCE_METRIC_KEYS if wanted is None else (wanted & ALL_RESOURCE_METRIC_KEYS),
        wanted is None
        or any(definitions[key]["source"] == "runtime_operation_effort" for key in wanted if key in definitions),
        wanted is None or bool({"type_changeover_count", "changed_machine_count"} & wanted),
        wanted is None or bool({"changed_operation_count", "machine_change_count"} & wanted),
    )


def materialize_enriched(source, keys, *, metric_keys=None) -> None:
    """Read what ``_enriched_candidates`` and ``_enriched_reference`` measure ``keys`` from."""
    needs = _metric_needs(metric_keys)
    if needs.resource_keys:
        source.resources.materialize(keys)
    for key in keys:
        if needs.preparation:
            source.materialize_projection(key, "preparation")
        if needs.changeovers:
            source.materialize_changeovers(key)
    if needs.changes:
        for candidate_ref in {source.computation_key(key) for key in keys} - {"reference"}:
            source.pair_impact_aggregate(candidate_ref)


def _materialize_deltas(source) -> None:
    """Read each candidate's delivery comparability its delivery deltas read (``_compute_deltas``)."""
    for row in source.rows:
        source.pair_impact_aggregate(row["candidate_ref"])


def materialize_recommendation(source) -> None:
    """Read what ``recommendation`` reads for the saved recommended candidate beyond its enriched metrics: its
    completion, the common completed cohort with its impacts, the operations backing its stability/remaining/changeover
    differences, both sides' resource windows and the readable business labels every support target carries."""
    key = source.basis["selected_candidate_ref"]
    if key is None:
        return
    source.materialize_projection(key, "completion")
    remaining = source.completion.scope(key)
    op_refs = (
        set(remaining["unplanned_operation_refs"][:3])
        | set(remaining["deferred_operation_refs"][:3])
        | set((remaining["unplanned_operation_refs"] + remaining["deferred_operation_refs"])[:3])
    )
    if source.baseline["state"] == "available":
        common_refs = source.completion.common_refs(key)
        # 先读共同排齐批次的影响行：部分共同排齐时逐批可比性直接取自它们（``pair_comparable_by_refs``）。
        source.impacts_by_batch_refs(key, common_refs)
        source.completion.materialize_common(key)
        if common_refs:
            _ = source.batch_labels
        if source.computation_key(key) != source.computation_key("reference"):
            for metric in STABILITY_METRIC_KEYS:
                op_refs.update(ref for ref, _, _ in source.supporting_operation_rows(key, metric))
        source.resources.materialize_windows(["reference", key])
        for side_key in ("reference", key):
            if source.arrangement_available(side_key):
                op_refs.update(
                    row["operation_ref"]
                    for row in source.occupancy(side_key)[0]
                    if row["operation_ref"] in source.operation_refs
                )
        res_refs = {row["ref"] for row in source.resource_catalog} | set(source.occupied_machines)
        if res_refs:
            source.resource_business_codes(res_refs)
    if op_refs:
        source.operation_labels(op_refs)


def materialize_overview(source) -> None:
    """Read what ``decision_overview`` projects beyond the saved summaries."""
    materialize_enriched(source, ["reference"] + [row["candidate_ref"] for row in source.rows])
    _materialize_deltas(source)
    materialize_recommendation(source)


def materialize_summary(source) -> None:
    """Read what ``decision_summary`` projects beyond the saved summaries."""
    _materialize_deltas(source)
    selected = source.basis["selected_candidate_ref"]
    if selected is not None:
        materialize_enriched(source, [selected, "reference"])
        materialize_recommendation(source)


def _enriched_candidates(source, candidates, keys, *, metric_keys=None):
    names = {source.computation_key(key) for key in keys}
    needs = _metric_needs(metric_keys)
    resource_keys = needs.resource_keys
    if resource_keys:
        source.resources.prepare_keys(keys, metric_keys=resource_keys)
    result = {}
    for candidate in candidates:
        key = candidate["candidate_ref"]
        if key not in names:
            continue
        candidate = {**candidate, "metrics": dict(candidate["metrics"]), "coverage": dict(candidate["coverage"])}
        if resource_keys:
            candidate["metrics"].update(source.resources.metrics(key, keys=resource_keys))
            candidate["coverage"]["resources"] = (
                source.resources.overview_coverage(key)
                if needs.wanted is None
                else {kind: source.resources.summary(key, kind) for kind in ("machine", "operator")}
            )
        if needs.preparation:
            candidate["metrics"].update(source.preparation.metrics(key))
            if needs.wanted is None:
                candidate["coverage"]["preparation"] = source.preparation.public_coverage(key)
        if needs.changeovers:
            candidate["metrics"].update(source.changeovers.metrics(key))
        if needs.changes:
            candidate["metrics"].update(operation_change_metrics_from_sql(source, key))
        result[key] = candidate
    return result


def _reference_metrics(source, candidates, *, metric_keys=None):
    reference_candidate = next((row for row in candidates if row["candidate_ref"] == source.reference_ref), None)
    if source.comparison_mode == "admission_official":
        saved = source.official["core_metrics"]
        raw_metrics = (
            saved if metric_keys is None else {key: value for key, value in saved.items() if key in metric_keys}
        )
        return source.memberships.expand(raw_metrics), source.memberships.expand(source.official["coverage"])
    previous = reference_candidate["metrics"] if reference_candidate else {}
    before_coverage = (
        reference_candidate["coverage"] if reference_candidate else {"schedulable": {"state": "unavailable"}}
    )
    return previous, before_coverage


def _enriched_reference(source, previous, before_coverage, candidates):
    reference_candidate = candidates.get(source.computation_key("reference"))
    if reference_candidate is not None:
        return reference_candidate["metrics"], reference_candidate["coverage"]
    previous, before_coverage = dict(previous), dict(before_coverage)
    previous.update(source.resources.metrics("reference", keys=ALL_RESOURCE_METRIC_KEYS))
    previous.update(source.preparation.metrics("reference"))
    previous.update(source.changeovers.metrics("reference"))
    before_coverage["resources"] = source.resources.overview_coverage("reference")
    before_coverage["preparation"] = source.preparation.public_coverage("reference")
    return previous, before_coverage


def _reference_operation_refs(source):
    return (
        source.scheduled_refs("reference")
        if source.comparison_mode == "admission_official" or source.reference_ref
        else set()
    )


def _compute_deltas(
    source,
    candidate,
    previous,
    definitions,
    *,
    before_refs=None,
    active_refs=None,
    before_makespan_refs=None,
    existing=None,
):
    ref = candidate["candidate_ref"]
    metrics = candidate["metrics"]
    need_work = any(d["key"] == "changeover_count" and d["key"] in metrics for d in definitions)
    need_makespan = any(d["key"] == "makespan_hours" and d["key"] in metrics for d in definitions)
    need_delivery = any(d["group"] == "delivery" and d["key"] in metrics for d in definitions)
    same_side = source.computation_key(ref) == source.computation_key("reference")
    if same_side:
        same_work = True
        same_makespan = True
    else:
        after_refs = source.scheduled_refs(ref) if (need_work or need_makespan) else None
        same_work = after_refs == before_refs if need_work else True
        same_makespan = (
            (after_refs & active_refs) == before_makespan_refs
            if need_makespan and after_refs is not None and active_refs is not None
            else True
        )
    same_delivery = source.completion.delivery_comparable(ref) if need_delivery else True
    deltas = dict(existing) if existing is not None else {}
    for definition in definitions:
        key = definition["key"]
        if key in metrics:
            deltas[key] = metric_delta(
                definition,
                metrics[key],
                previous[key],
                work_scope_comparable=same_work,
                makespan_comparable=same_makespan,
                delivery_comparable=same_delivery,
            )
    return deltas


def _set_deltas(source, candidates, previous, definitions):
    need_work = any(d["key"] == "changeover_count" for d in definitions)
    need_makespan = any(d["key"] == "makespan_hours" for d in definitions)
    ref_key = source.computation_key("reference")
    need_compare = (need_work or need_makespan) and any(
        source.computation_key(candidate["candidate_ref"]) != ref_key for candidate in candidates
    )
    before_refs = _reference_operation_refs(source) if need_compare else None
    active_refs = source.active_operation_refs if (need_makespan and need_compare) else None
    before_makespan_refs = before_refs & active_refs if (before_refs is not None and active_refs is not None) else None
    for candidate in candidates:
        candidate["deltas"] = _compute_deltas(
            source,
            candidate,
            previous,
            definitions,
            before_refs=before_refs,
            active_refs=active_refs,
            before_makespan_refs=before_makespan_refs,
        )


def _public_metrics(values):
    """The metrics' public shape: member reference lists stripped; the preparation metrics' whole microseconds become
    hours here once (``public_preparation_metric``)."""
    return {
        key: public_preparation_metric(item)
        if METRIC_DEFINITIONS_BY_KEY[key]["source"] == "runtime_operation_effort"
        else {field: value for field, value in item.items() if field not in COVERAGE_MEMBER_FIELDS}
        for key, item in values.items()
    }


def _reference_attributions(source, candidates, selected):
    """Attribution kind for each reference option in the comparison selector."""
    official_identity = source.context["official_members"]["identity"]
    official_available = official_identity["state"] == "available"
    selected_ref = None if selected is None else selected["candidate_ref"]
    selected_role = None if selected is None else selected["strategy_role"]
    result = {
        "admission_official": impact_attribution(
            strategy_role=selected_role,
            target_ref=selected_ref,
            reference_kind=(
                PlanImpactReferenceKind.OFFICIAL_PLAN.value
                if official_available
                else PlanImpactReferenceKind.NONE.value
            ),
            reference_ref=official_identity["plan_ref"] if official_available else "",
        )
    }
    for row in candidates:
        ref = row["candidate_ref"]
        result[ref] = impact_attribution(
            strategy_role=selected_role,
            target_ref=selected_ref,
            reference_kind=PlanImpactReferenceKind.RUN_CANDIDATE.value,
            reference_ref=ref,
        )
    return result


def _replan_input(source):
    raw = source.input
    return {
        **raw,
        "batch_refs": list(raw["batch_refs"]),
        **({"hold_window": dict(raw["hold_window"])} if isinstance(raw.get("hold_window"), dict) else {}),
    }


def _overview_data(source, candidates, previous, before_coverage, definitions, recommendation_candidates):
    selected = next((row for row in candidates if row["candidate_ref"] == source.selected_ref), None)
    for candidate in candidates:
        candidate["metrics"] = _public_metrics(candidate["metrics"])
    return {
        "run": source.run,
        "scope": source.scope,
        "replan_input": _replan_input(source),
        "capture_ref": source.run["run_ref"],
        "catalog_complete": source.finished,
        "metric_definitions": definitions,
        "candidates": candidates,
        "selection_basis": source.basis,
        "reference_attributions": _reference_attributions(source, candidates, selected),
        "recommendation": recommendation(source, recommendation_candidates, definitions),
        "difference_summary": _difference_summary(selected, previous, definitions),
        "baseline": {**source.baseline, "metrics": _public_metrics(previous), "coverage": before_coverage},
        "resource_cohort": source.resource_cohort,
    }


def decision_overview(source):
    definitions = metric_definitions()
    core = _core_candidates(source)
    enriched = _enriched_candidates(source, core, ["reference"] + [row["candidate_ref"] for row in core])
    candidates = [enriched[row["candidate_ref"]] for row in core]
    previous, before_coverage = _reference_metrics(source, candidates)
    previous, before_coverage = _enriched_reference(source, previous, before_coverage, enriched)
    _set_deltas(source, candidates, previous, definitions)
    return _overview_data(source, candidates, previous, before_coverage, definitions, candidates)


def decision_history_candidate(source, *, metric_keys):
    """Project one history event against the same all-candidate resource cohort."""
    candidate = source.saved_candidate(source.selected_ref, include_evaluations=False, metric_keys=metric_keys)
    candidates = _enriched_candidates(source, [candidate], [source.selected_ref], metric_keys=metric_keys)
    selected = candidates[source.selected_ref]
    return {"candidates": [selected], "resource_cohort": source.resource_cohort}


def decision_summary(source):
    definitions = metric_definitions()
    candidates = _core_candidates(source, include_evaluations=False)
    selected = next((row for row in candidates if row["candidate_ref"] == source.basis["selected_candidate_ref"]), None)
    previous, before_coverage = _reference_metrics(
        source, candidates, metric_keys=None if selected is not None else CORE_METRIC_KEYS
    )
    core_previous = {key: value for key, value in previous.items() if key in CORE_METRIC_KEYS}
    core_coverage = {key: before_coverage[key] for key in CORE_COVERAGE if key in before_coverage}
    core_key_set = set(CORE_METRIC_KEYS)
    core_definitions = [d for d in definitions if d["key"] in core_key_set]
    _set_deltas(source, candidates, core_previous, core_definitions)
    recommendation_candidates = []
    if selected is not None:
        enriched = _enriched_candidates(source, candidates, [selected["candidate_ref"], "reference"])
        full_previous, _ = _enriched_reference(source, previous, before_coverage, enriched)
        recommended = enriched[selected["candidate_ref"]]
        extra_definitions = [d for d in definitions if d["key"] not in core_key_set]
        recommended["deltas"] = _compute_deltas(
            source,
            recommended,
            full_previous,
            extra_definitions,
            existing=selected["deltas"],
        )
        recommendation_candidates = [recommended]
    return _overview_data(source, candidates, core_previous, core_coverage, definitions, recommendation_candidates)


_DIFFERENCE_COVERAGE_FIELDS = ("state", "scope", "known_subtotal", "known_count", "unknown_count", "total_count")


def _difference_coverage(item):
    """One side's coverage of a metric; a side with no value of it (no reference, no selected candidate) covers nothing."""
    return {field: None if item is None else item[field] for field in _DIFFERENCE_COVERAGE_FIELDS}


def _difference_summary(selected, previous, definitions):
    """``previous`` holds these metrics unless there is no reference to view: a candidate comparison of a run
    without candidates."""
    definitions = {row["key"]: row for row in definitions}
    items = []
    for key in ("overdue_count", "total_tardiness_hours", "makespan_hours"):
        definition = definitions[key]
        before, after = previous.get(key), selected["metrics"][key] if selected else None
        delta = (
            selected["deltas"][key]
            if selected
            else {
                "value": None,
                "state": "unavailable",
                "direction": "neutral",
                "reference_value": None if before is None else before["value"],
                "selected_value": None,
            }
        )
        items.append(
            {
                **{field: definition[field] for field in ("key", "label", "unit", "precision", "scope")},
                **delta,
                "reference_coverage": _difference_coverage(before),
                "selected_coverage": _difference_coverage(after),
            }
        )
    return {"scope": "full_admission", "items": items}
