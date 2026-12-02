"""Request-local completed cohorts and remaining demand from archived facts."""

from core.services.workbench.facts.common_completed_delivery import common_completed_delivery_from_maps
from core.services.workbench.facts.completion_scope import attach_remaining_operations, completion_groups
from core.services.workbench.facts.decision_preparation import preparation_work_items
from core.services.workbench.facts.delivery_projection import delivery_pair_comparable
from core.services.workbench.facts.preparation_projection import public_preparation_metrics


class DecisionCompletion:
    def __init__(self, source):
        self.source, self._delivery, self._scopes, self._remaining = source, {}, {}, {}
        self._work = {}
        self._delivery_by_batch = {}
        self._common = {}
        self._delivery_comparable = {}

    def delivery(self, key):
        key = self.source.computation_key(key)
        if key not in self._delivery:
            self._delivery[key] = self.source.delivery(key)
        return self._delivery[key]

    def delivery_by_batch(self, key):
        key = self.source.computation_key(key)
        if key not in self._delivery_by_batch:
            self._delivery_by_batch[key] = {row["batch_ref"]: row for row in self.delivery(key)}
        return self._delivery_by_batch[key]

    def scope(self, key, *, details=False):
        key = self.source.computation_key(key)
        cache_key = key, details
        if cache_key not in self._scopes:
            self._scopes[cache_key] = (attach_remaining_operations(self.scope(key), self.work_items(key)) if details
                                       else self.source.saved_projection(key, "completion"))
        return self._scopes[cache_key]

    def work_items(self, key):
        if key not in self._work:
            source = self.source
            available = source.arrangement_available(key)
            self._work[key] = preparation_work_items(source.facts, source.preparation.rows(key), source.disposition,
                available=available, labels=source.preparation.labels if available else None)
        return self._work[key]

    def groups(self, candidates):
        rows = [{"candidate_ref": row["candidate_ref"], "completion_scope": self.scope(row["candidate_ref"])} for row in candidates]
        return completion_groups(rows)

    def remaining_batches(self, key):
        if key not in self._remaining:
            self._remaining[key] = {row["batch_ref"]: row for row in self.scope(key)["remaining_batches"]}
        return self._remaining[key]

    def common(self, key):
        key = self.source.computation_key(key)
        if key not in self._common:
            self._common[key] = common_completed_delivery_from_maps(
                self.delivery_by_batch("reference"), self.delivery_by_batch(key)
            )
        return self._common[key]

    def delivery_comparable(self, key) -> bool:
        if self.source.baseline["state"] != "available":
            return True
        key = self.source.computation_key(key)
        if key not in self._delivery_comparable:
            if key == self.source.computation_key("reference"):
                self._delivery_comparable[key] = True
            else:
                old, new = self.delivery_by_batch("reference"), self.delivery_by_batch(key)
                self._delivery_comparable[key] = all(
                    ref in old and ref in new and delivery_pair_comparable(old[ref], new[ref])
                    for ref in set(old) | set(new)
                )
        return self._delivery_comparable[key]


def compact_completion(value, drill):
    names = (("complete", "complete_batch_refs"), ("closed_out", "closed_out_batch_refs"),
             ("incomplete", "incomplete_batch_refs"),
             ("ordinary_incomplete", "ordinary_incomplete_batch_refs"), ("deferred", "deferred_batch_refs"),
             ("unknown", "unknown_batch_refs"))
    unplanned = len(value["unplanned_operation_refs"])
    deferred = len(value["deferred_operation_refs"])
    return {"scope": "full_admission", "state": value["state"], "source_available": True,
            **{name + "_batch_count": len(value[key]) for name, key in names},
            "unplanned_operation_count": unplanned,
            "deferred_operation_count": deferred,
            "remaining_work": {"metrics": public_preparation_metrics(value["remaining_work"]["metrics"]),
                "operation_count": unplanned + deferred,
                "unplanned_operation_count": unplanned,
                "deferred_operation_count": deferred}, "drill": drill}


def compact_common(value):
    refs, pair = value["common_completed_batch_refs"], value["common_delivery"]
    state = "unavailable" if not refs else pair["after"]["state"] if pair["before"]["state"] == pair["after"]["state"] else "partial"
    return {"scope": "common_completed_batches", "state": state, "batch_count": len(refs),
            "before": pair["before"], "after": pair["after"],
            "delay_delta_hours": pair["delay_delta_hours"], "overdue_delta_count": pair["overdue_delta_count"]}
