"""One decision read: the archived source under its caller's read snapshot and the sealed load
its projection runs from once the snapshot closes."""

from dataclasses import dataclass
from functools import partial
from typing import Any, Callable, Optional, Tuple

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
    opens a snapshot of its own."""
    return DecisionSource(CandidateStore(conn), run_ref, admitted_query=admitted_query)


@dataclass(frozen=True)
class DecisionLoad:
    """One decision view read inside its snapshot: its resolved scope and its projection over the sealed source,
    run after the snapshot closes without a query (``project``)."""

    scope: Any
    _projection: Callable[[], Any]

    def project(self) -> Any:
        return self._projection()


def sealed_load(source: DecisionSource, scope, projection: Callable[..., Any], *args, **kwargs) -> DecisionLoad:
    """Seal ``source`` once the view's read step took out everything ``projection(source, *args, **kwargs)`` reads."""
    source.seal()
    return DecisionLoad(scope, partial(projection, source, *args, **kwargs))
