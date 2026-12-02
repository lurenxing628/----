"""Cheap insertion ordering; observed durations are hints, never publishable results.

Like routing insertion evaluators, this screen ranks moves before formal feasibility
work. The serial resource approximation deliberately omits calendars and gap filling.
Only SGS can decide whether a shortlisted move is feasible or improves the objective.
"""
from __future__ import annotations


class InsertionScreen:
    def __init__(self, search, reference, *, features):
        self.search = search
        self.predecessors = search.parent.predecessors
        # Every parent of one search shares its pool's predecessor map and the search's fixed metrics,
        # so an entry's screen depends only on the entry.
        cached = features.get("insertion_screen")
        if cached is not None:
            self.rows, self.due, self.weights = cached
            return
        self.rows = {}
        self.due = {}
        self.weights = {}
        for row in reference.candidate["results"]:
            if row.op_id not in self.predecessors:
                continue
            duration = (row.end_time - row.start_time).total_seconds() / 3600.0
            batch = row.batch_id
            self.rows[row.op_id] = (batch, row.machine_id, row.operator_id, duration, row.op_type_id or "")
            metric = search.metrics[row.op_id]
            # GraphReady v2 features give every operation a finite due deadline (a placeholder without a due
            # date) and its batch priority weight (graph/v2_features.py).
            self.due[batch] = metric["due_deadline_hours"]
            self.weights[batch] = float(metric["priority_weight"])
        features["insertion_screen"] = (self.rows, self.due, self.weights)

    def _advance_state(self, ops, ends, machines, operators, batches, families, switches):
        """Point events still finish for successors but occupy no resource and never switch types.

        A switch needs two known type identities; an unknown type resets the machine's family.
        """
        rows = self.rows
        predecessors = self.predecessors
        for op_id in ops:
            batch, machine, operator, duration, family = rows[op_id]
            ready = max((ends[previous] for previous in predecessors[op_id]), default=0.0)
            finish = (
                max(ready, machines.get(machine, 0.0), operators.get(operator, 0.0)) + duration
                if duration > 0.0
                else ready
            )
            ends[op_id] = finish
            if duration > 0:
                if machine:
                    machines[machine] = finish
                    previous_family = families.get(machine)
                    if previous_family and family and previous_family != family:
                        switches += 1
                    families[machine] = family
                if operator:
                    operators[operator] = finish
            batches[batch] = max(batches.get(batch, 0.0), finish)
        return switches

    def _objective_key(self, batches, switches):
        tardiness = [(batch, max(end - self.due[batch], 0.0)) for batch, end in batches.items()]
        overdue, total = sum(value > 0 for _, value in tardiness), sum(value for _, value in tardiness)
        makespan = max(batches.values(), default=0.0)
        objective = self.search.report["objective_name"]
        if objective == "min_overdue":
            return overdue, total, makespan
        if objective == "min_tardiness":
            return total, overdue, makespan
        if objective == "min_weighted_tardiness":
            weighted = sum(value * self.weights[batch] for batch, value in tardiness)
            return weighted, total, overdue, makespan
        if objective == "min_changeover":
            return switches, overdue, total, makespan
        raise ValueError(f"Unsupported objective: {objective!r}")

    def ranked_positions(self, without, op_id, positions, *, anchor, diversify):
        """Retain the queue after its first item; an estimate never rejects a move."""
        ranked = []
        best_order, best_score = None, None
        scores = self.search.scores
        without_tuple = tuple(without)
        orders = [
            (position, order, scores.get(order))
            for position in positions
            for order in (without_tuple[:position] + (op_id,) + without_tuple[position:],)
        ]
        # insertion_positions yields unique positions nearest-to-anchor first; sort ascending for prefix advancement.
        targets = sorted(position for position, _order, known in orders if known is None)
        target_idx = 0
        cursor = 0
        c_ends, c_machines, c_operators, c_batches, c_families = {}, {}, {}, {}, {}
        c_switches = 0
        prefix_by_pos = {}
        for position, order, known in orders:
            self.search._require_budget()
            if known is not None:
                self.search._record_local_reuse("local_trial_reused")
                if known[1] and (best_score is None or known[0] < best_score):
                    best_order, best_score = order, known[0]
                continue
            if position not in prefix_by_pos:
                while target_idx < len(targets) and targets[target_idx] <= position:
                    next_pos = targets[target_idx]
                    c_switches = self._advance_state(
                        without[cursor:next_pos],
                        c_ends,
                        c_machines,
                        c_operators,
                        c_batches,
                        c_families,
                        c_switches,
                    )
                    cursor = next_pos
                    prefix_by_pos[next_pos] = (
                        dict(c_ends),
                        dict(c_machines),
                        dict(c_operators),
                        dict(c_batches),
                        dict(c_families),
                        c_switches,
                    )
                    target_idx += 1
            ends, machines, operators, batches, families, p_switches = prefix_by_pos.pop(position)
            switches = self._advance_state(
                order[position:], ends, machines, operators, batches, families, p_switches
            )
            estimate = self._objective_key(batches, switches)
            ranked.append((estimate, abs(position - anchor), position, order))
        if diversify:
            # Change the hint only inside equal estimate tiers. Stronger
            # estimates keep their place; ties need not always keep the old rank.
            self.search.rnd.shuffle(ranked)
            ranked.sort(key=lambda row: row[0])
        else:
            ranked.sort(key=lambda row: (row[0], row[1], row[2]))
        return [row[3] for row in ranked], best_order, best_score


__all__ = ["InsertionScreen"]
