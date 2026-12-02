"""One decision read session: the archived source under one read snapshot and its binding scope."""

from contextlib import contextmanager
from typing import Any, Iterator, Optional, Tuple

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
