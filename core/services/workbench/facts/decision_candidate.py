"""Pure candidate cards shared by archive builders and decision readers."""

from .decision_metrics import candidate_metrics
from .decision_selection import selection_roles


def project_candidate_summary(row, tasks, facts, batch_refs, basis, delivery_items, *, operation_scope, catalog):
    """The decision card of a candidate this run just built: its ``catalog`` card of the same archive (identity,
    ``status``, ``completeness`` and business facts) with the decision metrics, their coverage and its selection roles."""
    coverage, values = candidate_metrics(row, tasks, facts, batch_refs, saved=catalog["metrics"],
                                         delivery_items=delivery_items, operation_scope=operation_scope)
    return {**catalog, "coverage": coverage, "metrics": values, "selection_role": selection_roles(row, basis)}
