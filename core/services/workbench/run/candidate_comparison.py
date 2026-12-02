"""Read-only dashboard comparisons from one immutable decision source."""

from typing import Any, Callable, Dict, Mapping, Optional

from core.algorithm_contracts.value_domains import OPERATION_SOURCES
from core.models.workbench_run_analysis import is_closed_out_comparison_row, operation_change
from core.models.workbench_run_baseline import RunBaselineComparison, baseline_reason
from core.models.workbench_run_candidate import reject
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.changeovers import changeover_projection
from core.services.workbench.facts.decision_metrics import metric_value, unavailable_operation_change_metrics
from core.services.workbench.facts.decision_read_models import build_changeover_metrics
from core.services.workbench.facts.delivery_projection import delivery_batch_comparison, delivery_summary
from core.shared.local_datetime import LocalWindow

from .candidate_baseline import candidate_interval, comparison_row_in_time
from .candidate_metrics import resource_comparison
from .candidate_tradeoffs import candidate_tradeoffs
from .decision_source import AdmittedDecisionQuery, DecisionSource


def _common_batches(settings, batch_ref):
    refs = set(settings["batch_refs"])
    if batch_ref is not None:
        if batch_ref not in refs:
            reject("entity_not_found", "所选批次不在本次排产范围。", 404)
        refs = {batch_ref}
    return sorted(refs)


def analysis_source(
    store,
    candidate_ref,
    *,
    window: Optional[LocalWindow] = None,
    run_ref: Optional[str] = None,
):
    admitted = AdmittedDecisionQuery(
        comparison_mode="admission_official",
        reference_candidate_ref=None,
        selected_candidate_ref=candidate_ref,
        window=window,
        resource_view="full_candidate",
    )
    resolved_run = store.candidate_run(candidate_ref) if run_ref is None else run_ref
    return DecisionSource(store, resolved_run, admitted_query=admitted)


def comparison_rows(source, *, batch_refs=None):
    """Apply the candidate baseline comparison rule (RunBaselineComparison) on compact permanent-identity rows; none
    while the admission captured no official plan to compare against."""
    if not source.arrangement_available("reference"):
        return []
    old, new = source.operation_arrangements("reference"), source.operation_arrangements(source.selected_ref)
    old_intervals = source.task_intervals("reference")
    new_intervals = source.task_intervals(source.selected_ref)
    selected = source.operation_refs
    closed_out = source.closed_out_operation_refs
    refs = selected | set(old) | set(new)
    if batch_refs is None:
        ref_batches = ((ref, source.operation_batch_ref(ref)) for ref in sorted(refs))
    else:
        batches = set(batch_refs)
        ref_batches = []
        for ref in refs:
            batch_ref = source.operation_batch_ref(ref)
            if batch_ref in batches:
                ref_batches.append((ref, batch_ref))
        ref_batches.sort(key=lambda pair: pair[0])
    result = []
    for ref, batch_ref in ref_batches:
        task, previous = new.get(ref), old.get(ref)
        cand_span = new_intervals[task["row_ref"]] if task else None
        base_span = old_intervals[previous["row_ref"]] if previous else None
        # Execution annotations are not consumed by the arrangement metrics.
        labels = {"batch_ref": batch_ref}
        result.append(RunBaselineComparison(
            ref, task["row_ref"] if task else None, labels,
            candidate_interval(task, cand_span) if task else None,
            candidate_interval(previous, base_span) if previous else None,
            ref in selected,
            "scheduled" if task else None if ref not in selected or ref in closed_out else "skipped" if ref in source.deferred_refs else "unscheduled",
            candidate_interval=cand_span,
            baseline_interval=base_span,
        ).to_dict())
    return result


