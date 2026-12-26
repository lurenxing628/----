"""Read-only dashboard comparisons from one immutable decision source."""

from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Tuple

from core.models.workbench_run_analysis import operation_change
from core.models.workbench_run_baseline import RunBaselineComparison, baseline_reason
from core.models.workbench_run_candidate import reject
from core.services.workbench.facts.archived_calendar import ArchivedCalendar, archived_calendar_tables
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.common_completed_delivery import (
    common_completed_delivery_over,
    common_completed_refs,
    empty_common_completed_delivery,
)
from core.services.workbench.facts.decision_metrics import metric_value, unavailable_operation_change_metrics
from core.services.workbench.facts.decision_read_models import ALL_RESOURCE_METRIC_KEYS, task_bounds
from core.services.workbench.facts.delivery_projection import delivery_summaries
from core.services.workbench.facts.plan_impacts import projected_machine_change_count
from core.services.workbench.facts.resource_pressure import DEFAULT_PRESSURE_THRESHOLD, public_pressure_state
from core.services.workbench.facts.resource_projection import RESOURCE_METRIC_VERSION
from core.shared.local_datetime import LocalWindow

from .candidate_baseline import COMPARISON_TIME_POLICY, candidate_interval, pair_in_time
from .candidate_tradeoffs import candidate_tradeoffs
from .decision_impact import impact_public_hours
from .decision_resource_engine import KINDS, ResourceWindowInput, ResourceWindowMetrics
from .decision_source import AdmittedDecisionQuery, DecisionSource


