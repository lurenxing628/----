"""Exact SQL pagination over one durable directory snapshot, merged with in-memory session runs."""

from typing import Any, Dict, Optional, Sequence

from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.shared.pagination import page_dict

from .history_storage import RunHistoryStore


def _catalog_payload(
    scope,
    rows,
    total,
    run_count,
    *,
    active_run: Optional[Dict[str, Any]] = None,
    recent_failures: Sequence[Dict[str, Any]] = (),
):
    offset = (scope.page - 1) * scope.size
    return {
        "runs": rows,
        "active_run": active_run,
        "recent_failures": list(recent_failures),
        "page": page_dict(scope.page, scope.size, total, has_more=offset + scope.size < total),
        "run_count": run_count,
        "state": scope.state,
        "sort": scope.sort,
        "order": scope.order,
        "nulls": "last",
        "tie_breaker": "run_ref_same_order",
        "time_scope": {
            "accepted_from": scope.accepted_from,
            "accepted_to": scope.accepted_to,
            "field": "accepted_at",
            "boundary": "inclusive_dates",
            "time_basis": "factory_local",
        },
    }


class WorkbenchRunHistoryQueryService:
    def __init__(self, conn):
        self.conn = conn

    def latest_catalog(
        self,
        scope,
        *,
        active_run: Optional[Dict[str, Any]] = None,
        recent_failures: Sequence[Dict[str, Any]] = (),
    ):
        with candidate_read_snapshot(self.conn):
            store = RunHistoryStore(self.conn)
            run_count = store.repo.count_jobs()
            rows, total = store.read_page(scope, run_count=run_count)
            return _catalog_payload(
                scope,
                rows,
                total,
                run_count,
                active_run=active_run,
                recent_failures=recent_failures,
            )