def comparison_metadata(source, rows, scope=None):
    captured = source.baseline["version"] is not None
    visible = rows
    if scope is not None:
        start, end = source.window_bounds
        old_intervals = source.task_intervals("reference")
        new_intervals = source.task_intervals(source.selected_ref)
        visible = [
            row
            for row in visible
            if comparison_row_in_time(row, start, end, task_intervals=new_intervals, baseline_intervals=old_intervals)
        ]
    available = any(row["comparison_available"] for row in visible)
    reason = None if available else baseline_reason("no_comparable_operations" if captured else "no_admission_baseline")
    run = source.run
    generation = {"run_ref": run["run_ref"], "accepted_at": run["accepted_at"], "finished_at": run["finished_at"],
                  "metadata_basis": "captured_at_run_admission", "execution_basis": "captured_at_run_admission",
                  "input": source.input}
    baseline = {"baseline_ref": source.baseline["plan_ref"], "version": source.baseline["version"],
                "kind": "admission_official", "captured_at": run["accepted_at"],
                "captured_task_count": len(source.analysis_tasks("reference")), "available": captured,
                "comparison_available": available, "reason": reason}
    return generation, baseline


def analysis_state(source):
    return {"read_contract_version": 1, "run_ref": source.run["run_ref"],
            "candidate_ref": source.selected_ref, "official_sources": source.official["source_states"]}


def delivery_rows(before, after, refs):
    old, new = ({row["batch_ref"]: row for row in rows} for rows in (before, after))
    if not set(refs) <= set(old) or not set(refs) <= set(new):
        reject("candidate_comparison_incomplete", "缺少排产时的批次数据，暂时无法比较。", 500)
    result, comparable_by_ref = [], {}
    for ref in refs:
        previous, current = old[ref], new[ref]
        if previous["batch_id"] != current["batch_id"] or previous["due_date"] != current["due_date"]:
            reject("candidate_comparison_inconsistent", "候选方案与对比基准的批次资料不一致，请重新排产。", 500)
        comparable, delta = delivery_batch_comparison(previous, current)
        comparable_by_ref[ref] = comparable
        result.append({"batch_ref": ref, "batch_id": current["batch_id"], "part_label": current["part_label"],
                       "before": previous, "after": current, **delta})
    return result, old, new, comparable_by_ref


def _machine_changes(source, rows, refs):
    """The selected batches' machine changes over their operations still in the plan: the summary and the reference's
    and candidate's machine-change metrics, the one pair both the summary and its tradeoff read. Without a captured
    official plan both sides are the decision matrix's unknown metric (``unavailable_operation_change_metrics``)."""
    batches = set(refs)
    scope = {ref for ref in source.active_operation_refs if source.operation_batch_ref(ref) in batches}
    if not source.arrangement_available("reference"):
        unknown = unavailable_operation_change_metrics(scope)["machine_change_count"]
        changed, before, after = [], unknown, unknown
    else:
        changed = [row["operation_ref"] for row in rows
                   if row["batch_ref"] in batches and not is_closed_out_comparison_row(row) and operation_change(row)[1]]
        before = metric_value(0, total=len(scope), member_unit="operation")
        after = metric_value(len(changed), total=len(scope), member_unit="operation")
    summary = {"count": after["value"], "known_count": after["known_count"], "unknown_count": after["unknown_count"],
               "operation_refs": changed, "basis": "matched_operation_permanent_identity"}
    return summary, (before, after)


def _changeovers(source, key, refs):
    """One side's changeovers over its whole arrangement (``changeover_projection``): the window counts the selected
    batches' work."""
    occupancy, intervals, _ = source.occupancy(key)
    start, end = source.window_bounds
    return changeover_projection(
        occupancy, start=start, end=end,
        work_available=source.arrangement_available(key), task_intervals=intervals,
        next_operation_refs=[row["operation_ref"] for row in source.analysis_tasks(key) if row["batch_ref"] in refs])


def _changeover_cost(projected):
    """The summary's same-range changeover count, with why it is unknown."""
    reason = "；".join(item["message"] for item in projected["issues"]) if projected["count"] is None else None
    return {"value": projected["count"], "reason": reason}


