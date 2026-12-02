"""Cooperative destroy/repair iteration: yield after each trial and its required validation.

The parent context stays fixed until the iteration ends.
"""
from __future__ import annotations

from typing import Any, Generator, Tuple

from core.services.scheduler.run.optimizer.shared_budget import SharedSearchSkip

from .iterated_greedy_contract import BudgetExhausted
from .iterated_greedy_features import entry_features
from .iterated_greedy_moves import insertion_positions, park


class IGIteration:
    def __init__(self, search: Any) -> None:
        self.search = search
        self.tasks = self._tasks()

    def step(self) -> bool:
        try:
            next(self.tasks)
            return True
        except StopIteration:
            return False

    def close(self) -> None:
        self.tasks.close()

    def _tasks(self) -> Generator[None, None, None]:
        search, report = self.search, self.search.report
        search._require_budget()
        try:
            reference = search._reference_for_iteration()
        except SharedSearchSkip:
            yield
            return
        generator = search.rotation.pick()
        before, scored_before = report["decodes"], search.scored_decodes
        search.improved_incumbent = False
        features = entry_features(search, reference)
        removed = generator.select(reference.order, size=generator.size(), rnd=search.rnd, features=features)
        try:
            final = yield from self._repair(reference, removed, generator=generator, features=features)
            idle = final == reference.order
            entry = None if idle else search._decode_entry(final)
            if not idle and search.last_decode_skip is not None:
                generator.record(improved=False, fully_solved=False, idle=False)
                return
        except (BudgetExhausted, GeneratorExit):
            generator.record(improved=False, fully_solved=False, idle=False)
            raise
        report["iterations"] += 1
        rejected = (report["decodes"] - before) - (search.scored_decodes - scored_before)
        generator.record(improved=entry is not None and entry.score < reference.score,
                         fully_solved=rejected == 0 and (idle or entry is not None), idle=idle,
                         worse=entry is not None and entry.score > reference.score)
        search.idle_iterations = search.idle_iterations + 1 if report["decodes"] == before else 0
        if search.idle_iterations >= max(5, search.limits.stagnation_iterations * 2):
            raise BudgetExhausted("search_space_exhausted")
        search.rejected_iterations = search.rejected_iterations + 1 if (
            report["decodes"] > before and search.scored_decodes == scored_before) else 0
        if search.rejected_iterations >= 3:
            raise BudgetExhausted("decoder_rejections")
        search.non_improving = 0 if search.improved_incumbent else search.non_improving + 1
        if entry is not None:
            search._accept_walk(entry, reference)

    def _repair(
        self, reference: Any, removed: Tuple[int, ...], *, generator: Any, features: Any
    ) -> Generator[None, None, Tuple[int, ...]]:
        search, order = self.search, reference.order
        working = park(order, set(removed), successors=search.parent.successors)
        pending = list(removed)
        search.rnd.shuffle(pending)
        anchors = {op_id: idx for idx, op_id in enumerate(order)}
        for op_id in pending:
            without = [item for item in working if item != op_id]
            best_order, best_score = None, None
            for position in insertion_positions(without, op_id, parent=search.parent, anchor=anchors[op_id],
                                                window=search.limits.insertion_window):
                search._require_budget()
                before = search.report["decodes"]
                trial = tuple(without[:position] + [op_id] + without[position:])
                scored = search._score_trial(trial, reference)
                if scored is not None:
                    score, feasible = scored
                    if feasible and (best_score is None or score < best_score):
                        best_order, best_score = trial, score
                if search.report["decodes"] > before or search.last_decode_skip is not None:
                    yield
            if best_order is not None:
                working = list(best_order)
        return tuple(working)


__all__ = ["IGIteration"]
