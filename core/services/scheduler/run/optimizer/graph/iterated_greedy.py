"""Iterated greedy over the decoded operation order of the incumbent graph candidate.

Each iteration destroys part of the reference order with one of three OR-Tools-style neighbourhoods
(time window, resource window, tardy/random; successful-generator continuation, adaptive size), parks the removed
operations at their latest feasible rank and re-inserts them one at a time at the best of a bounded
set of topologically valid ranks, judged by the formal SGS decode. Trial decodes resume from the
reference decode's checkpoints; the iteration's final order is decoded in full again and must
reproduce the resumed trial bit for bit (fail-loud otherwise). The walk accepts by simulated annealing
with exponential cooling and restarts from a small solution pool after stagnation. Every complete
decode is also an improve-only candidate for the incumbent. The stage retains its iteration and
decode caps while the common decode session owns admission, actual costs and shared request reuse.

The parent order is the parent's decoded start-time operation order with its explicit resource overrides
(``parent_from_candidate``); re-decoding it under the IG context may reproduce the parent or drift, and that
drift is search freedom (2026-09-18: pick-sequence identities and pinned resources measured worse). Reference
captures are accounted as captures (reproduced or divergent), not as rejected or improving search decodes.
"""
from __future__ import annotations

import random
from collections import OrderedDict
from typing import TYPE_CHECKING, Any, Callable, Dict, NamedTuple, Optional, Tuple
from typing import OrderedDict as OrderedDictType

from core.algorithms.greedy.dispatch.sgs_checkpoint import CHECKPOINT_FIELD, DecodeCheckpoint, decode_output_contents
from core.errors import ValidationError
from core.services.scheduler.run.optimizer.graph_ready_profiles import GraphReadyWeightProfile
from core.services.scheduler.run.optimizer.shared_budget import SharedSearchSkip
from core.services.scheduler.run.optimizer.shared_decode import SharedDecodeSession

from .iterated_greedy_acceptance import (
    ExponentialCooling,
    PoolEntry,
    SolutionPool,
    TemperatureScale,
    profile_identity,
    sa_accept,
)
from .iterated_greedy_checkpoints import CheckpointStore
from .iterated_greedy_contract import (
    BudgetExhausted,
    IteratedGreedyLimits,
    ig_decode_profile,
)
from .iterated_greedy_incumbent import IGIncumbentTracker
from .iterated_greedy_incumbent import feasible_candidate as _feasible
from .iterated_greedy_moves import IGParent
from .iterated_greedy_neighborhoods import GeneratorRotation, build_generators
from .iterated_greedy_reference import adopt_incumbent, reference_for_iteration
from .iterated_greedy_start import start_reference
from .repair_decisions import RepairDecision

if TYPE_CHECKING:
    from core.services.scheduler.run.optimizer.search_report import OptimizationSearchReportState

_STOP_BY_BUDGET = ("time_budget", "decode_budget", "decode_would_overrun", "estimated_decode_cost")
__all__ = ["IteratedGreedySearch"]


class _PendingOutput(NamedTuple):
    """A resumed trial's native output, held until the full decode of the same order must reproduce it."""

    order: Tuple[int, ...]
    contents: Any
    score: Tuple[float, ...]


