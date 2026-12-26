"""Snapshot-local route dependencies and final execution facts for one report command.

Routes and external contexts are batch-preloaded inside the ledger read snapshot via ``preload_batches``,
``read_routes``, or ``prepare`` before building route graphs."""

from collections import defaultdict

from core.models.external_context import require_context
from core.models.workbench_execution_input import MAX_OPERATIONS, reject
from core.models.workbench_piece_adoption import PieceAdoptionBlocked
from core.services.execution.ledger_reader import project_loaded_fact_map
from core.services.workbench.facts.piece_scope import batch_piece_work
from data.repositories.batch_external_context_repo import BatchExternalContextRepository
from data.repositories.workbench_report_validation_repo import WorkbenchReportValidationRepository


def _predecessors(rows):
    """``rows`` 是按 ``(seq, id)`` 排好的整批工序行。"""
    mixed = any(row["piece_id"] is None for row in rows) and any(row["piece_id"] is not None for row in rows)
    if mixed:
        first = rows[0]
        try:
            works = batch_piece_work(first["batch_id"], rows, first["batch_quantity"])
        except PieceAdoptionBlocked:
            reject("共同工序和分件工序的关系不完整，请先核对工艺，未修改报工。", "execution_dependencies_unproven", 409)
        return {work.op_id: work.predecessor_op_ids for work in works}
    # Legacy piece-only routes can be heterogeneous; each piece keeps its own chain, already in sequence order.
    chains, result = defaultdict(list), {}
    for row in rows:
        chains[row["piece_id"]].append(row)
    for chain in chains.values():
        previous = ()
        for row in chain:
            result[row["id"]] = previous
            previous = (row["id"],)
    return result


def _reachable(graph, ref):
    return sorted(_reachable_from(graph, graph[ref]))


def _reachable_from(graph, pending):
    """Walk a set of starting edges once, without retaining per-root closures."""
    result, pending = set(), list(pending)
    while pending:
        current = pending.pop()
        if current not in result:
            result.add(current)
            pending.extend(graph[current])
    return result


