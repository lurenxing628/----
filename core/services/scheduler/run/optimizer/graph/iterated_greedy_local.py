"""Bound large IG neighbourhood enumeration under common decode admission."""
from __future__ import annotations

from typing import TYPE_CHECKING

from .iterated_greedy_iteration import IGIteration
from .iterated_greedy_joint import joint_orders, joint_removed
from .iterated_greedy_moves import insertion_positions, park
from .iterated_greedy_screen import InsertionScreen

if TYPE_CHECKING:
    from .iterated_greedy_large import LargeIteratedGreedySearch


class NeighborhoodBudget:
    def __init__(self, search: LargeIteratedGreedySearch):
        self.search = search

    def can_try(self):
        """Check the deadline and decode cap before adding an insertion trial."""
        return (self.search.budget.clock() < self.search.budget.deadline
                and self.search.report["decodes"] < self.search.limits.max_decodes)


class LargeIGIteration(IGIteration):
    search: LargeIteratedGreedySearch

    def _repair(self, reference, removed, *, generator, features):
        search = self.search
        self.local_budget = NeighborhoodBudget(search)
        if generator.name == "resource_window" and len(removed) >= 2:
            removed = joint_removed(search, reference, removed, len(removed), features=features)
            improved = yield from self._joint_repair(reference, removed, features=features)
            if improved is not None:
                return improved
        return (yield from self._screened_repair(reference, removed, features=features))

    def _joint_repair(self, reference, removed, *, features):
        search = self.search
        for order in joint_orders(search, reference, removed, features=features):
            if not self.local_budget.can_try():
                break
            if order in search.scores:
                search._record_local_reuse("local_trial_reused")
                continue
            before = search.report["decodes"]
            scored = search._score_trial(order, reference)
            if search.report["decodes"] > before or search.last_decode_skip is not None:
                yield
            if scored is not None and scored[1] and scored[0] < reference.score:
                return order
        return None

    def _screened_repair(self, reference, removed, *, features):
        search, order = self.search, reference.order
        screen = InsertionScreen(search, reference, features=features)
        explore = search.diversification.consume_exploration()
        self.walk = None
        working = park(order, set(removed), successors=search.parent.successors)
        pending = list(removed)
        search.rnd.shuffle(pending)
        self.pending_insertions = len(pending)
        anchors = {op_id: idx for idx, op_id in enumerate(order)}
        for op_id in pending:
            self.pending_insertions -= 1
            working = yield from self._insert(screen, reference, working, op_id, explore, anchor=anchors[op_id])
        final = tuple(working)
        if explore and final == reference.order and self.walk is not None:
            return self.walk[1]
        return final

    def _insert(self, screen, reference, working, op_id, explore, *, anchor):
        search = self.search
        without = [item for item in working if item != op_id]
        positions = insertion_positions(without, op_id, parent=search.parent, anchor=anchor,
                                        window=search.limits.insertion_window, explore=explore)
        queue, best_order, best_score = screen.ranked_positions(
            without, op_id, positions, anchor=anchor, diversify=explore)
        # A rejection or non-improvement can advance the bounded queue.
        for trial in queue[:3]:
            if not self.local_budget.can_try():
                break
            search._require_budget()
            before = search.report["decodes"]
            scored = self._score_position(trial, reference)
            if scored is not None and scored[1]:
                score = scored[0]
                if best_score is None or score < best_score:
                    best_order, best_score = trial, score
            if search.report["decodes"] > before or search.last_decode_skip is not None:
                yield
            if self._position_finished(scored, best_score, reference, explore):
                break
        return working if best_order is None else best_order

    def _score_position(self, trial, reference):
        scored = self.search._score_trial(trial, reference)
        if scored is not None and scored[1]:
            if self.walk is None or scored[0] < self.walk[0]:
                self.walk = (scored[0], trial)
        return scored

    def _position_finished(self, scored, best_score, reference, explore):
        if best_score is not None and best_score < reference.score:
            return True
        # An unfinished destroy/repair can look worse simply because other
        # removed operations are still parked. Complete its first pass before
        # spending extra trials on a feasible position, unless diversifying.
        return (not explore and self.pending_insertions > 0
                and scored is not None and scored[1])


__all__ = ["LargeIGIteration", "NeighborhoodBudget"]
