"""Request-local completed cohorts and remaining demand from archived facts."""

from functools import partial

from core.services.workbench.facts.common_completed_delivery import (
    common_completed_delivery_from_summaries,
    common_completed_delivery_with_comparability,
    empty_common_completed_delivery,
)
from core.services.workbench.facts.completion_scope import attach_remaining_operations, completion_groups
from core.services.workbench.facts.decision_preparation import preparation_work_items
from core.services.workbench.facts.preparation_projection import public_preparation_metrics


class DecisionCompletion:
    def __init__(self, source):
        self.source, self._delivery, self._scopes, self._remaining = source, {}, {}, {}
        self._projections, self._common = {}, {}

    def delivery(self, key):
        key = self.source.computation_key(key)
        if key not in self._delivery:
            self._delivery[key] = self.source.delivery(key)
        return self._delivery[key]

    def scope(self, key, *, details=False):
        """``key``'s saved completion summary, or with ``details`` the same summary whose remaining batches each list
        their pending operations (``attach_remaining_operations``). The work rows are read only when a batch remains;
        without one the details are the summary itself."""
        key = self.source.computation_key(key)
        cache_key = key, details
        if cache_key not in self._scopes:
            if not details:
                self._scopes[cache_key] = self.source.saved_projection(key, "completion")
            else:
                summary = self.scope(key)
                if summary["remaining_batches"]:
                    remaining_batch_refs = {batch["batch_ref"] for batch in summary["remaining_batches"]}
                    self._scopes[cache_key] = attach_remaining_operations(
                        summary, self.work_items(key, batch_refs=remaining_batch_refs)
                    )
                else:
                    self._scopes[cache_key] = summary
        return self._scopes[cache_key]

    def work_items(self, key, *, batch_refs):
        """``key``'s unarranged preparation rows joined to their labels and dispositions (``preparation_work_items``),
        read for the one details scope that expands them."""
        source = self.source
        available = source.arrangement_available(key)
        return preparation_work_items(
            source.facts,
            source.preparation.rows(key),
            source.disposition,
            available=available,
            batch_refs=batch_refs,
        )

    def groups(self, candidates):
        rows = [
            {"candidate_ref": row["candidate_ref"], "completion_scope": self.scope(row["candidate_ref"])}
            for row in candidates
        ]
        return completion_groups(rows)

    def remaining_batches(self, key):
        if key not in self._remaining:
            self._remaining[key] = {row["batch_ref"]: row for row in self.scope(key)["remaining_batches"]}
        return self._remaining[key]

    def common_refs(self, key):
        """The batches both the reference and ``key`` schedule completely, read from their saved completion scopes
        alone: a materialization may ask it."""
        if self.source.baseline["state"] != "available":
            return []
        ref_complete = self.scope("reference")["complete_batch_refs"]
        return sorted(set(ref_complete) & set(self.scope(key)["complete_batch_refs"]))

    def _common_projection(self, key):
        """How ``common`` projects ``key``'s cohort, its sides read once here: over the whole admission from both
        sides' archived summaries, covered batches and the pair's comparability; over a partial cohort from both
        sides' saved delivery rows of it and each batch's comparability."""
        key = self.source.computation_key(key)
        if key not in self._projections:
            source, refs = self.source, self.common_refs(key)
            if not refs:
                self._projections[key] = empty_common_completed_delivery
            elif len(refs) == len(source.batch_refs):
                self._projections[key] = partial(
                    common_completed_delivery_from_summaries,
                    refs,
                    source.side_delivery_summary("reference"),
                    source.side_delivery_summary(key),
                    old_covered_refs=source.delivery_covered_batch_refs("reference"),
                    new_covered_refs=source.delivery_covered_batch_refs(key),
                    comparable=source.pair_impact_aggregate(key)["all_comparable"],
                )
            else:
                self._projections[key] = partial(
                    common_completed_delivery_with_comparability,
                    source.side_delivery_rows("reference", refs),
                    source.side_delivery_rows(key, refs),
                    source.pair_comparable_by_refs(key, refs),
                )
        return self._projections[key]

    def materialize_common(self, key) -> None:
        """Read what ``common`` projects for ``key`` (``_common_projection``)."""
        self._common_projection(key)

    def common(self, key):
        """``key``'s common completed delivery against the reference. A partial cohort is summarized in the kernel,
        so only a projection asks it, after ``materialize_common`` read its sides."""
        key = self.source.computation_key(key)
        if key not in self._common:
            self._common[key] = self._common_projection(key)()
        return self._common[key]

    def delivery_comparable(self, key) -> bool:
        pair_agg = self.source.pair_impact_aggregate(self.source.computation_key(key))
        return True if pair_agg is None else pair_agg["all_comparable"]


def compact_completion(value, drill):
    names = (
        ("complete", "complete_batch_refs"),
        ("closed_out", "closed_out_batch_refs"),
        ("incomplete", "incomplete_batch_refs"),
        ("ordinary_incomplete", "ordinary_incomplete_batch_refs"),
        ("deferred", "deferred_batch_refs"),
        ("unknown", "unknown_batch_refs"),
    )
    unplanned = len(value["unplanned_operation_refs"])
    deferred = len(value["deferred_operation_refs"])
    return {
        "scope": "full_admission",
        "state": value["state"],
        "source_available": True,
        **{name + "_batch_count": len(value[key]) for name, key in names},
        "unplanned_operation_count": unplanned,
        "deferred_operation_count": deferred,
        "remaining_work": {
            "metrics": public_preparation_metrics(value["remaining_work"]["metrics"]),
            "operation_count": unplanned + deferred,
            "unplanned_operation_count": unplanned,
            "deferred_operation_count": deferred,
        },
        "drill": drill,
    }
