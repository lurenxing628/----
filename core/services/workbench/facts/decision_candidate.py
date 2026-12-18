"""Pure candidate cards shared by archive builders and decision readers."""

from .decision_metrics import candidate_metrics


def project_candidate_summary(row, tasks, facts, batch_refs, selection, delivery_items, delivery_summary, *, operation_scope,
                              catalog):
    """The decision card of a candidate this run just built: its ``catalog`` card of the same archive (identity,
    ``status``, ``completeness`` and business facts) with the decision metrics, their coverage and its selection roles."""
    coverage, values = candidate_metrics(row, tasks, facts, batch_refs, saved=catalog["metrics"],
                                         delivery_items=delivery_items, delivery_summary=delivery_summary,
                                         operation_scope=operation_scope)
    roles = ["recommended"] if row["candidate_ref"] == selection["selected_candidate_ref"] else []
    return {**catalog, "coverage": coverage, "metrics": values,
            "selection_role": roles + catalog["representative_objectives"]}
