"""Fixed saved recommendation with current-reference business tradeoffs."""

from typing import Any, Dict, cast

from core.models.content import read_stored_json
from core.services.workbench.facts.decision_metrics import delivery_metric_values, metric_delta
from core.services.workbench.facts.decision_read_models import us_bounds
from core.services.workbench.facts.delivery_projection import delivery_batch_delta

from .decision_changeovers import changeover_event_drill, changeover_event_ref
from .decision_completion import compact_common, compact_completion
from .decision_impact import drill_target
from .decision_tradeoffs import aggregate_tradeoffs, tradeoff_entry

RECOMMENDATION_VERSION = "decision-recommendation-v1"


def detail_drill(source, candidate_ref, tab, query):
    """Target the saved recommendation while retaining the original view context."""
    return {"run_ref": source.run["run_ref"], "candidate_ref": candidate_ref,
            "selected_candidate_ref": candidate_ref, "comparison_mode": source.comparison_mode,
            "reference_candidate_ref": source.reference_ref, "range_start": source.scope["range_start"],
            "range_end": source.scope["range_end"], "resource_view": source.resource_view,
            "comparison_tab": tab, "detail_query": query}


def _support(source, candidate_ref, kind, ref, tab, query):
    return {"kind": kind, "ref": ref, "candidate_ref": candidate_ref, "side": "selected",
            "drill": detail_drill(source, candidate_ref, tab, query)}


def _operation_support(source, candidate_ref, ref, *, row_ref, task_bounds, batch_ref, before):
    # operations excludes unavailable baselines before calling with before=True.
    drill = cast(
        Dict[str, Any],
        drill_target(
            source,
            batch_ref=batch_ref,
            operation_ref=ref,
            before=before,
            window_bounds=source.window_bounds,
            task_bounds=task_bounds,
        ),
    )
    if not before or source.comparison_mode == "admission_official":
        drill["candidate_ref"] = candidate_ref
    drill.update(resource_view=source.resource_view, selected_row_ref=row_ref)
    return {"kind": "operation", "ref": ref, "candidate_ref": candidate_ref,
            "side": "reference" if before else "selected", "drill": drill}


