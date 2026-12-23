"""Dashboard's existing viewing scope consumes the same tradeoff projection."""

from functools import partial

from core.services.workbench.facts.decision_metrics import metric_definitions, metric_delta
from core.services.workbench.facts.decision_read_models import build_changeover_metrics, task_bounds

from .decision_recommendation import RECOMMENDATION_VERSION, supporting_delivery_batch_refs
from .decision_tradeoffs import (
    aggregate_tradeoffs,
    batch_support,
    changeover_supports,
    collection_support,
    operation_support,
    resource_supports,
    tradeoff_entry,
)


def _arranged_bounds(source, side, operation_refs):
    """Each operation's task bounds on ``side`` from the arrangements the comparison already read
    (``comparison_rows``)."""
    key = "reference" if side == "reference" else source.selected_ref
    arranged, intervals = source.operation_arrangements(key), source.task_intervals(key)
    return {ref: task_bounds((arranged[ref],), intervals) for ref in operation_refs}


def _window_supports(source, definition, delta, scans, machine_supports, resource_windows):
    """A non-delivery difference's supports: the resources moving it, the changeovers behind a type changeover
    difference between the two sides' scans, else the first machine-changed operations."""
    key = source.selected_ref
    if definition["source"] == "archived_resource_calendar":
        before, after = resource_windows
        return resource_supports(source, key, definition, delta, before.__getitem__, after.__getitem__)
    if definition["key"] == "type_changeover_count":
        return changeover_supports(
            source, key, definition, delta, lambda side: scans[side].events(), partial(_arranged_bounds, source)
        )
    return machine_supports


def candidate_tradeoffs(
    source,
    batches,
    common,
    *,
    changeovers,
    machine_change_metrics,
    machine_change_evidence,
    resource_metrics,
    resource_windows,
):
    """``source`` is the dashboard's admission-official decision source, ``batches`` its delivery rows and ``common``
    the two sides' common completed delivery (``common_completed_delivery_over``).
    ``changeovers`` are the reference's and candidate's changeover scans the summary's ``changeovers`` count from,
    their type-change counts and events the type changeover difference reads; ``machine_change_metrics`` are the two
    sides' metrics the summary's ``machine_changes`` reads, ``machine_change_evidence`` the first changed operations'
    gantt locations; ``resource_metrics`` are the two sides' resource metrics of the same window facts as
    ``resource_common`` and ``resource_windows`` their window rows (``candidate_comparison._projection``). Every
    non-delivery entry keeps the scope its metrics were counted in; delivery compares the two sides' common completed
    batches. Supports are built the recommendation's way (``decision_tradeoffs``)."""
    key = source.selected_ref
    refs = common["common_completed_batch_refs"]
    common_set = set(refs)
    batch_deltas = [
        (row["batch_ref"], row["change_kinds"], row["delay_delta_hours"])
        for row in batches
        if row["batch_ref"] in common_set
    ]
    definitions = [
        item
        for item in metric_definitions()
        if item["group"] == "delivery"
        or item["source"] == "archived_resource_calendar"
        or item["key"] in ("type_changeover_count", "machine_change_count")
    ]
    machine_supports = [
        operation_support(source, key, ref, row_ref=row_ref, task_bounds=bounds, batch_ref=batch_ref, before=False)
        for ref, batch_ref, row_ref, bounds in machine_change_evidence
    ]
    scans = dict(zip(("reference", "selected"), changeovers))
    before_resources, after_resources = resource_metrics
    pairs = {
        **{name: (before_resources[name], after_resources[name]) for name in before_resources},
        "type_changeover_count": tuple(
            build_changeover_metrics(scan.summary())["type_changeover_count"] for scan in changeovers
        ),
        "machine_change_count": machine_change_metrics,
    }
    entries = []
    for definition in definitions:
        name = definition["key"]
        if definition["group"] == "delivery":
            scope, delta = "common_completed_batches", common["metric_deltas"][name]
            support = [
                batch_support(source, key, ref)
                for ref in supporting_delivery_batch_refs(batch_deltas, delta["direction"], name)
            ]
        else:
            previous, selected = pairs[name]
            delta = metric_delta(definition, selected, previous)
            support = _window_supports(source, definition, delta, scans, machine_supports, resource_windows)
            scope = selected["scope"]
        entries.append(
            tradeoff_entry(
                definition,
                delta,
                scope=scope,
                supporting_refs=support or [collection_support(source, key, definition)],
                compared_batch_refs=refs if definition["group"] == "delivery" else [],
            )
        )
    return {
        "recommendation_version": RECOMMENDATION_VERSION,
        "scope": "admission_selected_batches",
        **aggregate_tradeoffs(entries, definitions),
    }
