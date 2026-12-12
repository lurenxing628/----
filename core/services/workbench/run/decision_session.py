"""One decision read session: the archived source under one read snapshot and its binding scope."""

from contextlib import contextmanager
from typing import Any, Dict, Iterator, Mapping, Optional, Tuple

from core.models.enums import RUN_TERMINAL_STATES
from core.services.workbench.facts.candidate_store import CandidateStore
from data.repositories.workbench_run_repo import WorkbenchRunRepository

from .decision_source import AdmittedDecisionQuery, DecisionSource


def read_run_version(conn, run_ref: str) -> Tuple[Optional[Tuple[Any, ...]], bool]:
    """Read the run-job version tuple by primary key and whether the run has reached a terminal state."""
    version = WorkbenchRunRepository(conn).run_version(run_ref)
    return version, version is not None and version[1] in RUN_TERMINAL_STATES


@contextmanager
def decision_read(
    conn,
    run_ref,
    *,
    admitted_query: AdmittedDecisionQuery,
) -> Iterator[DecisionSource]:
    """One read snapshot's decision source.

    Every decision read prepares this source and binds its snapshot token before projecting from it.
    """
    store = CandidateStore(conn)
    with store.snapshot():
        yield DecisionSource(store, run_ref, admitted_query=admitted_query)


def decision_snapshot_scope(source, **view):
    """The read binding of one decision view: its comparison scope plus the view's own filters."""
    return {"kind": "run-decision", **source.scope, **view}


def known_process_filters(filters: Mapping[str, Any]) -> Dict[str, Any]:
    """The process filters a request fixes, shared by the process GET and export: an omitted candidate or objective
    resolves against the archive (``resolve_process_filters``) and is compared once the read binds."""
    return {key: value for key, value in filters.items()
            if value is not None or key not in ("process_candidate_ref", "objective")}


def known_resource_filters(filters: Mapping[str, Any]) -> Mapping[str, Any]:
    """The resource filters a resource GET fixes: an hour heatmap binds the span it shows (``resource_view``), not
    the requested focus, so that span is compared once the view binds."""
    if filters["section"] == "resource-days" or filters["grain"] != "hour":
        return filters
    return {key: value for key, value in filters.items() if key not in ("display_start", "display_end")}


def known_decision_fields(kind: str, run_ref: str, admitted_query: AdmittedDecisionQuery) -> Dict[str, Any]:
    """The fields of a decision read's binding its request fixes, checked with the filters it fixes against a
    continuation's token (``ReadBinding.require_scope_fields``) once the run is found and before any archive loads:
    ``kind``, the run, the resource view, each comparison field and the window the request names. The archive's
    defaults and what the view resolves are compared once the read binds."""
    known: Dict[str, Any] = {"kind": kind, "run_ref": run_ref, "resource_view": admitted_query.resource_view}
    if admitted_query.comparison_mode is not None:
        known["comparison_mode"] = admitted_query.comparison_mode
    if admitted_query.reference_candidate_ref is not None:
        known["reference"] = {"kind": "candidate", "candidate_ref": admitted_query.reference_candidate_ref}
    if admitted_query.selected_candidate_ref is not None:
        known["selected_candidate_ref"] = admitted_query.selected_candidate_ref
    if admitted_query.window is not None:
        known["range_start"] = admitted_query.window.start.isoformat()
        known["range_end"] = admitted_query.window.end.isoformat()
    return known
