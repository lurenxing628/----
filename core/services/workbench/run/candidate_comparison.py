"""Read-only dashboard comparisons from one immutable decision source."""

from typing import Optional

from core.models.enums import PlanImpactTargetKind
from core.models.workbench_run_analysis import operation_change
from core.models.workbench_run_baseline import RunBaselineComparison, baseline_reason
from core.models.workbench_run_candidate import reject
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.decision_metrics import metric_value, unavailable_operation_change_metrics
from core.services.workbench.facts.decision_read_models import task_bounds
from core.services.workbench.facts.delivery_projection import delivery_summary
from core.services.workbench.facts.plan_impacts import projected_machine_change_count
from core.shared.local_datetime import LocalWindow

from .candidate_baseline import COMPARISON_TIME_POLICY, candidate_interval, pair_in_time
from .candidate_metrics import resource_comparison
from .candidate_tradeoffs import candidate_tradeoffs
from .decision_source import AdmittedDecisionQuery, DecisionSource


def analysis_source(
    store: CandidateStore, run_ref: str, candidate_ref: str, *, window: Optional[LocalWindow] = None,
) -> DecisionSource:
    """``candidate_ref`` against its admission official plan over ``window`` (its run's default when None).
    ``run_ref`` is the candidate's own run (``CandidateStore.candidate_run``), read by the caller in this snapshot
    before it checked the request's known scope."""
    admitted = AdmittedDecisionQuery(
        comparison_mode="admission_official",
        reference_candidate_ref=None,
        selected_candidate_ref=candidate_ref,
        window=window,
        resource_view="selected_batches",
    )
    return DecisionSource(store, run_ref, admitted_query=admitted)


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
            if pair_in_time(
                new_intervals[row["candidate"]["row_ref"]] if row["candidate"] is not None else None,
                old_intervals[row["baseline_segment"]["row_ref"]] if row["baseline_segment"] is not None else None,
                start,
                end,
                candidate_segments=row["candidate"]["occupied_segments"] if row["candidate"] is not None else (),
                baseline_segments=(
                    row["baseline_segment"]["occupied_segments"] if row["baseline_segment"] is not None else ()
                ),
            )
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
            "candidate_ref": source.selected_ref, "official_sources": source.official_summary["source_states"]}


def delivery_rows(source, before, after, refs):
    """Each selected batch's delivery pair backed by persisted ``WorkbenchPlanImpacts``."""
    old, new = ({row["batch_ref"]: row for row in rows} for rows in (before, after))
    if not set(refs) <= set(old) or not set(refs) <= set(new):
        reject("candidate_comparison_incomplete", "缺少排产时的批次数据，暂时无法比较。", 500)
    ref_kind, ref_ref = source.impact_reference()
    impacts = source.impacts_repo.impacts_by_batch_refs(
        target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
        target_ref=source.selected_ref,
        reference_kind=ref_kind,
        reference_ref=ref_ref,
        batch_refs=refs,
    )
    if not set(refs) <= set(impacts):
        reject("candidate_comparison_incomplete", "缺少排产时的批次影响记录，暂时无法比较。", 500)
    result, comparable_by_ref = [], {}
    for ref in refs:
        previous, current = old[ref], new[ref]
        if previous["batch_id"] != current["batch_id"]:
            reject("candidate_comparison_inconsistent", "候选方案与对比基准的批次资料不一致，请重新排产。", 500)
        impact = impacts[ref]
        details = impact["details"]
        comparable_by_ref[ref] = details["comparable"]
        result.append({
            "batch_ref": ref,
            "batch_id": current["batch_id"],
            "part_label": current["part_label"],
            "before": previous,
            "after": current,
            "finish_delta_hours": impact["shift_hours"],
            "delay_delta_hours": details["delay_delta_hours"],
            "delivery_comparable": details["comparable"],
            "change_kinds": details["change_kinds"],
            "color_tier": impact["color_tier"],
            "shift_hours": impact["shift_hours"],
            "slack_hours": impact["slack_hours"],
            "machine_change_count": projected_machine_change_count(impact),
            "is_pinned": bool(impact["is_pinned"]),
            "still_overdue": details["still_overdue"],
            "due_date_changed": details["due_date_changed"],
            "attribution_kind": impact["attribution_kind"],
            "reason_code": impact["reason_code"],
            "membership_state": details["membership_state"],
        })
    return result, old, new, comparable_by_ref


def _machine_changes(source, rows, *, batch_ref):
    """The machine changes over the queried operations still in the plan: the viewed batch's (``batch_ref``), else
    every admitted batch's. The summary and the reference's and candidate's machine-change metrics, the one pair both
    the summary and its tradeoff read, carry these members' scope: ``selected_batch`` for one viewed batch, else
    ``full_admission`` as the whole-run decision counts it. Without a captured official plan both sides are the
    decision matrix's unknown metric (``unavailable_operation_change_metrics``) over the same members. The first
    three changed operations go to the tradeoff evidence with their gantt location: ``(operation_ref, batch_ref,
    candidate row_ref, task bounds)``."""
    if batch_ref is None:
        members, scope = source.active_operation_refs, "full_admission"
    else:
        members = {ref for ref in source.active_operation_refs if source.operation_batch_ref(ref) == batch_ref}
        scope = "selected_batch"
    if not source.arrangement_available("reference"):
        unknown = unavailable_operation_change_metrics(members, scope=scope)["machine_change_count"]
        changed, before, after, evidence = [], unknown, unknown, []
    else:
        changed = [row for row in rows if row["operation_ref"] in members and operation_change(row)[1]]
        before = metric_value(0, total=len(members), scope=scope, member_unit="operation")
        after = metric_value(len(changed), total=len(members), scope=scope, member_unit="operation")
        intervals = source.task_intervals(source.selected_ref)
        evidence = [(row["operation_ref"], row["batch_ref"], row["candidate"]["row_ref"],
                     task_bounds([row["candidate"]], intervals)) for row in changed[:3]]
    summary = {"count": after["value"], "known_count": after["known_count"], "unknown_count": after["unknown_count"],
               "operation_refs": [row["operation_ref"] for row in changed], "basis": "matched_operation_permanent_identity"}
    return summary, (before, after), evidence