class IteratedGreedySearch:
    def __init__(self, *, limits: IteratedGreedyLimits, parent: IGParent, profile: GraphReadyWeightProfile, pool: Any,
                 evaluate: Callable[..., Dict[str, Any]], metrics_by_op_id: Dict[int, Dict[str, Any]],
                 seed: int, report_state: OptimizationSearchReportState, report: Dict[str, Any],
                 decode_session: SharedDecodeSession) -> None:
        self.limits = limits
        self.parent = parent
        self.profile = ig_decode_profile(profile)
        self.pool = pool
        self.evaluate = evaluate
        self.decode_session = decode_session
        self.last_decode_skip: Optional[SharedSearchSkip] = None
        self.metrics = metrics_by_op_id
        # The run's start and its budget clock and deadline are the session's.
        self.start_dt = decode_session.start_dt
        self.seed = int(seed)
        self.budget = decode_session.budget
        self.report_state = report_state
        self.report = report
        self.rnd = random.Random(self.seed * 7919 + 17)
        # Pool sampling must not change the destroy/reinsert random stream.
        self.pool_rnd = random.Random("graph-ready-ig-pool:" + str(self.seed))
        self.generators = build_generators(limits.generators, initial_size=limits.destruction_size,
                                           max_size=limits.max_destruction_size)
        self.rotation = GeneratorRotation(self.generators)
        self.checkpoints = CheckpointStore(limits.checkpoint_count)
        self.cooling = ExponentialCooling(limits.temperature_ratio_start, limits.temperature_ratio_end)
        self.scale = TemperatureScale()
        self.solution_pool = SolutionPool(limits.pool_size)
        self.scores: Dict[Tuple[int, ...], Tuple[Tuple[float, ...], bool]] = {}
        self.scored_decodes = 0
        # Only the latest resumed trial awaits its full decode, so at most one complete decode's rows are held; a
        # trial of another order expires the held one together with its phase-local score.
        self.pending_output: Optional[_PendingOutput] = None
        # Annotate with typing.OrderedDict: subscripting collections.OrderedDict needs Python 3.9 (PEP 585).
        self.decoded_entries: OrderedDictType[Tuple[int, ...], PoolEntry] = OrderedDict()
        self.incumbent = IGIncumbentTracker(pool=pool, report_state=report_state, report=report)
        self.reference: Optional[PoolEntry] = None
        self.non_improving = 0
        self.idle_iterations = 0
        self.rejected_iterations = 0
        self.improved_incumbent = False
        self.started = self.budget.clock()

    @property
    def best(self) -> Optional[Dict[str, Any]]:
        return self.incumbent.best

    @best.setter
    def best(self, candidate: Optional[Dict[str, Any]]) -> None:
        self.incumbent.adopt_best(candidate)

    def _require_best(self) -> Dict[str, Any]:
        """The stage installs the incumbent before any pool seeding or decode."""
        best = self.best
        if best is None:
            raise RuntimeError("Iterated greedy has no incumbent candidate.")
        return best

    # ---- driver -------------------------------------------------------------------------------------------------------
    def _start_reference(self) -> None:
        """Choose an existing quality tier and formally check an optional constructive start."""
        start_reference(self)

    def adopt_incumbent(self, candidate: Dict[str, Any], profile: Optional[GraphReadyWeightProfile]) -> None:
        """Another stage improved the incumbent: base the walk on it, as OR-Tools LNS bases on the shared best."""
        adopt_incumbent(self, candidate, profile)

    def _set_parent(self, parent: IGParent, profile: GraphReadyWeightProfile) -> None:
        effective = ig_decode_profile(profile)
        before = (self.parent.batch_order, self.parent.inherited, profile_identity(self.profile))
        after = (parent.batch_order, parent.inherited, profile_identity(effective))
        self.parent, self.profile = parent, effective
        if before != after:
            self.scores.clear()
            self.pending_output = None
            self.decoded_entries.clear()

    def _reference_for_iteration(self) -> PoolEntry:
        return reference_for_iteration(self)

    def _accept_walk(self, entry: PoolEntry, reference: PoolEntry) -> None:
        self.scale.observe(entry.score, reference.score)
        self.solution_pool.refresh(entry)
        if entry.score <= reference.score:
            accepted = True
        else:
            progress = (self.budget.clock() - self.started) / max(self.budget.deadline - self.started, 1e-9)
            temperature = self.cooling.temperature(self.scale.value, progress)
            secondary = self.cooling.temperature(self.scale.secondary, progress)
            accepted = sa_accept(entry.score, reference.score, temperature=temperature, u=self.rnd.random(),
                                 secondary_temperature=secondary)
        if accepted:
            self.reference = entry

    def _require_budget(self) -> None:
        now = self.budget.clock()
        if now >= self.budget.deadline:
            raise BudgetExhausted("time_budget")
        if self.report["decodes"] >= self.limits.max_decodes:
            raise BudgetExhausted("decode_budget")

    def _record_local_reuse(self, execution_kind: str, candidate: Optional[Dict[str, Any]] = None) -> None:
        """Describe local trial/reference reuse without inventing a decoder call or archive improvement.

        A reused reference names its own decode; a reused phase-local trial score has no candidate."""
        request_id = entry_id = None
        if candidate is not None:
            request_id, entry_id = candidate["decode_receipt"]["request_id"], candidate["archive_ref"].entry_id
        self.decode_session.record_local_reuse(
            execution_kind=execution_kind, objective_name=self.report["objective_name"],
            request_id=request_id, entry_id=entry_id)

    # ---- decoding and incumbent acceptance ----------------------------------------------------------------------------
    def _score_trial(self, order: Tuple[int, ...], reference: PoolEntry) -> Optional[Tuple[Tuple[float, ...], bool]]:
        self.last_decode_skip = None
        known = self.scores.get(order)
        if known is not None:
            self._record_local_reuse("local_trial_reused")
            return known
        resume = self.checkpoints.best_for(reference.checkpoints, base_order=reference.order, trial_order=order)
        if resume is not None:
            budget = self.budget
            if (self.report["decodes"] + 1 >= self.limits.max_decodes
                    or (not budget.can_afford_decode("sgs_resume", reserve_full=True)
                        and budget.can_afford_decode("sgs_full"))):
                resume = None
        try:
            candidate = self._decode_trial(order, resume=resume, reference=reference)
        except SharedSearchSkip as exc:
            self.last_decode_skip = exc
            if exc.reason == "estimated_decode_cost":
                raise BudgetExhausted(exc.reason) from exc
            return None
        score = tuple(candidate["score"])
        feasible = _feasible(candidate)
        scored = (score, feasible)
        receipt = candidate["decode_receipt"]
        self.scores[order] = scored
        self.scored_decodes += int(receipt["actual_decoder_calls"] > 0)
        verified = receipt["verified"]
        if resume is not None and not verified:
            self._remember_output(order, candidate)
            if feasible and (self.best is None or score < tuple(self.best["score"])):
                verified_entry = self._decode_entry(order)
                if verified_entry is None:
                    return None
                return verified_entry.score, True
        return scored

    def _decode_trial(self, order: Tuple[int, ...], *, resume: Optional[DecodeCheckpoint],
                      reference: PoolEntry) -> Dict[str, Any]:
        """Trial decode of an order derived from ``reference``; large orders also reuse the reference's exact tail."""
        return self._decode(order, resume=resume)

    def _decode_entry(self, order: Tuple[int, ...], *, redecode_reason: Optional[str] = None,
                      capture_of: Optional[Dict[str, Any]] = None) -> Optional[PoolEntry]:
        """Full decode with checkpoints; must reproduce an earlier resumed decode of the same order.

        ``capture_of`` is the known solution this decode only re-captures under the IG context (None for search
        decodes)."""
        self.last_decode_skip = None
        known = self.decoded_entries.get(order)
        if known is not None:
            self.decoded_entries.move_to_end(order)
            self._record_local_reuse("reference_reused", known.candidate)
            return known
        pending = self.pending_output is not None and self.pending_output.order == order
        recapture = order in self.scores and not pending
        request, captured = self.checkpoints.request_for(len(order))
        if redecode_reason is None:
            if pending:
                redecode_reason = "validate_trial"
            elif recapture:
                redecode_reason = "capture_checkpoints"
        try:
            candidate = self._decode(order, checkpoints=request, redecode_reason=redecode_reason, capture_of=capture_of)
        except SharedSearchSkip as exc:
            self.last_decode_skip = exc
            if exc.reason == "estimated_decode_cost":
                # This required full reconstruction cannot become affordable as run time decreases.
                raise BudgetExhausted(exc.reason) from exc
            return None
        feasible = _feasible(candidate)
        score = tuple(candidate["score"])
        self.scores[order] = (score, feasible)
        self.scored_decodes += int(candidate["decode_receipt"]["actual_decoder_calls"] > 0)
        if not feasible:
            return None
        # A capture refused mid-decode disables checkpoints; its partial snapshots are not a resumable set.
        entry = PoolEntry(order=order, score=score, candidate=candidate, decoded_order=True,
                          checkpoints=captured if self.checkpoints.enabled else [],
                          batch_order=self.parent.batch_order, resource_overrides=self.parent.inherited, profile=self.profile)
        self.decoded_entries[order] = entry
        while len(self.decoded_entries) > self.solution_pool.size:
            self.decoded_entries.popitem(last=False)
        return entry

    @staticmethod
    def _equivalence_violation() -> None:
        raise ValidationError("GraphReady 迭代贪心的断点续排结果与全量解码不一致，系统已停止排产。",
                              field="graph_ready_iterated_greedy",
                              details={"reason": "decode_checkpoint_equivalence_violation"})

    def _remember_output(self, order: Tuple[int, ...], candidate: Dict[str, Any]) -> None:
        held = self.pending_output
        # ``_score_trial`` decodes only an unscored order and a held trial keeps its score until released, so the
        # held trial is of another order: release it before freezing the new complete output.
        if held is not None:
            self._take_output(held.order)
        self.pending_output = _PendingOutput(
            order, decode_output_contents(candidate["results"], candidate["summary"]), candidate["score"])

    def _take_output(self, order: Tuple[int, ...]) -> Optional[_PendingOutput]:
        """The held trial of ``order``, released with its phase-local score: a trial is held only after
        ``_score_trial`` scored it, and ``_set_parent`` drops the held trial together with the scores."""
        held = self.pending_output
        if held is None or held.order != order:
            return None
        self.pending_output = None
        del self.scores[order]
        return held

    def _decode(self, order: Tuple[int, ...], *, resume: Optional[DecodeCheckpoint] = None,
                checkpoints: Optional[Any] = None, redecode_reason: Optional[str] = None,
                capture_of: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        decision = RepairDecision(self.parent.batch_order, order, self.parent.inherited)
        decode_kwargs: Dict[str, Any] = {"redecode_reason": redecode_reason}
        if resume is not None:
            decode_kwargs["decode_resume"] = resume
        if checkpoints is not None:
            decode_kwargs["decode_checkpoints"] = checkpoints
        try:
            candidate = self.evaluate(profile=self.profile, order=decision.batch_order,
                                      repair=(decision, self.parent.prepared),
                                      before_decode=self._before_decode, **decode_kwargs)
        except ValidationError as exc:
            # Only a checkpoint error of a decode that resumed nothing degrades; a resumed mismatch can only be a
            # real bug and stays loud.
            if checkpoints is None or resume is not None or exc.field != CHECKPOINT_FIELD:
                raise
            # Capture refused or lost before the decode finished: degrade to plain full decodes.
            self.checkpoints.disable()
            return self._decode(order, redecode_reason=redecode_reason, capture_of=capture_of)
        receipt = candidate["decode_receipt"]
        verified = receipt["verified"]
        if resume is not None and not verified:
            self.incumbent.observe_trial(candidate)
        else:
            expected = self._take_output(order)
            if expected is not None:
                actual = (decode_output_contents(candidate["results"], candidate["summary"]), candidate["score"])
                if actual != (expected.contents, expected.score):
                    self._equivalence_violation()
            self._consider_for_incumbent(candidate, capture_of=capture_of)
        return candidate

    def _before_decode(self) -> None:
        self._require_budget()
        self.report["decodes"] += 1

    def _consider_for_incumbent(self, candidate: Dict[str, Any], *, capture_of: Optional[Dict[str, Any]]) -> None:
        improved = self.incumbent.consider(candidate, capture_of=capture_of)
        self.improved_incumbent = improved or self.improved_incumbent

    def _finish_report(self) -> None:
        report = self.report
        report["status"] = "strict_improvement" if report["accepted"] else "no_strict_improvement"
        if not report["decodes"] and report["stop_reason"] in _STOP_BY_BUDGET:
            report["status"] = "skipped_by_budget"
