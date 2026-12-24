"""Fixed saved recommendation with current-reference business tradeoffs."""

from core.models.content import read_stored_json
from core.services.workbench.facts.decision_read_models import us_bounds
from core.services.workbench.facts.resource_pressure import DEFAULT_PRESSURE_THRESHOLD

from .decision_completion import compact_completion
from .decision_tradeoffs import (
    aggregate_tradeoffs,
    batch_support,
    changeover_supports,
    collection_support,
    detail_drill,
    detail_support,
    format_operation_label,
    operation_support,
    resource_supports,
    tradeoff_entry,
)

RECOMMENDATION_VERSION = "decision-recommendation-v1"


def supporting_delivery_batch_refs(batch_deltas, direction, metric):
    """Select up to 3 comparable common-delivery batches moving in ``direction`` for ``metric``. Each of
    ``batch_deltas`` is ``(batch_ref, change_kinds, delay_delta)``: only the sign of the delay change is read, so it
    is the impact bill's microseconds or the public hours alike."""
    if direction not in ("better", "worse"):
        return []
    result = []
    for ref, change_kinds, delay_delta in batch_deltas:
        if "unknown" in change_kinds:
            continue
        if metric == "total_tardiness_hours":
            number = delay_delta
        elif "new_overdue" in change_kinds:
            number = 1
        elif "relieved_overdue" in change_kinds:
            number = -1
        else:
            number = 0
        if number is not None and number != 0 and (number < 0) == (direction == "better"):
            result.append(ref)
            if len(result) == 3:
                break
    return result


class RecommendationSupport:
    def __init__(self, source, candidate_ref):
        self.source, self.key = source, candidate_ref
        self._batches = None
        self._effort_support = None
        self._measured_kinds = set()

    def _side(self, side):
        """The source key of a support side: the reference, or the recommended candidate."""
        return "reference" if side == "reference" else self.key

    def _resource_window(self, side, kind, ref):
        """``ref``'s default-line window on ``side``: the first window a support of ``kind`` reads measures every
        common-catalog resource of that kind on both compared sides in one pass (``prepare_windows``)."""
        engine = self.source.resources
        if kind not in self._measured_kinds:
            engine.prepare_windows(
                ["reference", self.key],
                [row for row in engine.resources if row["kind"] == kind],
                DEFAULT_PRESSURE_THRESHOLD,
            )
            self._measured_kinds.add(kind)
        return engine.window_row(side, ref)

    def _changeover_events(self, side):
        return self.source.changeovers.events(self._side(side))

    def _changeover_bounds(self, side, operation_refs):
        """Each changeover's next operation's drill bounds on ``side``: its occupied row's in the side's saved
        occupancy, as the changeover details give them (``DecisionChangeovers``)."""
        occupancy = self.source.side_occupancy(self._side(side))
        return {ref: occupancy.row(ref)["bounds"] for ref in operation_refs}

    def batches(self, direction, metric):
        if direction not in ("better", "worse"):
            return []
        source, key = self.source, self.key
        if self._batches is None:
            common_refs = source.completion.common_refs(key)
            impacts = source.impacts_by_batch_refs(key, common_refs)
            self._batches = [
                (ref, impacts[ref]["details"]["change_kinds"], impacts[ref]["details"]["delay_delta_us"])
                for ref in common_refs
            ]
        return [
            batch_support(source, key, ref) for ref in supporting_delivery_batch_refs(self._batches, direction, metric)
        ]

    def operations(self, metric):
        source, key = self.source, self.key
        if source.baseline["state"] != "available":
            return []
        if source.computation_key(key) == source.computation_key("reference"):
            return []
        # Saved operation comparison rows supporting the ``WorkbenchPlanImpacts`` change metrics.
        result = []
        for ref, selected, arr_json in source.supporting_operation_rows(key, metric):
            arr = read_stored_json(arr_json, dict)
            result.append(
                operation_support(
                    source,
                    key,
                    ref,
                    row_ref=arr["segment"]["row_ref"],
                    task_bounds=us_bounds(arr["bounds_us"]),
                    batch_ref=source.operation_batch_ref(ref),
                    before=not selected,
                )
            )
        return result

    def entries(self, definition, delta):
        source, key = self.source, self.key
        name, group = definition["key"], definition["group"]
        if name in ("unplanned_operation_count", "deferred_operation_count"):
            remaining = source.completion.scope(key)
            allocation = "unplanned" if name == "unplanned_operation_count" else "deferred"
            refs = remaining[allocation + "_operation_refs"][:3]
            op_labels = source.operation_labels(refs)
            values = [
                detail_support(
                    source,
                    key,
                    "preparation",
                    ref,
                    "preparation",
                    {
                        "work_scope": "remaining",
                        "allocation_state": allocation,
                        "batch_ref": source.operation_batch_ref(ref),
                    },
                    label=format_operation_label(op_labels[ref]),
                )
                for ref in refs
            ]
        elif group == "delivery":
            values = self.batches(delta["direction"], name)
        elif group == "stability":
            values = [] if delta["selected_value"] == 0 else self.operations(name)
        elif definition["source"] == "runtime_operation_effort":
            if self._effort_support is None:
                remaining = source.completion.scope(key)
                refs = (remaining["unplanned_operation_refs"] + remaining["deferred_operation_refs"])[:3]
                op_labels = source.operation_labels(refs)
                self._effort_support = [
                    detail_support(
                        source,
                        key,
                        "preparation",
                        ref,
                        "preparation",
                        {"work_scope": "remaining", "batch_ref": source.operation_batch_ref(ref)},
                        label=format_operation_label(op_labels[ref]),
                    )
                    for ref in refs
                ]
            values = self._effort_support
        elif definition["source"] == "archived_changeover_events":
            values = changeover_supports(
                source, key, definition, delta, self._changeover_events, self._changeover_bounds
            )
        elif definition["source"] == "archived_resource_calendar":
            kind = name.split("_", 1)[0]
            values = resource_supports(
                source,
                key,
                definition,
                delta,
                lambda ref: self._resource_window("reference", kind, ref),
                lambda ref: self._resource_window(key, kind, ref),
            )
        else:
            values = []
        return values or [collection_support(source, key, definition)]