def _changeovers(source, key, refs):
    """One side's changeover scan (``DecisionSource.changeover_scan``): the window counts the selected batches'
    admitted operations, as the decision page's ``selected_batches`` view does. The summary reads its counts; the type
    changeover difference also reads its events when the two sides' counts differ (``candidate_tradeoffs``)."""
    return source.changeover_scan(key, batch_refs=frozenset(refs))


def _changeover_cost(scan):
    """The summary's same-range changeover count, with why it is unknown."""
    return {"value": scan.count, "reason": scan.reason}


def _projection(source, scope, refs):
    if scope.batch_ref is None:
        before_delivery, after_delivery = source.delivery("reference"), source.delivery_detail(source.selected_ref)
    else:
        before_by_ref = source.side_deliveries("reference", refs)
        before_delivery = [before_by_ref[ref] for ref in refs if ref in before_by_ref]
        # 候选侧每个受理批次都存了一行逐批详情。
        after_by_ref = source.side_delivery_details(source.selected_ref, refs)
        after_delivery = [after_by_ref[ref] for ref in refs]
    batches, before_by_ref, after_by_ref, comparable_by_ref = delivery_rows(source, before_delivery, after_delivery, refs)
    rows = comparison_rows(source, batch_refs=None if scope.batch_ref is None else refs)
    generation, baseline = comparison_metadata(source, rows, scope)
    start, end = source.window_bounds
    old_changeovers, new_changeovers = (_changeovers(source, key, refs) for key in ("reference", source.selected_ref))
    old_cost, new_cost = _changeover_cost(old_changeovers), _changeover_cost(new_changeovers)
    before_occ, before_occ_intervals, before_actual_refs = source.resource_occupancy("reference", batch_refs=refs)
    after_occ, after_occ_intervals, after_actual_refs = source.resource_occupancy(source.selected_ref, batch_refs=refs)
    resources, resource_common, resource_metrics, resource_windows = resource_comparison(
        before_occ, after_occ, start, end, baseline["available"],
        source.resource_catalog, calendar_archive=source.calendar_archive,
        task_intervals=after_occ_intervals, reference_task_intervals=before_occ_intervals,
        actual_occupancy_refs=after_actual_refs, reference_actual_occupancy_refs=before_actual_refs,
    )
    resource_common.update(cohort=source.resource_cohort["resources"], batch_refs=refs, resource_view=source.resource_view,
                           run_ref=source.run["run_ref"])
    machine_changes, machine_change_metrics, machine_change_evidence = _machine_changes(
        source, rows, batch_ref=scope.batch_ref)
    missing_resources = sum(source.unplaced_occupancy_count(key, frozenset(refs)) for key in ("reference", source.selected_ref))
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
        source, batches, before_by_ref, after_by_ref, comparable_by_ref, machine_change_metrics=machine_change_metrics,
        machine_change_evidence=machine_change_evidence, resource_metrics=resource_metrics, resource_windows=resource_windows,
        changeovers=(old_changeovers, new_changeovers),
    )
    return result


def _time_scope(source):
    return {"range_start": source.range_start, "range_end": source.range_end, **COMPARISON_TIME_POLICY}


def read_candidate_comparison(conn, scope, *, require_scope, bind_snapshot):
    """The candidate's comparison against its admission official plan. Once the candidate is found, ``require_scope``
    rejects another read's token by the batch and any window the request names, before any archive loads; a window the
    request leaves to its run's default is bound with the facts (``bind_snapshot``) once the archive resolves it."""
    store = CandidateStore(conn)
    with store.snapshot():
        run_ref = store.candidate_run(scope.candidate_ref)
        requested = {"kind": "dashboard-candidate-comparison", "candidate_ref": scope.candidate_ref,
                     "batch_ref": scope.batch_ref, **COMPARISON_TIME_POLICY}
        if scope.window is None:
            require_scope(requested, allowed_extra=("range_start", "range_end"))
        else:
            require_scope({**requested, "range_start": scope.range_start, "range_end": scope.range_end})
        source = analysis_source(store, run_ref, scope.candidate_ref, window=scope.window)
        if scope.batch_ref is None:
            refs = source.batch_refs
            source.preload_official()
        else:
            if scope.batch_ref not in source.batch_refs:
                reject("entity_not_found", "所选批次不在本次排产范围。", 404)
            refs = [scope.batch_ref]
        snapshot = bind_snapshot({**requested, **_time_scope(source)}, analysis_state(source))
        return _projection(source, scope, refs), snapshot