def supporting_delivery_batch_refs(batch_deltas, direction, metric):
    """Select up to 3 comparable common-delivery batches moving in ``direction`` for ``metric``."""
    if direction not in ("better", "worse"):
        return []
    result = []
    for ref, before, after, delta in batch_deltas:
        if before["delivery_source"] == "closed_out_actual" or after["delivery_source"] == "closed_out_actual":
            continue
        if delta["change_kinds"] == ["unknown"]:
            continue
        if metric == "total_tardiness_hours":
            number = delta["delay_delta_hours"]
        elif "new_overdue" in delta["change_kinds"]:
            number = 1
        elif "relieved_overdue" in delta["change_kinds"]:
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
        self._changeover_support = None

    def batches(self, direction, metric):
        source, key = self.source, self.key
        if self._batches is None:
            old, new = source.completion.delivery_by_batch("reference"), source.completion.delivery_by_batch(key)
            self._batches = [(ref, old[ref], new[ref], delivery_batch_delta(old[ref], new[ref])) for ref in sorted(new)]
        return [
            _support(source, key, "batch", ref, "batches", {"batch_ref": ref})
            for ref in supporting_delivery_batch_refs(self._batches, direction, metric)
        ]

    def operations(self, metric):
        source, key = self.source, self.key
        if source.baseline["state"] != "available":
            return []
        if source.computation_key(key) == source.computation_key("reference"):
            return []
        # The same saved comparison ``operation_change_counts`` counts the metric from.
        rows = source.repo.supporting_operation_refs(source.run["run_ref"], source.side_key("reference"), key, metric=metric)
        result = []
        for ref, selected, arr_json in rows:
            arr = read_stored_json(arr_json, dict)
            result.append(
                _operation_support(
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

    def resources(self, definition, direction):
        source, key = self.source, self.key
        kind, field = definition["key"].split("_", 1)
        flags = {"high_pressure_count": "high_pressure", "zero_capacity_task_count": "zero_capacity_task",
                 "conflict_resource_count": "conflict"}
        result = []
        for resource in source.resources.resources:
            if resource["kind"] != kind:
                continue
            old, new = (source.resources.window_row(name, resource["ref"]) for name in ("reference", key))
            name = flags.get(field, field)
            previous, selected = old.get(name), new.get(name)
            if type(previous) not in (int, float, bool) or type(selected) not in (int, float, bool):
                continue
            value = selected - previous
            if value and (value < 0) == (direction == "better"):
                ref = resource["ref"]
                result.append(_support(source, key, "resource", ref, "resources", {"resource_kind": kind, "resource_ref": ref}))
                if len(result) == 3:
                    break
        return result

    def entries(self, definition, delta):
        source, key = self.source, self.key
        name, group = definition["key"], definition["group"]
        if name in ("unplanned_operation_count", "deferred_operation_count"):
            remaining = source.completion.scope(key)
            allocation = "unplanned" if name == "unplanned_operation_count" else "deferred"
            refs = remaining[allocation + "_operation_refs"]
            values = [_support(source, key, "preparation", ref, "preparation", {"work_scope": "remaining", "allocation_state": allocation, "batch_ref": source.operation_batch_ref(ref)}) for ref in refs[:3]]
        elif group == "delivery":
            values = self.batches(delta["direction"], name)
        elif group == "stability":
            values = [] if delta["selected_value"] == 0 else self.operations(name)
        elif definition["source"] == "runtime_operation_effort":
            if self._effort_support is None:
                remaining = source.completion.scope(key)
                refs = remaining["unplanned_operation_refs"] + remaining["deferred_operation_refs"]
                self._effort_support = [_support(source, key, "preparation", ref, "preparation",
                    {"work_scope": "remaining", "batch_ref": source.operation_batch_ref(ref)}) for ref in refs[:3]]
            values = self._effort_support
        elif definition["source"] == "archived_changeover_events":
            if self._changeover_support is None:
                events = source.changeovers.events(key)[:3]
                if not events:
                    self._changeover_support = []
                else:
                    bounds_by_op = {
                        op_ref: us_bounds(pair)
                        for op_ref, pair in source.repo.side_operation_bounds_us(
                            source.run["run_ref"],
                            key,
                            list(dict.fromkeys(row["next_operation_ref"] for row in events)),
                        ).items()
                    }
                    window_bounds = source.window_bounds
                    self._changeover_support = [
                        {
                            "kind": "changeover",
                            "ref": changeover_event_ref("selected", row),
                            "candidate_ref": key,
                            "side": "selected",
                            "drill": cast(
                                Dict[str, Any],
                                changeover_event_drill(
                                    source,
                                    row,
                                    prefix="next",
                                    side="selected",
                                    candidate_ref=key,
                                    batch_ref=source.operation_batch_ref(row["next_operation_ref"]),
                                    operation_ref=row["next_operation_ref"],
                                    row_ref=row["next_row_ref"],
                                    window_bounds=window_bounds,
                                    task_bounds=bounds_by_op[row["next_operation_ref"]],
                                ),
                            ),
                        }
                        for row in events
                    ]
            values = self._changeover_support
        elif definition["source"] == "archived_resource_calendar":
            values = self.resources(definition, delta["direction"])
        else:
            values = []
        tab = ("changeovers" if definition["source"] == "archived_changeover_events" else
               "batches" if group in ("delivery", "completeness") else "resources" if group == "resources" else
               "preparation" if group == "preparation" else "operations")
        return values or [_support(source, key, "collection", None, tab, {})]


def recommendation(source, candidates, definitions):
    basis = source.basis
    selected = next((row for row in candidates if row["candidate_ref"] == basis["selected_candidate_ref"]), None)
    axes = {"algorithm": {"state": "selected" if selected else "unavailable", "reason_code": basis["reason_code"],
                          "evidence_state": basis["evidence_state"]},
            "completion": {"schedulable": selected["coverage"]["schedulable"] if selected else None, "delivery": None},
            "preflight": {"state": "not_checked", "source": "existing_adoption_preview"}}
    result = {"recommendation_version": RECOMMENDATION_VERSION, "state": "available" if selected else "unavailable",
              "candidate_ref": basis["selected_candidate_ref"], "viewed_candidate_ref": source.selected_ref,
              "recommendation_type": None, "headline": "本次排产尚未保存推荐方案。", "axes": axes,
              "completion_scope": None, "reason_code": basis["reason_code"],
              "benefits": [], "costs": [], "current_comparison": {"state": "unavailable", "candidate_ref": basis["selected_candidate_ref"],
                "viewed_candidate_ref": source.selected_ref, "reference": source.baseline,
                "benefits": [], "costs": [], "all_differences": [], "common_completed_delivery": None}}
    if selected is None:
        return result
    key, schedulable = selected["candidate_ref"], selected["coverage"]["schedulable"]
    scope = source.completion.scope(key)
    compact = compact_completion(scope, detail_drill(source, key, "preparation", {"work_scope": "remaining"}))
    complete = scope["state"] == "complete" and schedulable["state"] == "complete"
    deferred = schedulable["state"] == "complete" and bool(scope["deferred_batch_refs"]) and not (
        scope["ordinary_incomplete_batch_refs"] or scope["unknown_batch_refs"] or scope["unplanned_operation_refs"])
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
    pair, batch_refs = common["common_delivery"], common["common_completed_batch_refs"]
    common_comparable = common["comparable"]
    covered_refs = common["covered_batch_refs"]
    common_values = {
        side: delivery_metric_values(pair[side], covered_refs=covered_refs[side])
        for side in ("before", "after")
    }
    support, entries = RecommendationSupport(source, key), []
    for definition in definitions:
        name, delta = definition["key"], selected["deltas"][definition["key"]]
        entry_scope = definition["scope"]
        refs = []
        if definition["group"] == "delivery":
            entry_scope, refs = "common_completed_batches", batch_refs
            delta = metric_delta(
                definition,
                common_values["after"][name],
                common_values["before"][name],
                delivery_comparable=common_comparable,
            )
            delta.update(common["delta_overrides"])
        elif delta["state"] == "unavailable":
            delta = {**delta, "reason": selected["metrics"][name].get("reason") or (
                {"code": "reference_unavailable", "message": "当前查看基准缺少可用的归档值。"} if source.baseline["state"] != "available" else None)}
        entries.append(tradeoff_entry(definition, delta, scope=entry_scope,
            supporting_refs=support.entries(definition, delta), compared_batch_refs=refs))
    comparison = {"state": source.baseline["state"],
                  "candidate_ref": key, "viewed_candidate_ref": source.selected_ref, "reference": source.baseline,
                  **aggregate_tradeoffs(entries, definitions), "common_completed_delivery": compact_common(common)}
    axes["completion"]["delivery"] = compact
    result.update(recommendation_type=kind, headline=headline, completion_scope=compact, current_comparison=comparison,
                  benefits=[row for row in entries if row["direction"] == "better"], costs=[row for row in entries if row["direction"] == "worse"])
    return result
