"""Dashboard's existing viewing scope consumes the same tradeoff projection."""

from core.services.workbench.facts.common_completed_delivery import common_completed_delivery_with_comparability
from core.services.workbench.facts.decision_metrics import (
    delivery_metric_values,
    metric_definitions,
    metric_delta,
    metric_value,
)

from .decision_recommendation import RECOMMENDATION_VERSION, supporting_delivery_batch_refs
from .decision_tradeoffs import aggregate_tradeoffs, tradeoff_entry


def candidate_tradeoffs(data, before_by_ref, after_by_ref, comparable_by_ref, *, changeover_metrics,
                        machine_change_metrics):
    """``changeover_metrics`` and ``machine_change_metrics`` are the reference's and candidate's metric pairs the
    summary's ``changeovers`` and ``machine_changes`` read (``candidate_comparison._projection``)."""
    candidate_ref, run_ref = data["candidate"]["candidate_ref"], data["generation"]["run_ref"]
    common = common_completed_delivery_with_comparability(before_by_ref, after_by_ref, comparable_by_ref)
    refs, pair = common["common_completed_batch_refs"], common["common_delivery"]
    common_set = set(refs)
    common_comparable = common["comparable"]
    covered_refs = common["covered_batch_refs"]
    batch_deltas = [
        (row["batch_ref"], row["before"], row["after"], row)
        for row in data["batches"]
        if row["batch_ref"] in common_set
    ]
    delivery_values = {
        side: delivery_metric_values(pair[side], covered_refs=covered_refs[side])
        for side in ("before", "after")
    }
    definitions = [item for item in metric_definitions() if item["group"] == "delivery" or item["source"] == "archived_resource_calendar"
                   or item["key"] in ("type_changeover_count", "machine_change_count")]
    entries = []
    resource_support = {
        kind: [{"kind": "resource", "ref": row["resource_ref"],
                "query": {"resource_kind": kind, "resource_ref": row["resource_ref"]}, "tab": "resources"}
               for row in data["resources"] if row["kind"] == kind and row["delta"] is not None and row["delta"] != 0][:3]
        for kind in ("machine", "operator")
    }
    for definition in definitions:
        name, scope, support = definition["key"], definition["scope"], []
        if definition["group"] == "delivery":
            scope = "common_completed_batches"
            previous, selected = delivery_values["before"][name], delivery_values["after"][name]
        elif definition["source"] == "archived_resource_calendar":
            kind, field = name.split("_", 1)
            values = [data["resource_common"][side][kind] for side in ("before", "after")]
            previous, selected = [metric_value(row[field], total=row["resource_count"], unknown=int(row[field] is None),
                                                scope=scope, metric_version=definition["metric_version"], member_unit=kind) for row in values]
            support = resource_support[kind]
        elif name == "type_changeover_count":
            previous, selected = changeover_metrics
        else:
            previous, selected = machine_change_metrics
            support = [{"kind": "operation", "ref": ref, "query": {"operation_ref": ref}, "tab": "operations"}
                       for ref in data["machine_changes"]["operation_refs"][:3]]
        delta = metric_delta(
            definition,
            selected,
            previous,
            delivery_comparable=common_comparable if definition["group"] == "delivery" else True,
        )
        if definition["group"] == "delivery":
            delta.update(common["delta_overrides"])
            support = [
                {"kind": "batch", "ref": ref, "query": {"batch_ref": ref}, "tab": "batches"}
                for ref in supporting_delivery_batch_refs(batch_deltas, delta["direction"], name)
            ]
        elif delta["state"] == "unavailable":
            # The recommendation's tradeoffs' rule: an unknown difference names why the candidate's value is unknown.
            delta["reason"] = selected["reason"]
        tab = "batches" if definition["group"] == "delivery" else "resources" if definition["group"] == "resources" else "changeovers" if name == "type_changeover_count" else "operations"
        support = support or [{"kind": "collection", "ref": None, "query": {}, "tab": tab}]
        supporting_refs = [{"kind": row["kind"], "ref": row["ref"], "candidate_ref": candidate_ref,
            "drill": {"run_ref": run_ref, "candidate_ref": candidate_ref, "selected_candidate_ref": candidate_ref,
                "comparison_mode": "admission_official", "reference_candidate_ref": None,
                "range_start": data["time_scope"]["range_start"], "range_end": data["time_scope"]["range_end"],
                "resource_view": "selected_batches", "comparison_tab": row["tab"], "detail_query": row["query"]}}
            for row in support]
        entries.append(tradeoff_entry(definition, delta, scope=scope, supporting_refs=supporting_refs,
                                      compared_batch_refs=refs if definition["group"] == "delivery" else []))
    return {"recommendation_version": RECOMMENDATION_VERSION, "scope": "admission_selected_batches", **aggregate_tradeoffs(entries, definitions)}
