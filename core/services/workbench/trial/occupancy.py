"""Resource occupancy: completed production replaces its reservation, non-anchored rows retain their
historical actual segments (partial reports, paused truncated positive segments, and unanchored full
reports) alongside their planned reservation, and closed-out unarranged members retain their actuals.

Occupancy is a tuple of ``(start, end, machine_ref, operator_ref)`` segments keyed by permanent
resource references.
"""

from datetime import datetime
from typing import AbstractSet, Any, Dict, Mapping, NamedTuple, Optional, Tuple

from core.models.workbench_execution import ExecutionProjection
from core.services.execution.projection import (
    ReportTimeline,
    actual_period,
    execution_report_timeline,
)
from core.services.workbench.facts.changeovers import has_valid_execution_reports
from core.services.workbench.facts.run_input_codec import restore_execution_projection
from core.services.workbench.run.schedule_row_constraints import Segment

Span = Tuple[datetime, datetime]


class ReportedExecution(NamedTuple):
    """One operation's live execution parsed once from its ledger projection (``trial.facts.project_live``): its
    report timeline (``execution_report_timeline``), what the operation occupies, its confirmed finish and its first
    actual start.

    The confirmed finish stays None until the whole operation is complete; segments are the operation's positive
    historical report segments (including a paused truncated open segment) that identify at least a machine or an
    operator, in time order; ``actual_resources`` is the ``(machine_ref, operator_ref)`` it actually runs on
    (``ReportTimeline.actual_resources``).
    """

    execution: Dict[str, Any]
    timeline: ReportTimeline
    segments: Tuple[Segment, ...]
    confirmed_finish: Optional[datetime]
    first_actual_start: Optional[datetime]
    actual_resources: Tuple[Optional[str], Optional[str]]


class ArchivedExecution(NamedTuple):
    """One archived execution snapshot (a draft admission's or a saved scenario's) parsed once: what the operation
    occupies, its confirmed finish, its first actual start and its actual resources, all as ``ReportedExecution``
    holds them."""

    execution: Dict[str, Any]
    segments: Tuple[Segment, ...]
    confirmed_finish: Optional[datetime]
    first_actual_start: Optional[datetime]
    actual_resources: Tuple[Optional[str], Optional[str]]


def _timeline_segments(timeline: ReportTimeline) -> Tuple[Segment, ...]:
    return tuple(
        (seg.start, seg.end, seg.actual_machine_ref, seg.actual_operator_ref)
        for seg in timeline.history_segments
        if seg.actual_machine_ref is not None or seg.actual_operator_ref is not None
    )


def reported_projection(
    projection: ExecutionProjection,
    snapshot: Dict[str, Any],
) -> ReportedExecution:
    """Build current reported execution from a typed ExecutionProjection via ``execution_report_timeline``."""
    timeline = execution_report_timeline(projection)
    confirmed_finish = actual_period(projection)[1] if projection.execution_state == "complete" else None
    return ReportedExecution(
        snapshot,
        timeline,
        _timeline_segments(timeline),
        confirmed_finish,
        timeline.first_actual_start,
        timeline.actual_resources,
    )


def reported_archive(execution: Dict[str, Any]) -> ArchivedExecution:
    """Parse one already-admitted archived execution snapshot via ``restore_execution_projection``
    and ``execution_report_timeline``."""
    projection = restore_execution_projection(execution)
    timeline = execution_report_timeline(projection)
    segments = _timeline_segments(timeline)
    confirmed_finish = actual_period(projection)[1] if projection.execution_state == "complete" else None
    return ArchivedExecution(
        execution, segments, confirmed_finish, timeline.first_actual_start, timeline.actual_resources
    )


class UnarrangedActuals(NamedTuple):
    """One unarranged operation with valid historical actuals and what it occupies: ``segments`` are its positive
    historical report segments (including paused truncated segments) on their own resources, in time order."""

    operation_ref: str
    operation: Mapping[str, Any]
    segments: Tuple[Segment, ...]


def _archived_segments(execution: Dict[str, Any]) -> Tuple[Segment, ...]:
    return reported_archive(execution).segments


def closed_out_actuals(origin) -> Tuple[UnarrangedActuals, ...]:
    """The closed-out source members without a trial row whose completed actuals stay real work on the current side's
    resources (``TrialOrigin.bind_admission``), in the origin's member order: each internal one, with the actual
    segments of the draft admission's execution snapshot, which the current side's capacity counts
    (``trial.capacity.resource_sides``). Even if such a member later exits ``TrialOrigin.effective_refs`` via
    ``IDENTITY_CHANGED`` (after voiding and deletion), capacity still counts the admission's historical actual
    occupancy. A draft, its saved scenario and the history read the same admission, so all three count the same work;
    its segments are parsed once per admission, shared with ``admission_actuals``
    (``TrialOrigin.admission_actual_segments``)."""
    return tuple(
        UnarrangedActuals(ref, member["operation"], origin.admission_actual_segments(ref, _archived_segments))
        for ref, member in origin.unarranged.items()
        if member["closed_out"] and member["operation"]["source"] == "internal"
    )


def admission_actuals(origin, active_refs: AbstractSet[str]) -> Tuple[UnarrangedActuals, ...]:
    """Valid historical internal work the current side holds no row of, which precedes its changeovers: each valid
    reported internal operation of the draft admission's execution scope (``origin.admission["execution"]``, the
    source's members, the active chassis's plan rows and the work reported into the source window,
    ``trial.facts.read_execution_facts``) outside ``active_refs`` (the operation refs of the current side's rows,
    ``TrialEvaluation.active_refs``) with a positive historical segment (completed, WIP, or paused truncated). The
    closed-out members and unscheduled paused/WIP operations without a trial row are among them, and so is historical
    work outside the trial, as a candidate's changeovers count its run archive's
    (``facts.changeovers.unarranged_actual_arrangements``). Each operation is the admission's
    (``TrialOrigin.execution_operation``); a draft, its saved scenario and the history read the same admission, so all
    three count the same work, parsed once per admission (``TrialOrigin.admission_actual_segments``)."""
    result = []
    for ref, execution in origin.admission["execution"].items():
        if ref in active_refs or not has_valid_execution_reports(execution):
            continue
        operation = origin.execution_operation(ref)
        if operation["source"] != "internal":
            continue
        segments = origin.admission_actual_segments(ref, _archived_segments)
        if segments:
            result.append(UnarrangedActuals(ref, operation, segments))
    return tuple(result)


def planned_occupancy(span: Span, arrangement: Dict[str, Any]) -> Tuple[Segment, ...]:
    """Planned reservation occupancy for one arranged span; zero-length point events occupy nothing."""
    start, end = span
    if start == end:
        return ()
    return ((start, end, arrangement["machine_ref"], arrangement["operator_ref"]),)


def holds_completed_anchor(original: Mapping[str, Any], execution: Mapping[str, Any]) -> bool:
    """Whether a trial row still stands on the completed actuals its draft fixed it at: the draft anchored it there
    (execution anchor basis ``completed_actuals``) and its stage's execution (``execution``, the live one for a draft,
    the saved one for a scenario) is still complete.

    Such a row is history (``run.schedule_row_constraints.COMPLETED_ACTUAL``): it occupies that stage's positive report
    segments on their own resources even after they were corrected (the row then also reports
    ``scenario_execution_anchor_outdated``), and claims no outside work before the source window. A row whose
    completion was revoked or demoted since is an ordinary planned reservation again, checked like one."""
    anchor = original.get("execution_anchor")
    return anchor is not None and anchor["basis"] == "completed_actuals" and execution["execution_state"] == "complete"
