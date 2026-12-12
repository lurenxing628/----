"""Shared optimizer session state: archive observations, stable target views and action records."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from functools import partial
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Sequence, Tuple

from core.algorithm_contracts.changeover_events import EMPTY_CHANGEOVER_BACKGROUND, MachineChangeoverBackground
from core.algorithm_contracts.resource_occupancy import ResourceOccupancy
from core.algorithm_contracts.resource_pool import ResourcePool
from core.algorithm_contracts.types import OpForScheduleAlgo, ScheduleResult
from core.algorithms.evaluation_completion import prepare_evaluation_context
from core.models.batch import Batch
from core.models.objective import target_objectives_for

from .optimizer.graph.ready import GraphStageBundle
from .optimizer.graph.stages import IteratedGreedyStage, ProfileStage, RepairStage
from .optimizer.local_search import LocalSearchStage
from .optimizer.search_report import OptimizationSearchReportState
from .optimizer.search_stage import SearchStage
from .optimizer.search_state import OptimizerSearchState
from .optimizer.shared_archive import (
    ArchiveObservation,
    CandidateArchiveRef,
    PartialScopeKey,
    ScheduleEvaluation,
    ScheduleScoreScope,
    SharedArchiveIdentities,
    SharedScheduleArchive,
)
from .optimizer.shared_budget import SharedSearchBudget, SharedSearchSkip
from .optimizer.shared_decode import DecodeAccounting, SharedDecodeSession
from .schedule_candidate_plan import search_origin

if TYPE_CHECKING:
    from core.algorithms.greedy.scheduler import GreedyScheduler


@dataclass
class GoalView:
    objective: str
    state: OptimizerSearchState
    report: OptimizationSearchReportState
    stages: List[SearchStage] = field(default_factory=list)
    graph_bundle: Optional[GraphStageBundle] = None
    local_stage: Optional[LocalSearchStage] = None
    entry_id: Optional[int] = None
    candidate: Optional[Dict[str, Any]] = None
    prepared: bool = False
    stage_index: int = 0
    first_opportunity_selected: bool = False
    stage_charged_seconds: Dict[int, float] = field(default_factory=dict)


@dataclass
class SharedProcessLedger:
    """Single run-wide budget, decode accounting, archive identities, best-score tracker, and event/action/bridge streams."""

    budget: SharedSearchBudget
    accounting: DecodeAccounting
    identities: SharedArchiveIdentities = field(default_factory=SharedArchiveIdentities)
    events: List[Dict[str, Any]] = field(default_factory=list)
    actions: List[Dict[str, Any]] = field(default_factory=list)
    bridges: List[Dict[str, Any]] = field(default_factory=list)
    _best_complete: Dict[str, Tuple[float, ...]] = field(default_factory=dict, init=False, repr=False)
    _best_partial: Dict[PartialScopeKey, Dict[str, Tuple[float, ...]]] = field(
        default_factory=dict, init=False, repr=False
    )
    improvement_counts: Dict[str, int] = field(init=False)

    def __post_init__(self) -> None:
        self.improvement_counts = dict.fromkeys(self.budget.target_objectives, 0)

    @property
    def primary_objective(self) -> str:
        return self.budget.target_objectives[0]

    @property
    def target_objectives(self) -> Tuple[str, ...]:
        return self.budget.target_objectives

    def observe_verified(
        self,
        scope: ScheduleScoreScope,
        evaluations: Mapping[str, ScheduleEvaluation],
    ) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
        """Update run-wide best scores from one verified observation; return ``(initialized, improved)``."""
        if not scope.components_known:
            return (), ()
        best = self._best_complete if scope.is_complete else self._best_partial.setdefault(scope.group_key, {})
        initialized: List[str] = []
        improved: List[str] = []
        for objective in self.budget.target_objectives:
            score = tuple(evaluations[objective].score)
            previous = best.get(objective)
            if previous is None:
                best[objective] = score
                initialized.append(objective)
            elif score < previous:
                best[objective] = score
                improved.append(objective)
                if scope.is_complete:
                    self.improvement_counts[objective] += 1
        return tuple(initialized), tuple(improved)

    def record_event(
        self,
        fact: Dict[str, Any],
        *,
        search_objective: str,
        phase: str,
        parent_entry_id: Optional[int] = None,
    ) -> int:
        event = {
            "search_objective": search_objective,
            "phase": phase,
            "verified": False,
            "entry_id": None,
            "improved_objectives": [],
            "parent_entry_id": parent_entry_id,
            **fact,
        }
        event["event_id"] = len(self.events) + 1
        self.events.append(event)
        return event["event_id"]

    def record_action(self, action: Dict[str, Any], *, decoder_calls_before: int) -> int:
        action_id = len(self.actions) + 1
        initial_construction = (
            decoder_calls_before == 0 and self.accounting.actual_decoder_calls > decoder_calls_before
        )
        self.actions.append({"action_id": action_id, **action, "initial_construction": initial_construction})
        return action_id


class SharedSearch:
    """Own archive observations and refresh stable target views only at action boundaries.

    Elapsed times are the run budget's (``budget.clock`` since ``budget.started_at``).
    """

    def __init__(
        self,
        *,
        archive: SharedScheduleArchive,
        ledger: SharedProcessLedger,
    ) -> None:
        self.archive = archive
        self.ledger = ledger
        self.budget = ledger.budget
        # The decode session records its events through this search: open_shared_search attaches it right after
        # construction.
        self.decode_session: SharedDecodeSession
        self.views: Dict[str, GoalView] = {}
        self.phase = "preparation"
        self.search_objective = archive.primary_objective
        self.events = self.ledger.events
        self.actions = self.ledger.actions
        self.bridges = self.ledger.bridges
        self.initial_entry_id: Optional[int] = None
        self.first_complete_elapsed_ms: Optional[int] = None
        self.evidence_event_ids: Dict[int, int] = {}

    def open_view(self, objective: str) -> GoalView:
        """Register one target's stable view; its report observes into this search on the run budget's clock."""
        report = OptimizationSearchReportState(
            objective_name=objective, started_at=self.budget.started_at, candidate_clock=self.budget.clock,
            candidate_observer=partial(self.observe, objective),
            candidate_acceptance_observer=partial(self.accept, objective),
            reference_capture_observer=partial(self.capture, objective),
        )
        view = self.views[objective] = GoalView(objective, OptimizerSearchState(), report)
        return view

    def record_event(self, fact: Dict[str, Any]) -> int:
        return self.ledger.record_event(
            fact,
            search_objective=self.search_objective,
            phase=self.phase,
            parent_entry_id=self.archive.current_entry(self.search_objective),
        )

    def observe(self, objective: str, *, candidate: Dict[str, Any], origin: str,
                verified: bool, elapsed_ms: int) -> None:
        receipt = candidate["decode_receipt"]
        source = search_origin(candidate, receipt, search_objective=objective, phase=self.phase, origin=origin)
        archive_ref: CandidateArchiveRef = candidate["archive_ref"]
        observed: Optional[ArchiveObservation] = archive_ref.take_observation()
        if observed is None:
            observed = ArchiveObservation(entry_id=archive_ref.entry_id, reused=True,
                                          reason=None if verified else "validation_unknown")
        entry_id = observed.entry_id
        retained = entry_id in self.archive
        if retained and verified:
            self.archive.finish_observation(observed, candidate, origin=source)
        entry = self.archive.entry(entry_id) if retained else None
        initialized: Tuple[str, ...] = ()
        improved: Tuple[str, ...] = ()
        if entry is not None and verified:
            initialized, improved = self.ledger.observe_verified(entry.score_scope, entry.evaluations)
        strict_improvements = (list(improved)
                               if entry is not None and verified and entry.score_scope.is_complete else [])
        if retained:
            self.decode_session.bind_observation(receipt, observed.entry_id, verified, candidate=candidate)
        event_source = {key: value for key, value in source.items() if key != "repair_decision"}
        event: Dict[str, Any] = dict(event_source, event_type="archive_observation", elapsed_ms=elapsed_ms,
                                    verified=verified, entry_id=observed.entry_id, reason=observed.reason,
                                    content_reused=observed.reused, restored=observed.restored,
                                    initialized_objectives=list(initialized),
                                    improved_objectives=strict_improvements, decode_receipt=dict(receipt))
        event_id = self.record_event(event)
        event = self.events[-1]
        if entry is not None and verified:
            event["evaluations"] = {target: {"field_order": list(evaluation.field_order),
                                              "score": list(evaluation.score)}
                                    for target, evaluation in entry.evaluations.items()}
            event["score_scope"] = entry.score_scope
            if not entry.score_scope.is_complete:
                event["partial_group_improved_objectives"] = list(improved)
            if self.initial_entry_id is None:
                self.initial_entry_id = entry_id
            if entry_id not in self.evidence_event_ids or observed.restored:
                self.evidence_event_ids[entry_id] = event_id
            if entry.score_scope.is_complete and self.first_complete_elapsed_ms is None:
                self.first_complete_elapsed_ms = elapsed_ms
            if entry.score_scope.is_complete:
                for target in self.archive.target_objectives:
                    if not self.archive.starting_entries(target):
                        self.archive.set_starting_entries(target, (entry_id,))
                    if self.archive.current_entry(target) is None:
                        self.archive.accept_exploration(target, entry_id)

    def accept(self, objective: str, *, candidate: Dict[str, Any]) -> None:
        entry_id = candidate["archive_ref"].entry_id
        if entry_id in self.archive:
            self.archive.accept_exploration(objective, entry_id)

    def capture(self, objective: str, *, before: Dict[str, Any], after: Optional[Dict[str, Any]],
                started_at: float, finished_at: float, decoder_executed: bool, reference_kind: str) -> None:
        before_id = before["archive_ref"].entry_id
        after_id = after["archive_ref"].entry_id if after is not None else None
        bridge = {
            "search_objective": objective, "phase": self.phase, "before_entry_id": before_id,
            "after_entry_id": after_id, "elapsed_ms": max((finished_at - started_at) * 1000.0, 0.0),
            "started_elapsed_ms": max(int((started_at - self.budget.started_at) * 1000), 0),
            "finished_elapsed_ms": max(int((finished_at - self.budget.started_at) * 1000), 0),
            "same_arrangement": before_id == after_id if before_id is not None and after_id is not None else None,
            "decoder_executed": decoder_executed, "reference_kind": reference_kind,
        }
        bridge["source_event_id"] = self.record_event(dict(bridge, event_type="reference_capture",
            elapsed_ms=bridge["finished_elapsed_ms"], current_elapsed_ms=bridge["elapsed_ms"]))
        self.bridges.append(bridge)

    def sync(self, view: GoalView) -> None:
        entry_id = self.archive.selected_entry(view.objective)
        if entry_id is not None and view.entry_id != entry_id:
            view.candidate = self.archive.view(entry_id, objective=view.objective)
            view.candidate["archive_ref"] = CandidateArchiveRef(entry_id)
            view.entry_id = entry_id
        candidate = view.candidate
        if candidate is None or entry_id is None:
            return
        view.report.sync_best_reference(candidate, origin=str(self.archive.evidence_origin(entry_id)["origin"]))
        view.state.best = candidate
        if view.graph_bundle is not None:
            view.graph_bundle.state.best = candidate
            for stage in view.graph_bundle.stages:
                if isinstance(stage, IteratedGreedyStage) and stage.run.search is not None:
                    search = stage.run.search
                    incumbent = search.best
                    # Its own improvement, observed as verified while retained (its decode receipt is bound to
                    # the entry), already has the right reference context. Align only the comparison pointer;
                    # a genuine new parent still uses pending_adoption.
                    if (incumbent is not None and incumbent["archive_ref"].entry_id == entry_id
                            and "observation_bound" in incumbent["decode_receipt"]):
                        search.best = candidate
        if view.local_stage is not None:
            view.local_stage.best = candidate

    def run_action(self, view: GoalView, stage: SearchStage, *, initial: bool = False) -> None:
        clock = self.budget.clock
        started_at, before_events = clock(), len(self.events)
        before_complete = self.first_complete_elapsed_ms
        before_decoder_calls = self.ledger.accounting.actual_decoder_calls
        before_new, before_reused = self.decode_session.new_decisions, self.decode_session.reused_decisions
        self.search_objective, self.phase = view.objective, stage.name
        skip_reason = None
        with self.archive.retention_scope():
            self.sync(view)
            try:
                try:
                    stage.run_task()
                except SharedSearchSkip as skipped:
                    skip_reason = skipped.reason
                # No target's comparison reference changes while a generator decides acceptance.
                for target_view in self.views.values():
                    self.sync(target_view)
            finally:
                self._refresh_active_entries()
            new_events = self.events[before_events:]
        finished_at = clock()
        view.stage_charged_seconds[id(stage)] = view.stage_charged_seconds.get(id(stage), 0.0) + max(
            finished_at - started_at, 0.001)
        skip_reason = skip_reason or next((event.get("reason") for event in reversed(new_events)
            if event.get("event_type") == "decode_skipped"), None)
        new_decisions = self.decode_session.new_decisions - before_new
        reused_decisions = self.decode_session.reused_decisions - before_reused
        improvements = list(dict.fromkeys(target for event in new_events for target in event["improved_objectives"]))
        self.budget.record_action(view.objective, stage.name, finished_at - started_at,
            new_decisions=new_decisions, reused_decisions=reused_decisions, improved_objectives=improvements,
            first_complete=before_complete is None and self.first_complete_elapsed_ms is not None,
            initial=initial, skip_reason=skip_reason)
        self.ledger.record_action(
            {
                "search_objective": view.objective, "phase": stage.name,
                "started_elapsed_ms": max(int((started_at - self.budget.started_at) * 1000), 0),
                "finished_elapsed_ms": max(int((finished_at - self.budget.started_at) * 1000), 0),
                "elapsed_ms": max((finished_at - started_at) * 1000.0, 0.0),
                "evaluation_count": sum(event.get("event_type") == "archive_observation" for event in new_events),
                "verified_evaluation_count": sum(
                    event["verified"] and event.get("event_type") == "archive_observation" for event in new_events
                ),
                "new_decisions": new_decisions, "reused_decisions": reused_decisions, "skip_reason": skip_reason,
                "improved_objectives": improvements,
            },
            decoder_calls_before=before_decoder_calls,
        )

    def _refresh_active_entries(self) -> None:
        """Replace archive roots with the candidates that paused generators actually hold."""
        active = set()

        def retain(candidate: Optional[Dict[str, Any]]) -> Optional[int]:
            entry_id = candidate["archive_ref"].entry_id if candidate is not None else None
            if entry_id in self.archive:
                active.add(entry_id)
            return entry_id

        for view in self.views.values():
            best = view.state.best
            current_id = best["archive_ref"].entry_id if best is not None else None
            if view.local_stage is not None and view.local_stage.local_state is not None:
                current_id = retain(view.local_stage.local_state.current)
            starts: List[int] = []
            if view.graph_bundle is not None:
                for stage in view.graph_bundle.stages:
                    if isinstance(stage, ProfileStage):
                        for elite in stage.pool.elites:
                            retain(elite["candidate"])
                        for elite in stage.pool.active_parents:
                            retain(elite["candidate"])
                    elif isinstance(stage, (RepairStage, IteratedGreedyStage)):
                        for elite in stage.run.pool.elites:
                            retain(elite["candidate"])
                        for elite in stage.run.pool.active_parents:
                            retain(elite["candidate"])
                    if not isinstance(stage, IteratedGreedyStage):
                        continue
                    run = stage.run
                    retain(run.pending_adoption)
                    if run.search is None:
                        continue
                    search = run.search
                    if search.reference is not None:
                        current_id = retain(search.reference.candidate)
                    for entry in search.solution_pool.entries:
                        entry_id = retain(entry.candidate)
                        if entry_id is not None and entry_id not in starts:
                            starts.append(entry_id)
                    for entry in search.decoded_entries.values():
                        retain(entry.candidate)
            self.archive.set_starting_entries(view.objective, starts)
            if current_id is not None:
                self.archive.accept_exploration(view.objective, current_id)
        self.archive.set_active_entries(active)


def open_shared_search(
    *, objective_name: str, scheduler: GreedyScheduler, operations: List[OpForScheduleAlgo], batches: Dict[str, Batch],
    required_hours_by_op_id: Mapping[int, float], seed_results: List[ScheduleResult],
    historical_occupancies: Tuple[ResourceOccupancy, ...],
    downtime_map: Dict[str, List[Tuple[datetime, datetime]]], resource_pool: ResourcePool,
    graph_ready_context: Optional[Dict[str, Any]], start_dt: datetime, end_date: date, readiness_gate_enabled: bool,
    ledger: SharedProcessLedger,
    changeover_background: MachineChangeoverBackground = EMPTY_CHANGEOVER_BACKGROUND,
    expected_operations: Optional[Sequence[OpForScheduleAlgo]] = None,
    pre_excluded_failures: Sequence[Dict[str, Any]] = (),
) -> SharedSearch:
    """The shared search over one run input, bound to the run's ``SharedProcessLedger``.

    The run's static evaluation facts are prepared once: they name the archive's expected operations and batches
    and score every decode. The run's start, window end and readiness gate enter the decode session once; the
    clock, budget, decode accounting and archive identities come from ``ledger``.
    """
    evaluation_context = prepare_evaluation_context(
        batches=batches,
        expected_operations=operations if expected_operations is None else expected_operations,
        seed_results=seed_results,
        changeover_background=changeover_background,
    )
    targets = target_objectives_for(objective_name)
    archive = SharedScheduleArchive(
        objective_name, targets, evaluation_context.batch_by_op_id,
        evaluation_context.batch_ids, identities=ledger.identities,
    )
    search = SharedSearch(archive=archive, ledger=ledger)
    search.decode_session = SharedDecodeSession(
        archive=archive, budget=ledger.budget, scheduler=scheduler, operations=operations, batches=batches,
        required_hours_by_op_id=required_hours_by_op_id, seed_results=seed_results,
        historical_occupancies=historical_occupancies, downtime_map=downtime_map, resource_pool=resource_pool,
        graph_ready_context=graph_ready_context, start_dt=start_dt, end_date=end_date,
        readiness_gate_enabled=readiness_gate_enabled, event_sink=search.record_event,
        evaluation_context=evaluation_context, accounting=ledger.accounting,
        pre_excluded_failures=pre_excluded_failures)
    return search


__all__ = ["GoalView", "SharedProcessLedger", "SharedSearch", "open_shared_search"]
