"""One candidate's full immutable admission comparison, independent of viewport."""

from core.models.workbench_run_analysis import delivery_metrics, operation_metrics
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
    analysis_state,
    comparison_metadata,
    comparison_rows,
    delivery_rows,
)


def _operation_changes(source, rows):
    """The candidate's operation changes against the admission plan (``operation_metrics``). Without a captured
    official plan nothing is compared: each operation still in the plan is unknown, the decision matrix's state, and
    neither a newly scheduled operation counts as adjusted nor a machine change as zero."""
    if source.arrangement_available("reference"):
        return operation_metrics(rows)
    scope = source.active_operation_refs
    return (unavailable_operation_change_metrics(scope), {"operation_count": len(scope), "changed_operation_refs": []})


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


def read_candidate_analysis(conn, candidate_ref, *, bind_snapshot, require_scope):
    """续读先按归属标量核范围（``require_scope``），另一读法的票不再装配决策来源与解码候选摘要。"""
    reference(candidate_ref)
    read_scope = {"kind": "run-candidate-full-analysis", "candidate_ref": candidate_ref}
    store = CandidateStore(conn)
    with store.snapshot():
        run_ref = store.candidate_run(candidate_ref)
        require_scope(read_scope)
        source = analysis_source(store, run_ref, candidate_ref)
        source.preload_official()
        snapshot = bind_snapshot(read_scope, analysis_state(source))
        refs = source.batch_refs
        before = source.delivery("reference")
        after = source.delivery_detail(candidate_ref)
        batches, _, _, comparable_by_ref = delivery_rows(
            before, after, source.impacts_by_batch_refs(candidate_ref, refs), refs
        )
        rows = comparison_rows(source)
        changes, operations = _operation_changes(source, rows)
        _, baseline = comparison_metadata(source, rows)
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
    return data, snapshot