def _projection(source, scope):
    refs = _common_batches(source.input, scope.batch_ref)
    if scope.batch_ref is None:
        before_delivery, after_delivery = source.delivery("reference"), source.delivery_detail(source.selected_ref)
    else:
        before_delivery = [row for row in source.delivery("reference") if row["batch_ref"] == scope.batch_ref]
        after_delivery = source.batch_delivery_detail(source.selected_ref, scope.batch_ref)
    batches, before_by_ref, after_by_ref, comparable_by_ref = delivery_rows(before_delivery, after_delivery, refs)
    rows = comparison_rows(source, batch_refs=None if scope.batch_ref is None else refs)
    generation, baseline = comparison_metadata(source, rows, scope)
    start, end = source.window_bounds
    old_changeovers, new_changeovers = (_changeovers(source, key, refs) for key in ("reference", source.selected_ref))
    old_cost, new_cost = _changeover_cost(old_changeovers), _changeover_cost(new_changeovers)
    before_occ, before_occ_intervals, before_actual_refs = source.resource_occupancy("reference", batch_refs=refs)
    after_occ, after_occ_intervals, after_actual_refs = source.resource_occupancy(source.selected_ref, batch_refs=refs)
    resources, resource_common = resource_comparison(
        before_occ, after_occ, start, end, baseline["available"],
        source.resource_catalog, calendar_archive=source.calendar_archive,
        task_intervals=after_occ_intervals, reference_task_intervals=before_occ_intervals,
        actual_occupancy_refs=after_actual_refs, reference_actual_occupancy_refs=before_actual_refs,
    )
    resource_common.update(cohort=source.resource_cohort["resources"], batch_refs=refs, resource_view="selected_batches",
                           run_ref=source.run["run_ref"])
    machine_changes, machine_change_metrics = _machine_changes(source, rows, refs)
    missing_resources = sum(row["source"] not in OPERATION_SOURCES or
                            row["source"] == "internal" and row["machine"] is None
                            for row in before_occ + after_occ)
    result = {"candidate": source.saved_candidate_catalog(source.selected_ref), "generation": generation,
            "baseline": baseline, "time_scope": _time_scope(source), "batch_ref": scope.batch_ref, "batch_refs": refs,
            "batches": batches, "resources": resources, "resource_common": resource_common,
            "summary": {"before": {**delivery_summary(before_delivery), "changeovers": old_cost},
                        "after": {**delivery_summary(after_delivery), "changeovers": new_cost}},
            "machine_changes": machine_changes,
            "resource_scope_complete": not bool(missing_resources), "resource_scope_unknown_rows": missing_resources,
            "basis": {"comparison": "candidate_minus_admission_official", "batch_scope": "admission_selected_batches",
                      "delivery": "complete_captured_batch_operations", "resources": "same_range_daily_peak_available_occupancy",
                      "changeovers": "same_range_scheduled_operation_type_changes"}}
    result["tradeoffs"] = candidate_tradeoffs(
        result, before_by_ref, after_by_ref, comparable_by_ref, machine_change_metrics=machine_change_metrics,
        changeover_metrics=tuple(build_changeover_metrics(projected)["type_changeover_count"]
                                 for projected in (old_changeovers, new_changeovers)),
    )
    return result


def _time_scope(source):
    return {"range_start": source.scope["range_start"], "range_end": source.scope["range_end"],
            "interval": "half_open_overlap", "membership": "either_side_overlap",
            "counterpart_policy": "retain_complete_counterpart", "time_basis": "factory_local",
            "unplanned_policy": "included_without_time_interval",
            "unknown_or_zero_interval_policy": "included_without_time_interval"}


def read_candidate_comparison(
    conn,
    scope,
    *,
    check_scope: Optional[Callable[[Mapping[str, Any]], None]] = None,
    rebind: Optional[Callable[[Dict[str, Any], Dict[str, Any]], Any]] = None,
):
    """The candidate's comparison against its admission official plan. A continuation's ``check_scope`` (its read
    binding's ``require_scope_fields``) rejects another read's token once the candidate is found and before any archive
    loads; ``rebind`` then binds the complete scope, with the window the archive resolves, and the facts."""
    store = CandidateStore(conn)
    with store.snapshot():
        run_ref = store.candidate_run(scope.candidate_ref)
        requested = {"kind": "dashboard-candidate-comparison", "candidate_ref": scope.candidate_ref,
                     "batch_ref": scope.batch_ref}
        if check_scope is not None:
            check_scope(requested if scope.window is None
                        else {**requested, "range_start": scope.range_start, "range_end": scope.range_end})
        source = analysis_source(store, scope.candidate_ref, window=scope.window, run_ref=run_ref)
        read_scope = {**requested, **_time_scope(source)}
        state = analysis_state(source)
        snapshot = rebind(read_scope, state) if rebind is not None else None
        return _projection(source, scope), read_scope, state, snapshot
