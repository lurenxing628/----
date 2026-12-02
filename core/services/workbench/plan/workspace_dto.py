"""Compose public projections and keep their snapshot evidence off the wire."""

from __future__ import annotations

from typing import Any, Dict, Optional, Set, Tuple

from core.services.workbench.facts.gantt_graph import gantt_graph_summary, project_scoped_gantt_graph

from .baseline import PlanBaselineFacts, PlanBaselineResolution, build_plan_baseline_summary
from .calendar import project_plan_calendar
from .delivery import read_plan_delivery
from .occupancy import SeedSegmentsRead, project_plan_occupancy


def plan_process_order(history: Dict[str, Any]) -> Dict[str, Any]:
    """An official plan's process order is the one frozen into its gantt graph at adoption."""
    basis = "run_admission" if history["source_kind"] == "candidate_adoption" else "trial_creation"
    return {"state": "available", "basis": basis, "issues": []}


def plan_gantt_graph(context, version: int, scoped_batch_ids: Optional[Set[str]], *, include_nodes: bool) -> Dict[str, Any]:
    """The official gantt graph, scoped to ``scoped_batch_ids`` (None: the full plan).

    Summary reads avoid fetching and decoding ``gantt_graph_json``.
    """
    if not include_nodes:
        if scoped_batch_ids is None:
            return gantt_graph_summary("full_plan", context.history(version)["gantt_node_count"], nodes_complete=False)
        count = context.repo.count_scoped_gantt_nodes(version, scoped_batch_ids)
        return gantt_graph_summary("full_plan", count, nodes_complete=count == 0)
    graph = project_scoped_gantt_graph(context.gantt_graph(version), scoped_batch_ids)
    return {**graph, "node_count": len(graph["nodes"]), "nodes_complete": True}


def workspace_projections(
    conn,
    *,
    entry,
    scope,
    resources,
    seed_read: SeedSegmentsRead,
    baseline_resolution: PlanBaselineResolution,
    registered_resource_keys: Set[Tuple[str, str]],
    logger,
    context,
) -> Tuple[Dict[str, Any], PlanBaselineFacts, Dict[str, Any]]:
    """``seed_read`` is the workspace's execution-seed segments of its scoped rows, the calendar selection's rows."""
    baseline, baseline_facts = build_plan_baseline_summary(
        entry=entry,
        scope=scope,
        context=context,
        resolution=baseline_resolution,
        registered_resource_keys=registered_resource_keys,
    )
    selected = context.calendar_selection(entry, scope)
    calendar, calendar_facts = project_plan_calendar(
        conn, scope=scope, resources=resources, selected=selected, seed_read=seed_read, include_windows=False
    )
    occupancy = project_plan_occupancy(
        scope=scope, calendar_facts=calendar_facts, selected=selected, include_segments=False
    )
    delivery = read_plan_delivery(entry=entry, scope=scope, context=context, scoped_rows=selected.rows, logger=logger)
    state = delivery["summary"]["state"]
    delivery = dict(delivery, state="available" if state == "complete" else state)
    version = entry.version
    scoped_batch_ids = {row["batch_id"] for row in selected.rows} if scope.range_start is not None else None
    gantt_graph = plan_gantt_graph(context, version, scoped_batch_ids, include_nodes=False)
    public = {
        "baseline": baseline,
        "calendar": calendar,
        "occupancy": occupancy,
        "delivery_risks": delivery,
        "process_order": plan_process_order(baseline_resolution.history),
    }
    return public, baseline_facts, gantt_graph
