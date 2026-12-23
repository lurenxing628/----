"""Compose public projections and keep their snapshot evidence off the wire."""

from __future__ import annotations

from typing import Any, Dict, Optional, Set, Tuple

from core.infrastructure.wire_codec import ProjectResponse
from core.services.workbench.facts.calendar_days import CalendarDayQueries
from core.services.workbench.facts.calendar_inputs import facts_calendar_encoder, unread_calendar_encoder
from core.services.workbench.facts.gantt_graph import gantt_graph_summary
from core.services.workbench.facts.project_frame import ProjectFrame

from .baseline import PlanBaselineFacts, PlanBaselineSummaryRead, project_plan_baseline_summary
from .calendar import PlanCalendarRead, plan_calendar_dto, plan_calendar_queries
from .calendar_context import SelectedPlanContext
from .delivery import PlanDeliveryAdmission, plan_delivery_view
from .occupancy import PlanOccupancy, VersionOccupancy

_Capacity = Tuple[Dict[str, Any], Dict[str, Any]]


def plan_process_order(history: Dict[str, Any]) -> Dict[str, Any]:
    """An official plan's process order is the one frozen into its gantt graph at adoption."""
    basis = "run_admission" if history["source_kind"] == "candidate_adoption" else "trial_creation"
    return {"state": "available", "basis": basis, "issues": []}


def read_gantt_node_count(context, version: int, scoped_batch_ids: Optional[Set[str]]) -> int:
    """The summary's node count: the history head's ``op_count`` for the full plan, else the version's rows on
    ``scoped_batch_ids`` unioned with ``ScheduleCriticalChain``."""
    if scoped_batch_ids is None:
        return context.history(version)["op_count"]
    return context.repo.count_scoped_gantt_nodes(version, scoped_batch_ids)


def plan_gantt_summary(node_count: int, *, scoped: bool) -> Dict[str, Any]:
    """``scoped``: the count covers a time range's batches, complete when it has none; a full plan's never is."""
    return gantt_graph_summary("full_plan", node_count, nodes_complete=scoped and node_count == 0)


class _CapacityFrame:
    """The selection's calendar and occupancy registered in one kernel frame, run after the read snapshot closed;
    ``detailed`` asks for the calendar's windows and every occupancy segment (the capacity page), else only the
    multi-operation segments (the workspace summary). Other contributors may join ``frame`` before it runs."""

    def __init__(
        self, calendar: PlanCalendarRead, *, selected: SelectedPlanContext, occupancy: VersionOccupancy, detailed: bool
    ) -> None:
        self.calendar, self.selected, self.occupancy, self.detailed = calendar, selected, occupancy, detailed
        self.frame = ProjectFrame(calendar.ids["machine"], calendar.ids["operator"])
        self.frame.calendar(
            unread_calendar_encoder(calendar.machines, calendar.operators)
            if calendar.rows is None
            else facts_calendar_encoder(calendar.rows, machines=calendar.machines, operators=calendar.operators)
        )
        self.days = CalendarDayQueries(self.frame)
        self.queries = plan_calendar_queries(self.days, calendar, selected=selected)
        if self.queries is not None:
            self.days.submit(need_pieces=detailed, need_owned=False)
        self.plan_occupancy = PlanOccupancy(
            self.frame, selected=selected, occupancy=occupancy, sources=calendar.rows, include_segments=detailed
        )

    def dtos(self, response: ProjectResponse, *, scope, resources) -> _Capacity:
        """The calendar and occupancy DTOs from the response of ``frame``."""
        calendar_dto, calendar_facts = plan_calendar_dto(
            self.calendar,
            self.queries,
            self.days.decode(response),
            scope=scope,
            resources=resources,
            selected=self.selected,
            occupancy=self.occupancy,
            include_windows=self.detailed,
        )
        return calendar_dto, self.plan_occupancy.dto(response, calendar_facts, scope=scope)


def plan_capacity_projections(
    calendar: PlanCalendarRead, *, scope, resources, selected: SelectedPlanContext, occupancy: VersionOccupancy
) -> _Capacity:
    """The selection's calendar and occupancy DTOs from one kernel frame of their own (``_CapacityFrame``)."""
    capacity = _CapacityFrame(calendar, selected=selected, occupancy=occupancy, detailed=True)
    return capacity.dtos(capacity.frame.run(), scope=scope, resources=resources)


def workspace_projections(
    *,
    scope,
    resources,
    occupancy: VersionOccupancy,
    baseline: PlanBaselineSummaryRead,
    selected: SelectedPlanContext,
    calendar: PlanCalendarRead,
    delivery: PlanDeliveryAdmission,
    gantt_node_count: int,
    registered_resource_keys: Set[Tuple[str, str]],
) -> Tuple[Dict[str, Any], PlanBaselineFacts, Dict[str, Any]]:
    """``occupancy`` is this version's frozen occupancy segments of its scoped rows, the calendar selection's rows.
    所选范围的日历、工序可行性与占用共用现场容量帧；交付按版本资料独立投影，有诊断依据时同帧计算超期核对。"""
    baseline_dto, baseline_facts = project_plan_baseline_summary(
        baseline, scope=scope, registered_resource_keys=registered_resource_keys
    )
    capacity = _CapacityFrame(calendar, selected=selected, occupancy=occupancy, detailed=False)
    if delivery.cached_version_bytes is None and delivery.diagnosis_evidence is None:
        planned = delivery.request()
        planned.request.contribute(capacity.frame)
        response = capacity.frame.run()
        calendar_dto, occupancy_dto = capacity.dtos(response, scope=scope, resources=resources)
        plan_delivery = planned.delivery(planned.request.decode(response))
        for item in plan_delivery.items:
            item["delay_diagnosis"] = None
        delivery.store_projected_no_diagnosis(plan_delivery)
    else:
        response = capacity.frame.run()
        calendar_dto, occupancy_dto = capacity.dtos(response, scope=scope, resources=resources)
        plan_delivery = delivery.project()
    delivery_dto = plan_delivery_view(scope, plan_delivery)
    state = delivery_dto["summary"]["state"]
    delivery_dto = dict(delivery_dto, state="available" if state == "complete" else state)
    public = {
        "baseline": baseline_dto,
        "calendar": calendar_dto,
        "occupancy": occupancy_dto,
        "delivery_risks": delivery_dto,
        "process_order": plan_process_order(baseline.history),
    }
    return public, baseline_facts, plan_gantt_summary(gantt_node_count, scoped=scope.range_start is not None)
