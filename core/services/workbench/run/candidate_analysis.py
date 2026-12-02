"""One candidate's full immutable admission comparison, independent of viewport."""

from core.models.workbench_run_analysis import delivery_deltas, delivery_metrics, operation_metrics
from core.models.workbench_run_candidate import reference
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.decision_metrics import unavailable_operation_change_metrics
from core.services.workbench.facts.delivery_projection import delivery_summary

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
    return (unavailable_operation_change_metrics(scope),
            {"operation_count": len(scope), "changed_operation_refs": []})


def read_candidate_analysis(conn, candidate_ref, *, bind_snapshot):
    reference(candidate_ref)
    store = CandidateStore(conn)
    with store.snapshot():
        source = analysis_source(store, candidate_ref)
        snapshot = bind_snapshot({"kind": "run-candidate-full-analysis", "candidate_ref": candidate_ref}, analysis_state(source))
        refs = source.batch_refs
        before = source.delivery("reference")
        after = source.delivery_detail(candidate_ref)
        batches, _, _, comparable_by_ref = delivery_rows(before, after, refs)
        old_metrics = delivery_metrics(before, delivery_summary(before))
        metrics = delivery_metrics(after, delivery_summary(after))
        comparable = all(comparable_by_ref.values())
        rows = comparison_rows(source)
        changes, operations = _operation_changes(source, rows)
        _, baseline = comparison_metadata(source, rows)
        data = {"candidate_ref": candidate_ref, "run_ref": source.run["run_ref"],
                "baseline": baseline, "batch_count": len(refs), "batches": batches,
                "metrics": {**metrics, **changes}, "before_metrics": old_metrics,
                "delivery_deltas": delivery_deltas(old_metrics, metrics, comparable=comparable),
                "operations": operations,
                "basis": {"scope": "full_candidate_and_full_admission_baseline", "batch_scope": "admission_selected_batches",
                          "operation_identity": "permanent_operation_reference", "comparison": "candidate_minus_admission_official",
                          "recommendation": None}}
        return data, snapshot
