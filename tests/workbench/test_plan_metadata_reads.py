"""Catalog metadata stays streaming and retains exact persisted time semantics."""

import pytest

from core.models.workbench_plan_scope import PlanCatalogScope
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository
from tests.workbench.plan_read_support import plan_read_api  # noqa: F401


def _complete_capture_catalog(api, collection):
    """Keep the direct service call as an oracle for the HTTP catalog route."""
    with api.db() as conn:
        conn.execute("PRAGMA query_only=1")
        reader = WorkbenchPlanQueryService(conn)
        with reader.read_snapshot() as context:
            data, _ = reader.catalog_page(context, PlanCatalogScope(collection, 20), None)
            return data["plans"]


def test_catalog_streams_history_without_complete_capture(plan_api, monkeypatch):
    expected_history = _complete_capture_catalog(plan_api, "history")

    def no_full_capture(*args, **kwargs):
        pytest.fail("Catalog must not materialize complete plan arrangements")

    monkeypatch.setattr(SchedulePlanQueryRepository, "list_schedule_rows", no_full_capture)
    history = plan_api.read(collection="history")["data"]["plans"]
    assert history == expected_history
    assert plan_api.ref() in {row["plan_ref"] for row in history}