def analysis_source(
    store: CandidateStore,
    run_ref: str,
    candidate_ref: str,
    *,
    window: Optional[LocalWindow] = None,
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
        result.append(
            RunBaselineComparison(
                ref,
                task["row_ref"] if task else None,
                labels,
                candidate_interval(task, cand_span) if task else None,
                candidate_interval(previous, base_span) if previous else None,
                ref in selected,
                "scheduled"
                if task
                else None
                if ref not in selected or ref in closed_out
                else "skipped"
                if ref in source.deferred_refs
                else "unscheduled",
                candidate_interval=cand_span,
                baseline_interval=base_span,
            ).to_dict()
        )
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
    generation = {
        "run_ref": run["run_ref"],
        "accepted_at": run["accepted_at"],
        "finished_at": run["finished_at"],
        "metadata_basis": "captured_at_run_admission",
        "execution_basis": "captured_at_run_admission",
        "input": source.input,
    }
    baseline = {
        "baseline_ref": source.baseline["plan_ref"],
        "version": source.baseline["version"],
        "kind": "admission_official",
        "captured_at": run["accepted_at"],
        "captured_task_count": len(source.analysis_tasks("reference")),
        "available": captured,
        "comparison_available": available,
        "reason": reason,
    }
    return generation, baseline


def analysis_state(source):
    return {
        "read_contract_version": 1,
        "run_ref": source.run["run_ref"],
        "candidate_ref": source.selected_ref,
        "official_sources": source.official_summary["source_states"],
    }


def delivery_rows(before, after, impacts, refs):
    """Each selected batch's delivery pair backed by its persisted ``WorkbenchPlanImpacts`` row (``impacts``)."""
    old, new = ({row["batch_ref"]: row for row in rows} for rows in (before, after))
    if not set(refs) <= set(old) or not set(refs) <= set(new):
        reject("candidate_comparison_incomplete", "缺少排产时的批次数据，暂时无法比较。", 500)
    if not set(refs) <= set(impacts):
        reject("candidate_comparison_incomplete", "缺少排产时的批次影响记录，暂时无法比较。", 500)
    result, comparable_by_ref = [], {}
    for ref in refs:
        previous, current = old[ref], new[ref]
        if previous["batch_id"] != current["batch_id"]:
            reject("candidate_comparison_inconsistent", "候选方案与对比基准的批次资料不一致，请重新排产。", 500)
        impact = impacts[ref]
        details = impact["details"]
        hours = impact_public_hours(impact)
        comparable_by_ref[ref] = details["comparable"]
        result.append(
            {
                "batch_ref": ref,
                "batch_id": current["batch_id"],
                "part_label": current["part_label"],
                "before": previous,
                "after": current,
                "finish_delta_hours": hours["shift_hours"],
                "delay_delta_hours": hours["delay_delta_hours"],
                "delivery_comparable": details["comparable"],
                "change_kinds": details["change_kinds"],
                "color_tier": impact["color_tier"],
                "shift_hours": hours["shift_hours"],
                "slack_hours": hours["slack_hours"],
                "machine_change_count": projected_machine_change_count(impact),
                "is_pinned": bool(impact["is_pinned"]),
                "still_overdue": details["still_overdue"],
                "due_date_changed": details["due_date_changed"],
                "attribution_kind": impact["attribution_kind"],
                "reason_code": impact["reason_code"],
                "membership_state": details["membership_state"],
            }
        )
    return result, old, new, comparable_by_ref


def _machine_change_members(source, *, batch_ref) -> Tuple[FrozenSet[str], str]:
    if batch_ref is None:
        return source.active_operation_refs, "full_admission"
    return (
        frozenset(ref for ref in source.active_operation_refs if source.operation_batch_ref(ref) == batch_ref),
        "selected_batch",
    )


def _machine_changes(
    source,
    changed: Sequence[Dict[str, Any]],
    *,
    members: FrozenSet[str],
    scope: str,
    operation_labels: Dict[str, Dict[str, Any]],
):
    """The machine changes over the queried operations still in the plan: the viewed batch's (``batch_ref``), else
    every admitted batch's. The summary and the reference's and candidate's machine-change metrics, the one pair both
    the summary and its tradeoff read, carry these members' scope: ``selected_batch`` for one viewed batch, else
    ``full_admission`` as the whole-run decision counts it. Without a captured official plan both sides are the
    decision matrix's unknown metric (``unavailable_operation_change_metrics``) over the same members. The first
    three changed operations go to the tradeoff evidence with their gantt location: ``(operation_ref, batch_ref,
    candidate row_ref, task bounds)``."""
    if not source.arrangement_available("reference"):
        unknown = unavailable_operation_change_metrics(members, scope=scope)["machine_change_count"]
        before, after, evidence = unknown, unknown, []
    else:
        before = metric_value(0, total=len(members), scope=scope, member_unit="operation")
        after = metric_value(len(changed), total=len(members), scope=scope, member_unit="operation")
        intervals = source.task_intervals(source.selected_ref)
        evidence = [
            (
                row["operation_ref"],
                row["batch_ref"],
                row["candidate"]["row_ref"],
                task_bounds([row["candidate"]], intervals),
            )
            for row in changed[:3]
        ]
    summary = {
        "count": after["value"],
        "known_count": after["known_count"],
        "unknown_count": after["unknown_count"],
        "operations": [
            {
                "operation_ref": row["operation_ref"],
                "batch_id": labels["batch_label"],
                "sequence": labels["sequence"],
                "process_label": labels["process_label"],
                "piece_id": labels["piece_id"],
            }
            for row in changed
            for labels in (operation_labels[row["operation_ref"]],)
        ],
        "basis": "matched_operation_permanent_identity",
    }
    return summary, (before, after), evidence


def _changeovers(source, key, refs):
    """One side's changeover scan (``DecisionSource.changeover_scan``): the window counts the selected batches'
    admitted operations, as the decision page's ``selected_batches`` view does. The summary reads its counts; the type
    changeover difference also reads its events when the two sides' counts differ (``candidate_tradeoffs``)."""
    return source.changeover_scan(key, batch_refs=frozenset(refs))


def _changeover_cost(scan):
    """The summary's same-range changeover count, with why it is unknown."""
    return {"value": scan.count, "reason": scan.reason}


@dataclass(frozen=True)
class ComparisonReads:
    """What the comparison projects, read inside the snapshot: both sides' saved deliveries of the compared batches
    (the reference is always the admission official plan, ``analysis_source``, whose delivery rows its archive holds)
    and, when those are the run's whole admission, both sides' delivery summaries archived with them
    (``side_delivery_summary``, reference first), their persisted impact rows, the run's calendar archive and the
    comparison's resource catalog."""

    before_delivery: List[Dict[str, Any]]
    after_delivery: List[Dict[str, Any]]
    whole_summaries: Optional[Tuple[Dict[str, Any], Dict[str, Any]]]
    impacts: Dict[str, Dict[str, Any]]
    calendar_archive: Dict[str, Any]
    resource_catalog: List[Dict[str, Any]]
    resource_business_codes: Dict[str, str]
    comparison_rows: List[Dict[str, Any]]
    changed_rows: List[Dict[str, Any]]
    machine_change_members: FrozenSet[str]
    machine_change_scope: str
    operation_labels: Dict[str, Dict[str, Any]]


def read_comparison(source, scope, refs: Sequence[str]) -> ComparisonReads:
    """Inside the snapshot: the bounded reads of the comparison of ``refs`` (``ComparisonReads``), and each side's saved
    arrangements, occupancy and changeover sequence, which ``source`` caches for the projection after the snapshot
    closes. The selected candidate's catalog is already in its summary the source loaded (``saved_candidate_catalog``),
    projected once after the snapshot."""
    if scope.batch_ref is None:
        before_delivery, after_delivery = source.delivery("reference"), source.delivery_detail(source.selected_ref)
    else:
        # 两侧每个受理批次都有交付行（``side_deliveries``），候选侧还存了一行逐批详情。
        before_by_ref = source.side_deliveries("reference", refs)
        before_delivery = [before_by_ref[ref] for ref in refs]
        after_by_ref = source.side_delivery_details(source.selected_ref, refs)
        after_delivery = [after_by_ref[ref] for ref in refs]
    whole_summaries = (
        (source.side_delivery_summary("reference"), source.side_delivery_summary(source.selected_ref))
        if frozenset(refs) == frozenset(source.batch_refs)
        else None
    )
    impacts = source.impacts_by_batch_refs(source.selected_ref, refs)
    for key in ("reference", source.selected_ref):
        source.analysis_tasks(key)
        source.side_occupancy(key)
        source.materialize_changeovers(key, batch_refs=frozenset(refs))
    rows = comparison_rows(source, batch_refs=None if scope.batch_ref is None else refs)
    members, machine_change_scope = _machine_change_members(source, batch_ref=scope.batch_ref)
    changed_rows = (
        [row for row in rows if row["operation_ref"] in members and operation_change(row)[1]]
        if source.arrangement_available("reference")
        else []
    )
    op_label_refs = {row["operation_ref"] for row in changed_rows}
    occupancy_batch_refs = None if scope.batch_ref is None else refs
    for key in ("reference", source.selected_ref):
        if source.arrangement_available(key):
            op_label_refs.update(
                row["operation_ref"] for row in source.resource_occupancy(key, batch_refs=occupancy_batch_refs)[0]
            )
    operation_labels = source.operation_labels(op_label_refs)
    catalog = source.resource_catalog
    resource_refs = {row["ref"] for row in catalog} | set(source.occupied_machines)
    resource_business_codes = source.resource_business_codes(resource_refs)
    return ComparisonReads(
        before_delivery,
        after_delivery,
        whole_summaries,
        impacts,
        source.calendar_archive,
        catalog,
        resource_business_codes,
        rows,
        changed_rows,
        members,
        machine_change_scope,
        operation_labels,
    )


def _resource_engine(
    source: DecisionSource, scope, refs: Sequence[str], reads: ComparisonReads
) -> ResourceWindowMetrics:
    """全批直接复用 ``source.resources``（命中预计算汇总与统一缓存键）；单批独立建窗并按目标批次过滤双侧。"""
    if scope.batch_ref is None:
        return source.resources
    start, end = source.window_bounds
    return ResourceWindowMetrics(
        ResourceWindowInput(
            start,
            end,
            lambda: ArchivedCalendar(
                archived_calendar_tables(reads.calendar_archive), source_ref=source.run["run_ref"]
            ),
            reads.resource_catalog,
            source.arrangement_available("reference"),
            side_tasks=lambda key: source.resource_occupancy(key, batch_refs=refs)[0],
            task_intervals=lambda key: source.resource_occupancy(key, batch_refs=refs)[1],
            actual_occupancy_refs=lambda key: source.resource_occupancy(key, batch_refs=refs)[2],
            computation_key=source.computation_key,
            budget=source.occupancy_budget,
        )
    )


def _resource_comparison(source: DecisionSource, scope, refs: Sequence[str], reads: ComparisonReads):
    start, end = source.window_bounds
    selected_ref = source.selected_ref
    catalog = reads.resource_catalog
    engine = _resource_engine(source, scope, refs, reads)
    engine.prepare_windows(("reference", selected_ref), catalog, DEFAULT_PRESSURE_THRESHOLD)
    before_windows = {resource["ref"]: engine.window_row("reference", resource["ref"]) for resource in catalog}
    after_windows = {resource["ref"]: engine.window_row(selected_ref, resource["ref"]) for resource in catalog}
    resources = []
    for resource in catalog:
        ref = resource["ref"]
        before_row, after_row = before_windows[ref], after_windows[ref]
        previous, current = before_row["peak_utilization"], after_row["peak_utilization"]
        resources.append(
            {
                "resource_ref": ref,
                "kind": resource["kind"],
                "business_code": reads.resource_business_codes.get(ref),
                "label": resource["label"],
                "before": {
                    "state": public_pressure_state(before_row["state"]),
                    "peak_utilization": previous,
                },
                "after": {
                    "state": public_pressure_state(after_row["state"]),
                    "peak_utilization": current,
                },
                "delta": None if previous is None or current is None else current - previous,
            }
        )
    resource_common = {
        "metric_version": RESOURCE_METRIC_VERSION,
        "source": "archived_resource_calendar",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "time_basis": "factory_local",
        "cohort_basis": "all_saved_candidates_and_admission_official",
        "before": {kind: engine.summary("reference", kind) for kind in KINDS},
        "after": {kind: engine.summary(selected_ref, kind) for kind in KINDS},
        "cohort": source.resource_cohort["resources"],
        "batch_refs": refs,
        "resource_view": source.resource_view,
        "run_ref": source.run["run_ref"],
    }
    resource_metrics = (
        engine.metrics("reference", keys=ALL_RESOURCE_METRIC_KEYS),
        engine.metrics(selected_ref, keys=ALL_RESOURCE_METRIC_KEYS),
    )
    return resources, resource_common, resource_metrics, (before_windows, after_windows)


def _projection(source, scope, refs, reads: ComparisonReads):
    before_delivery, after_delivery = reads.before_delivery, reads.after_delivery
    batches, before_by_ref, after_by_ref, comparable_by_ref = delivery_rows(
        before_delivery, after_delivery, reads.impacts, refs
    )
    rows = reads.comparison_rows
    generation, baseline = comparison_metadata(source, rows, scope)
    old_changeovers, new_changeovers = (_changeovers(source, key, refs) for key in ("reference", source.selected_ref))
    old_cost, new_cost = _changeover_cost(old_changeovers), _changeover_cost(new_changeovers)
    resources, resource_common, resource_metrics, resource_windows = _resource_comparison(source, scope, refs, reads)
    machine_changes, machine_change_metrics, machine_change_evidence = _machine_changes(
        source,
        reads.changed_rows,
        members=reads.machine_change_members,
        scope=reads.machine_change_scope,
        operation_labels=reads.operation_labels,
    )
    missing_resources = sum(
        source.unplaced_occupancy_count(key, frozenset(refs)) for key in ("reference", source.selected_ref)
    )
    # 比较批次与取舍用的共同排齐集合各要两侧汇总：比较批次是整轮受理范围时取归档汇总，否则是单个批次、现算这一对；
    # 共同排齐集合是比较批次的子集，为空没有可汇总的批次，等长即同一范围、复用比较批次那对，只有整轮的真子集现算。
    # 两处现算不会同时发生：一次比较至多现算一对汇总。
    if reads.whole_summaries is None:
        before_summary, after_summary = delivery_summaries(
            [before_by_ref[ref] for ref in refs], [after_by_ref[ref] for ref in refs]
        )
    else:
        before_summary, after_summary = reads.whole_summaries
    common_refs = common_completed_refs(before_by_ref, after_by_ref)
    if not common_refs:
        common = empty_common_completed_delivery()
    else:
        if len(common_refs) == len(refs):
            common_before, common_after = before_summary, after_summary
        else:
            common_before, common_after = delivery_summaries(
                [before_by_ref[ref] for ref in common_refs], [after_by_ref[ref] for ref in common_refs]
            )
        common = common_completed_delivery_over(
            common_refs, before_by_ref, after_by_ref, comparable_by_ref, (common_before, common_after)
        )
    result = {
        "candidate": source.saved_candidate_catalog(source.selected_ref),
        "generation": generation,
        "baseline": baseline,
        "time_scope": _time_scope(source),
        "batch_ref": scope.batch_ref,
        "batch_refs": refs,
        "batches": batches,
        "resources": resources,
        "resource_common": resource_common,
        "summary": {
            "before": {**before_summary, "changeovers": old_cost},
            "after": {**after_summary, "changeovers": new_cost},
        },
        "machine_changes": machine_changes,
        "resource_scope_complete": not bool(missing_resources),
        "resource_scope_unknown_rows": missing_resources,
        "basis": {
            "comparison": "candidate_minus_admission_official",
            "batch_scope": "admission_selected_batches",
            "delivery": "complete_captured_batch_operations",
            "resources": "same_range_daily_peak_available_occupancy",
            "changeovers": "same_range_scheduled_operation_type_changes",
        },
    }
    result["tradeoffs"] = candidate_tradeoffs(
        source,
        batches,
        common,
        machine_change_metrics=machine_change_metrics,
        machine_change_evidence=machine_change_evidence,
        resource_metrics=resource_metrics,
        resource_windows=resource_windows,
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
        requested = {
            "kind": "dashboard-candidate-comparison",
            "candidate_ref": scope.candidate_ref,
            "batch_ref": scope.batch_ref,
            **COMPARISON_TIME_POLICY,
        }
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
        reads = read_comparison(source, scope, refs)
        source.seal()
    return _projection(source, scope, refs, reads), snapshot