class ReportDependencies:
    def __init__(self, ledger_scope, projected):
        """``projected`` maps each operation ref the command already projected to its projection; the caller hands it
        over, and the projections of dependencies read later join the same mapping."""
        self.ledger_scope = ledger_scope
        self.repo = WorkbenchReportValidationRepository(ledger_scope.conn)
        self._route_rows = {}
        self.routes = {}
        self.projected = projected
        self.merged = {}
        self.sequences = {}
        self.cycles = defaultdict(list)
        self._relative_scope = None
        self._relative_rows = {}

    def preload_batches(self, batch_ids):
        """Batch-load routes and external contexts for any ``batch_ids`` not yet cached."""
        missing = list(dict.fromkeys(batch_id for batch_id in batch_ids if batch_id not in self._route_rows))
        if not missing:
            return
        grouped_rows = self.repo.batch_operation_rows(missing)
        op_to_batch = {
            row["id"]: batch_id
            for batch_id, rows in grouped_rows.items()
            for row in rows
            if row["source"] == "external"
        }
        grouped_contexts = {batch_id: [] for batch_id in missing}
        if op_to_batch:
            for context in BatchExternalContextRepository(self.ledger_scope.conn).for_operations(list(op_to_batch)):
                grouped_contexts[op_to_batch[context["operation_id"]]].append(context)
        for batch_id in missing:
            self._route_rows[batch_id] = (grouped_rows[batch_id], grouped_contexts[batch_id])

    def read_routes(self, operations):
        """Read now, inside the ledger read snapshot, the routes of the batches of ``operations`` (operation rows the
        caller already loaded) and the ledger facts of every other operation on them: every dependency a check of
        reports on ``operations`` can look up afterwards (``prepare``)."""
        loaded = {operation["operation_ref"] for operation in operations}
        batch_ids = list(dict.fromkeys(row["batch_id"] for row in operations))
        self.preload_batches(batch_ids)
        routes = [self._route_rows[batch_id][0] for batch_id in batch_ids]
        refs = sorted({row["operation_ref"] for rows in routes for row in rows} - loaded)
        reader = self.ledger_scope.reader
        for start in range(0, len(refs), MAX_OPERATIONS):
            reader.load(self.ledger_scope, refs[start : start + MAX_OPERATIONS])

    def _route(self, batch_id):
        if batch_id in self.routes:
            return self.routes[batch_id]
        rows, contexts = self._route_rows[batch_id]
        refs = {row["id"]: row["operation_ref"] for row in rows}
        # 按 (seq, id) 行序建图：前序工序的顺序号更小，键序即拓扑序，报工核对可单趟正向遍历。
        predecessors = _predecessors(rows)
        parents = {refs[row["id"]]: [refs[prior] for prior in predecessors[row["id"]]] for row in rows}
        children = {ref: [] for ref in parents}
        for ref, values in parents.items():
            for prior in values:
                children[prior].append(ref)
        self._merged_contexts(rows, contexts)
        self.routes[batch_id] = parents, children
        return parents, children

    def _merged_contexts(self, rows, contexts):
        external = {row["id"]: row for row in rows if row["source"] == "external"}
        for context in contexts:
            if context["merge_mode"] != "merged":
                continue
            op = external[context["operation_id"]]
            require_context(context, operation_id=op["id"], part_no=op["part_no"], sequence=op["seq"])
            self.merged[op["operation_ref"]] = (op["batch_id"], op["piece_id"], context["group_ref"])
            self.sequences[op["operation_ref"]] = op["seq"]
            self.cycles[self.merged[op["operation_ref"]]].append(op["operation_ref"])

    def relatives(self, operation, *, predecessors=False):
        """Cycle members are peers; retain transitive dependencies outside the cycle."""
        parents, children = self._route(operation["batch_id"])
        ref = operation["operation_ref"]
        scope = operation["batch_id"], ref
        if self._relative_scope != scope:
            self._relative_scope, self._relative_rows = scope, {}
        if predecessors not in self._relative_rows:
            reachable = _reachable(parents if predecessors else children, ref)
            self._relative_rows[predecessors] = [other for other in reachable if not self.same_merged_cycle(ref, other)]
        return self._relative_rows[predecessors]

    def prepare(self, operations):
        batches = defaultdict(set)
        for operation in operations:
            batches[operation["batch_id"]].add(operation["operation_ref"])
        self.preload_batches(batches)
        refs, cycles = set(), set()
        for batch_id, roots in batches.items():
            parents, children = self._route(batch_id)
            if not roots.issubset(parents):
                reject("原工序不在当前工艺中，未修改报工。", "execution_dependencies_unproven", 409)
            for graph in (parents, children):
                refs.update(_reachable_from(graph, (other for ref in roots for other in graph[ref])))
            cycles.update(self.merged[ref] for ref in roots if ref in self.merged)
        for cycle in cycles:
            refs.update(self.cycles[cycle])
        self._load(sorted(refs))

    def _load(self, refs):
        """Project every ``refs`` operation not yet projected, in bounded chunks of the owned snapshot."""
        missing = list(dict.fromkeys(ref for ref in refs if ref not in self.projected))
        for start in range(0, len(missing), MAX_OPERATIONS):
            # Preview/command already owns the snapshot; dependency reads do not issue edit tokens.
            reader = self.ledger_scope.reader
            loaded = reader.load(self.ledger_scope, missing[start : start + MAX_OPERATIONS])
            self.projected.update(project_loaded_fact_map(loaded).by_ref)

    def projections(self, refs):
        self._load(refs)
        return [self.projected[ref] for ref in refs]

    def same_merged_cycle(self, first, second):
        return first in self.merged and self.merged[first] == self.merged.get(second)

    def cycle_peers(self, operation):
        """同一合并外协周期（同批次、同组、同分件）的其他成员，按工序顺序。"""
        self._route(operation["batch_id"])
        ref = operation["operation_ref"]
        if ref not in self.merged:
            return []
        return sorted(
            (other for other in self.cycles[self.merged[ref]] if other != ref), key=lambda other: self.sequences[other]
        )
