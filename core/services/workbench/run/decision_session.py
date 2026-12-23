"""One decision read: the archived source under its caller's read snapshot, its binding scope and the sealed load
its projection runs from once the snapshot closes."""

from dataclasses import dataclass
from functools import partial
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from core.models.enums import RUN_TERMINAL_STATES
from core.services.workbench.facts.candidate_store import CandidateStore
from data.repositories.workbench_run_repo import WorkbenchRunRepository

from .decision_source import AdmittedDecisionQuery, DecisionSource


def read_run_version(conn, run_ref: str) -> Tuple[Optional[Tuple[Any, ...]], bool]:
    """Read the run-job version tuple by primary key and whether the run has reached a terminal state."""
    version = WorkbenchRunRepository(conn).run_version(run_ref)
    return version, version is not None and version[1] in RUN_TERMINAL_STATES


def decision_source(conn, run_ref, *, admitted_query: AdmittedDecisionQuery) -> DecisionSource:
    """A decision view's source under the read snapshot its caller holds (``candidate_read_snapshot``): no view
    opens a snapshot of its own. The route checks the fields its request fixes against a continuation's token
    before the read (``known_decision_fields``); the view then reads only what its binding compares and its own
    admission checks (the run's head, saved decision header, context, memberships and candidate summaries, the
    official projection an official comparison's ``state()`` names, a named batch, resource or machine), binds its
    snapshot (``bind_snapshot``) and only after that materializes the wide archives its projection measures: the
    candidates' saved tasks, the admitted calendar and the run's saved historical work."""
    return DecisionSource(CandidateStore(conn), run_ref, admitted_query=admitted_query)


@dataclass(frozen=True)
class DecisionLoad:
    """One decision view read inside its snapshot: the binding it issued and its projection over the sealed source,
    run after the snapshot closes without a query (``project``)."""

    snapshot: Any
    _projection: Callable[[], Any]

    def project(self) -> Any:
        return self._projection()


def sealed_load(source: DecisionSource, snapshot, projection: Callable[..., Any], *args, **kwargs) -> DecisionLoad:
    """Seal ``source`` once the view's read step took out everything ``projection(source, *args, **kwargs)`` reads."""
    source.seal()
    return DecisionLoad(snapshot, partial(projection, source, *args, **kwargs))


def decision_snapshot_scope(source, **view):
    """The read binding of one decision view: its comparison scope plus the view's own filters."""
    return {"kind": "run-decision", **source.scope, **view}


def known_process_filters(filters: Mapping[str, Any]) -> Dict[str, Any]:
    """The process filters a request fixes, shared by the process GET and export: an omitted candidate or objective
    resolves against the archive (``resolve_process_filters``) and is compared once the read binds."""
    return {
        key: value
        for key, value in filters.items()
        if value is not None or key not in ("process_candidate_ref", "objective")
    }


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
