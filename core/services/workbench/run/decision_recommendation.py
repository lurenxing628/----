"""Fixed saved recommendation with current-reference business tradeoffs."""

from typing import AbstractSet, Dict, List, Tuple

from core.models.content import read_stored_json
from core.services.workbench.facts.decision_read_models import us_bounds
from core.services.workbench.facts.preparation_projection import PREPARATION_METRICS, preparation_delta
from core.services.workbench.facts.resource_pressure import DEFAULT_PRESSURE_THRESHOLD

from .decision_completion import compact_completion
from .decision_source import PREPARATION_DRILL_PAGE_SIZE, PreparationTarget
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
#: Preparation delta states that list concrete contributing operations (single switch point for AGY-D26/D27).
_DRILLABLE_PREPARATION_STATES = ("comparable", "different_coverage")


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


def _page_for_position(position: int) -> int:
    return (position - 1) // PREPARATION_DRILL_PAGE_SIZE + 1


def build_preparation_targets(source, candidate_ref: str) -> Dict[str, Tuple[PreparationTarget, ...]]:
    """Resolve and freeze preparation drill targets for ``candidate_ref`` before ``seal()``:
    top-3 remaining operations for unplanned/deferred counts (independent of baseline availability or self-comparison)
    plus top-3 same-direction net microsecond contributors per drillable preparation metric from archived
    ``covered_operation_refs`` and full-partition ``ROW_NUMBER()`` page positions."""
    remaining = source.completion.scope(candidate_ref)
    unplanned_refs = tuple(remaining["unplanned_operation_refs"][:3])
    deferred_refs = tuple(remaining["deferred_operation_refs"][:3])
    remaining_needed = set(unplanned_refs) | set(deferred_refs)

    active_metrics: List[Tuple[str, str, int, AbstractSet[str], AbstractSet[str]]] = []
    metric_needed = set()
    if source.baseline["state"] == "available" and source.computation_key(candidate_ref) != source.computation_key(
        "reference"
    ):
        before_metrics = source.preparation.metrics("reference")
        after_metrics = source.preparation.metrics(candidate_ref)
        for metric_key, _label, field, _group, _common in PREPARATION_METRICS:
            before_m, after_m = before_metrics[metric_key], after_metrics[metric_key]
            delta = preparation_delta(after_m, before_m)
            if delta["state"] not in _DRILLABLE_PREPARATION_STATES or delta["value"] == 0:
                continue
            before_members = frozenset(before_m["covered_operation_refs"])
            after_members = frozenset(after_m["covered_operation_refs"])
            active_metrics.append((metric_key, field, delta["value"], before_members, after_members))
            metric_needed.update(before_members)
            metric_needed.update(after_members)

    needed = sorted(metric_needed | remaining_needed)
    if not needed:
        return {}
    rows = source.repo.preparation_target_rows(
        source.run["run_ref"],
        candidate_ref,
        needed,
        ref_side_key=source.side_key("reference") if active_metrics else None,
    )

    def _target(ref: str, side: str) -> PreparationTarget:
        row = rows[ref]
        return PreparationTarget(
            operation_ref=ref,
            batch_ref=row["batch_ref"],
            side=side,
            allocation_state=row["allocation_state"],
            page=_page_for_position(row["position"]),
        )

    targets: Dict[str, Tuple[PreparationTarget, ...]] = {}
    for metric_key, field, total_diff, before_members, after_members in active_metrics:
        positive = total_diff > 0
        side = "selected" if positive else "reference"
        before_key, after_key = "before_" + field, "after_" + field
        contribs = []
        for ref in before_members | after_members:
            row = rows[ref]
            before_us = row[before_key] if ref in before_members else 0
            after_us = row[after_key] if ref in after_members else 0
            diff = after_us - before_us
            if diff != 0 and (diff > 0) == positive:
                contribs.append((diff, ref))
        contribs.sort(key=lambda item: (-abs(item[0]), item[1]))
        targets[metric_key] = tuple(_target(ref, side) for _diff, ref in contribs[:3])
    for count_key, refs in (
        ("unplanned_operation_count", unplanned_refs),
        ("deferred_operation_count", deferred_refs),
    ):
        if refs:
            targets[count_key] = tuple(_target(ref, "selected") for ref in refs)
    return targets


class RecommendationSupport:
    def __init__(self, source, candidate_ref):
        self.source, self.key = source, candidate_ref
        self._batches = None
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

    def _preparation_supports(self, metric_key: str, *, work_scope: str):
        source, key = self.source, self.key
        targets = source.preparation_targets(key).get(metric_key, ())
        if not targets:
            return []
        op_labels = source.operation_labels([target.operation_ref for target in targets])
        return [
            detail_support(
                source,
                key,
                "preparation",
                target.operation_ref,
                "preparation",
                {
                    "batch_ref": target.batch_ref,
                    "allocation_state": target.allocation_state,
                    "work_scope": work_scope,
                    "sort": "sequence",
                    "order": "asc",
                    "page": target.page,
                    "size": PREPARATION_DRILL_PAGE_SIZE,
                },
                label=format_operation_label(op_labels[target.operation_ref]),
                side=target.side,
            )
            for target in targets
        ]

    def entries(self, definition, delta):
        source, key = self.source, self.key
        name, group = definition["key"], definition["group"]
        if name in ("unplanned_operation_count", "deferred_operation_count"):
            values = self._preparation_supports(name, work_scope="remaining")
        elif group == "delivery":
            values = self.batches(delta["direction"], name)
        elif group == "stability":
            values = [] if delta["selected_value"] == 0 else self.operations(name)
        elif definition["source"] == "runtime_operation_effort":
            values = self._preparation_supports(name, work_scope="all")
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
