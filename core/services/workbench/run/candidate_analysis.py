"""One candidate's full immutable admission comparison, independent of viewport."""

from core.models.workbench_run_analysis import delivery_metrics, metric
from core.models.workbench_run_baseline import compare_operation_arrangements
from core.models.workbench_run_candidate import reference
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.decision_metrics import (
    METRIC_DEFINITIONS_BY_KEY,
    closed_out_delivery_batch_refs,
    delivery_metric_values,
    metric_delta,
    unavailable_operation_change_metrics,
)
from core.services.workbench.facts.delivery_projection import known_delivery_batch_refs

from .candidate_comparison import (
    analysis_source,
    comparison_metadata,
    delivery_rows,
)


def _operation_changes(source):
    """The candidate's operation changes against the admission plan (``compare_operation_arrangements``). Without a
    captured official plan nothing is compared: each operation still in the plan is unknown, the decision matrix's
    state, and neither a newly scheduled operation counts as adjusted nor a machine change as zero."""
    scope = source.active_operation_refs
    if not source.arrangement_available("reference"):
        return (
            unavailable_operation_change_metrics(scope),
            {"operation_count": len(scope), "changed_operation_refs": []},
        )
    old = source.operation_arrangements("reference")
    new = source.operation_arrangements(source.selected_ref)
    old_intervals = source.task_intervals("reference")
    new_intervals = source.task_intervals(source.selected_ref)
    members = sorted(scope)
    changed, machines = [], 0
    for ref in members:
        before, after = old.get(ref), new.get(ref)
        change, machine = compare_operation_arrangements(
            before,
            after,
            before_interval=old_intervals[before["row_ref"]] if before is not None else None,
            after_interval=new_intervals[after["row_ref"]] if after is not None else None,
        )
        if change:
            changed.append(ref)
        if machine:
            machines += 1
    metrics = {
        "changed_operation_count": metric(len(changed), len(changed), 0, len(members)),
        "machine_change_count": metric(machines, machines, 0, len(members)),
    }
    return metrics, {"operation_count": len(members), "changed_operation_refs": changed}


def _delivery_metric_deltas(sides, *, comparable):
    """全方案候选减排产时正式计划的两条交付差值，与方案对比同一套规则（``delivery_metric_values`` + ``metric_delta``）：
    每条带状态，缺值、不适用与交付依据或实绩时间不同（``comparable`` 为假，``delivery_basis_changed``）时带原因。
    ``sides`` 是两侧的 ``(批次交付行, delivery_summary)``，先基准后候选。"""
    old, new = (
        delivery_metric_values(
            summary, covered_refs=known_delivery_batch_refs(rows), closed_out_refs=closed_out_delivery_batch_refs(rows)
        )
        for rows, summary in sides
    )
    return {
        key: metric_delta(METRIC_DEFINITIONS_BY_KEY[key], new[key], old[key], delivery_comparable=comparable)
        for key in ("overdue_count", "total_tardiness_hours")
    }


def read_candidate_analysis(conn, candidate_ref):
    reference(candidate_ref)
    store = CandidateStore(conn)
    with store.snapshot():
        run_ref = store.candidate_run(candidate_ref)
        source = analysis_source(store, run_ref, candidate_ref)
        source.preload_official()
        refs = source.batch_refs
        before = source.delivery("reference")
        after = source.delivery_detail(candidate_ref)
        batches, _, _, comparable_by_ref = delivery_rows(
            before, after, source.impacts_by_batch_refs(candidate_ref, refs), refs
        )
        changes, operations = _operation_changes(source)
        _, baseline = comparison_metadata(source)
        # 两侧都是整轮受理批次：交付汇总就是各自归档时内核算好的那份（``side_delivery_summary``），不再发帧。
        old_summary, new_summary = (
            source.side_delivery_summary("reference"),
            source.side_delivery_summary(candidate_ref),
        )
    old_metrics, metrics = delivery_metrics(before, old_summary), delivery_metrics(after, new_summary)
    deltas = _delivery_metric_deltas(
        ((before, old_summary), (after, new_summary)), comparable=all(comparable_by_ref.values())
    )
    data = {
        "candidate_ref": candidate_ref,
        "run_ref": source.run["run_ref"],
        "baseline": baseline,
        "batch_count": len(refs),
        "batches": batches,
        "metrics": {**metrics, **changes},
        "before_metrics": old_metrics,
        "delivery_metric_deltas": deltas,
        "operations": operations,
        "basis": {
            "scope": "full_candidate_and_full_admission_baseline",
            "batch_scope": "admission_selected_batches",
            "operation_identity": "permanent_operation_reference",
            "comparison": "candidate_minus_admission_official",
            "recommendation": None,
        },
    }
    return data