def recommendation(source, candidates, definitions):
    basis = source.basis
    selected = next((row for row in candidates if row["candidate_ref"] == basis["selected_candidate_ref"]), None)
    axes = {
        "algorithm": {
            "state": "selected" if selected else "unavailable",
            "reason_code": basis["reason_code"],
            "evidence_state": basis["evidence_state"],
        },
        "completion": {"schedulable": selected["coverage"]["schedulable"] if selected else None, "delivery": None},
        "preflight": {"state": "not_checked", "source": "existing_adoption_preview"},
    }
    result = {
        "recommendation_version": RECOMMENDATION_VERSION,
        "state": "available" if selected else "unavailable",
        "candidate_ref": basis["selected_candidate_ref"],
        "viewed_candidate_ref": source.selected_ref,
        "recommendation_type": None,
        "headline": "本次排产尚未保存推荐方案。",
        "axes": axes,
        "completion_scope": None,
        "reason_code": basis["reason_code"],
        "benefits": [],
        "costs": [],
        "current_comparison": {
            "state": "unavailable",
            "candidate_ref": basis["selected_candidate_ref"],
            "viewed_candidate_ref": source.selected_ref,
            "reference": source.baseline,
            "benefits": [],
            "costs": [],
            "all_differences": [],
            "common_completed_delivery": None,
        },
    }
    if selected is None:
        return result
    key, schedulable = selected["candidate_ref"], selected["coverage"]["schedulable"]
    scope = source.completion.scope(key)
    compact = compact_completion(scope, detail_drill(source, key, "preparation", {"work_scope": "remaining"}))
    complete = scope["state"] == "complete" and schedulable["state"] == "complete"
    deferred = (
        schedulable["state"] == "complete"
        and bool(scope["deferred_batch_refs"])
        and not (
            scope["ordinary_incomplete_batch_refs"] or scope["unknown_batch_refs"] or scope["unplanned_operation_refs"]
        )
    )
    kind = "complete" if complete else "schedulable_scope" if deferred else "partial"
    label = selected["label"]
    facts = []
    if scope["complete_batch_refs"]:
        facts.append(str(len(scope["complete_batch_refs"])) + " 批工序已排齐")
    if scope["closed_out_batch_refs"]:
        facts.append(str(len(scope["closed_out_batch_refs"])) + " 批已结案退出")
    if scope["unplanned_operation_refs"]:
        facts.append(str(len(scope["unplanned_operation_refs"])) + " 道工序未安排")
    if scope["deferred_operation_refs"]:
        facts.append(str(len(scope["deferred_operation_refs"])) + " 道工序因缺料暂未安排")
    if scope["unknown_batch_refs"]:
        facts.append(str(len(scope["unknown_batch_refs"])) + " 批缺少安排资料，请查看原因")
    headline = "推荐方案：" + label + ("；" + "；".join(facts) if facts else "；工序安排资料未保存") + "。"
    common = source.completion.common(key)
    batch_refs = common["common_completed_batch_refs"]
    support, entries = RecommendationSupport(source, key), []
    for definition in definitions:
        name, delta = definition["key"], selected["deltas"][definition["key"]]
        entry_scope = definition["scope"]
        refs = []
        if definition["group"] == "delivery":
            entry_scope, refs, delta = "common_completed_batches", batch_refs, common["metric_deltas"][name]
        entries.append(
            tradeoff_entry(
                definition,
                delta,
                scope=entry_scope,
                supporting_refs=support.entries(definition, delta),
                compared_batch_refs=refs,
            )
        )
    comparison = {
        "state": source.baseline["state"],
        "candidate_ref": key,
        "viewed_candidate_ref": source.selected_ref,
        "reference": source.baseline,
        **aggregate_tradeoffs(entries, definitions),
        "common_completed_delivery": common["common_delivery"],
    }
    axes["completion"]["delivery"] = compact
    result.update(
        recommendation_type=kind,
        headline=headline,
        completion_scope=compact,
        current_comparison=comparison,
        benefits=[row for row in entries if row["direction"] == "better"],
        costs=[row for row in entries if row["direction"] == "worse"],
    )
    return result
