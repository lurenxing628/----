"""Immutable trial scope shared by delivery, operation views and saved archives."""

from functools import cached_property
from typing import Any, Callable, Dict, FrozenSet, Mapping, NoReturn, Optional, Tuple, Union

from core.models.batch import DueDateRecord, parse_stored_due_date
from core.models.workbench_trial import reject
from core.services.workbench.facts.archived_calendar import CALENDAR_TABLES
from core.services.workbench.facts.candidate_facts import batch_operation_rows, index_rows
from core.services.workbench.facts.production_capture import ArchivedTables
from core.services.workbench.facts.trial_source_candidate import CandidateTrialSource
from core.services.workbench.facts.trial_source_official import OfficialTrialSource
from core.services.workbench.facts.version_archive import (
    entity_ref_rows,
    operation_ref_rows,
    operation_refs_by_id,
    withdrawn_batch_refs,
)

TRIAL_FACTS_INVALID = "试调草稿保存的现场资料已损坏，不能继续核对或采用，正式计划没有改变。请从当前正式计划重新发起试调。"

#: 来源成员在建稿时已退出在用底盘、不参与本次试调的原因（``TrialOrigin.exit_reasons``）：工序永久编号已不指向有效工序
#: （删除，或重新同步、同号重建后换了新工序），或所在批次已在建稿时最新正式版登记撤出；它们只作只读背景。整批结案的
#: 成员同样不写进新计划，另记在 ``TrialOrigin.closed_out_op_ids`` 里，交付、工时与资源占用按它们的实绩读。
IDENTITY_CHANGED = "operation_identity_changed"
BATCH_WITHDRAWN = "batch_withdrawn"

TrialSource = Union[OfficialTrialSource, CandidateTrialSource]


def invalid_trial_snapshot() -> NoReturn:
    reject("trial_snapshot_invalid", TRIAL_FACTS_INVALID)


class TrialOrigin:
    """One trial source's members, prepared once from its typed source and the rows' immutable originals.

    ``tables`` reads the admission's environment tables by name: this transaction's ``LiveTables`` while the
    draft is being created, the stored admission's ``ArchivedTables`` (``saved``) afterwards. ``admission_op_ids``,
    ``admission_refs_by_op_id``, ``admission_entity_refs``, ``admission_operations`` and ``admission_batches`` are
    those tables' live operation ids by permanent ref (``operation_ref_rows``), its one reverse view
    (``operation_refs_by_id``), live entity refs by ``(kind, key)`` (``entity_ref_rows``), operations by id and batches
    by batch id, built once by the caller: the capture's own indexes while creating, ``saved`` once from the stored
    admission afterwards. The origin keeps the last four as read-only indexes its readers share instead of
    re-indexing ``tables``. ``arranged_refs`` are the
    operation refs of the source rows (``rows``): every member with a trial row, whatever became of it since, unlike
    the rows one check still finds effective (``TrialEvaluation.active_refs``) or the members taking part in the trial
    (``participating_refs``).
    """

    def __init__(
        self,
        rows,
        *,
        tables,
        source: TrialSource,
        admission_op_ids: Dict[str, int],
        admission_refs_by_op_id: Dict[int, str],
        admission_entity_refs: Dict[Tuple[str, str], str],
        admission_operations: Dict[int, Dict[str, Any]],
        admission_batches: Dict[str, Dict[str, Any]],
    ):
        self.tables = tables
        self.source = source
        self.arranged_refs: FrozenSet[str] = frozenset(row["operation_ref"] for row in rows)
        self.admission_operations = admission_operations
        self._admission_batches = admission_batches
        self.admission_refs_by_op_id = admission_refs_by_op_id
        self.admission_entity_refs = admission_entity_refs
        (
            self.batches,
            self.operations,
            self.refs_by_op_id,
            self.source_deferred,
            self.source_closed_out_refs,
            self._source_batch_heads,
        ) = source.delivery_scope(
            rows,
            admission_op_ids=admission_op_ids,
            admission_operations=admission_operations,
            admission_entity_refs=admission_entity_refs,
            admission_batches=admission_batches,
        )
        self._unarranged_work = self._source_unarranged_work()
        self.operation_refs: FrozenSet[str] = self.arranged_refs.union(self._unarranged_work)

    @classmethod
    def saved(cls, admission, rows, source: TrialSource):
        """The origin of a stored draft admission and its source, both read by ``trial_policy.load_draft``."""
        tables = ArchivedTables(admission["facts"])
        op_ids = operation_ref_rows(tables["WorkbenchPlanSourceRefs"])
        operations = batch_operation_rows(tables["BatchOperations"])
        origin = cls(
            rows,
            tables=tables,
            source=source,
            admission_op_ids=op_ids,
            admission_refs_by_op_id=operation_refs_by_id(op_ids),
            admission_entity_refs=entity_ref_rows(tables["WorkbenchEntityRefs"]),
            admission_operations=operations,
            admission_batches=index_rows(tables["Batches"], "batch_id"),
        )
        # 准入执行范围的每道工序都在草稿归档里：归档留下来源批次、基线版本在用批次与每道有报工工序的批次
        # （``ProductionFactsCapture.scoped_archive``），范围里没报工的工序都在前两类批次里。存稿读回时实绩分段按需
        # 从归档的执行快照解析。
        origin.bind_admission(
            admission,
            execution_operation=lambda ref: operations[op_ids[ref]],
            execution_reported=None,
        )
        return origin

    @cached_property
    def delivery_dues(self) -> Dict[str, DueDateRecord]:
        """The due date of the head each source batch shows (``delivery_batches``), by batch permanent ref, parsed
        once for every reader of it (the tasks and both sides' delivery); the head keeps its stored value."""
        return {ref: parse_stored_due_date(head["due_date"]) for ref, head in self.delivery_batches.items()}

    @cached_property
    def admission_op_types(self) -> Dict[str, Dict[str, Any]]:
        """The admission's ``OpTypes`` rows by type id, indexed once for every reader of an operation's own type."""
        return index_rows(self.tables["OpTypes"], "op_type_id")

    @property
    def work_entity_refs(self) -> Mapping[Tuple[str, str], str]:
        """The permanent refs, by ``(kind, key)``, of the entities the work of the trial's members names: an official
        source's members taking part are the admission's own live operations (``admission_entity_refs``), a candidate's
        the operations its run archived (``GenerationFacts.entity_refs``)."""
        if isinstance(self.source, OfficialTrialSource):
            return self.admission_entity_refs
        return self.source.facts.entity_refs

    @property
    def work_op_types(self) -> Mapping[str, Mapping[str, Any]]:
        """The ``OpTypes`` rows by type id the same work (``work_entity_refs``) names its types by: the admission's for
        an official source, the run archive's for a candidate."""
        if isinstance(self.source, OfficialTrialSource):
            return self.admission_op_types
        return self.source.facts.tables["OpTypes"]

    @cached_property
    def window_basis(self) -> Optional[Mapping[str, Mapping[str, Any]]]:
        """建稿准入正式版中属于本次试调参与成员（``participating_refs``）的原排程行，按工序永久编号索引。

        建稿时无正式版返回 ``None``；有准入正式版但无适用预约返回空映射（与 ``None`` 区分）。"""
        baseline = self.admission["baseline"]
        if baseline["version"] is None:
            return None
        participating = self.participating_refs
        return {row["operation_ref"]: row for row in baseline["rows"] if row["operation_ref"] in participating}

    @property
    def calendar_tables(self):
        """The calendar tables from the draft admission snapshot."""
        return {name: self.tables[name] for name in CALENDAR_TABLES}

    @property
    def source_execution(self):
        """The source-time execution snapshot: the candidate's run capture, or the draft admission's for an
        official plan source."""
        return self.source.source_execution(self.admission)

    def _source_unarranged_work(self) -> Dict[str, Tuple[Dict[str, Any], str, Dict[str, Any]]]:
        """Every source member without a trial row, by operation ref: ``(operation, batch_ref, batch)`` in batch
        order. It does not depend on the admission, so the trial's whole scope (``operation_refs``) is known
        before the draft's closeout is judged."""
        refs = self.refs_by_op_id
        work = {}
        for batch_ref, batch in self.batches.items():
            for op in self.operations[batch["batch_id"]]:
                ref = refs[op["id"]]
                if ref not in self.arranged_refs:
                    work[ref] = (op, batch_ref, batch)
        return work

    def bind_admission(
        self,
        admission,
        *,
        execution_operation: Callable[[str], Mapping[str, Any]],
        execution_reported: Optional[Mapping[str, Any]],
    ):
        """Bind this trial's admission and judge, once, which source members take part in the trial: the one judgment
        every reading of the draft, its saved scenario and its adoption reads (``participating_refs``).
        ``execution_operation`` gives the operation of a permanent ref of the admission's execution scope
        (``admission["execution"]``, ``trial.facts.execution_facts``) as the admission read it: the creating
        transaction's ledger row, the draft archive's afterwards (``saved``). ``execution_reported`` is the creating
        transaction's parsed execution map (``live["execution_reported"]``) so ``admission_actual_segments`` reads
        ``.segments`` directly without re-parsing; stored reads pass ``None`` and parse on demand into a cache owned
        by this origin.

        A member stays out when, at the draft's creation, its permanent operation ref no longer names a live
        operation (deleted or replaced since; a batch deleted or rebuilt under the same number takes its operations
        and their refs with it, so the operation's identity covers the batch's), its batch closed out whole
        (``closed_out_batch_ids``, the live ``plan_closeout.official_scope`` of that transaction), or its batch was
        withdrawn in the newest official plan of that moment (``baseline``'s ``ScheduleBatchWithdrawals``). Every
        rule reads the admission's own tables: the creating transaction's live ones, the draft's scoped archive (which
        keeps that plan's withdrawals and both identity tables) when it is read back, so both reach one verdict. A
        member out of the trial stays a read-only background row of the source; one that took part and changes later
        blocks the draft instead (``TrialProtection``, ``adoption_validation``).

        A closed-out batch's member closes out only while its permanent operation ref is still the admission's
        live one: a source operation replaced since (``batch.sync_confirm``) has no completed actuals of its own
        and leaves the trial as replaced. A member that left (``exit_reasons``, their refs ``exited_refs``) is
        background only: no check, resource, changeover or adoption reads it. A closed-out one is not written to the
        new plan either, but its completed actuals stay real work on the resources (``trial.execution_anchors``).
        Every member state (``exit_reasons`` / ``exited_refs``, ``closed_out_op_ids`` with their refs
        ``closed_out_refs``, ``participating_refs`` and their batches ``participating_batch_refs`` /
        ``participating_batch_ids``, ``released_deferred_refs``, ``unarranged``) is settled here once; every source
        member has its source ref (``refs_by_op_id``, built with the members in ``delivery_scope``) and the source's
        material-deferred members are ``source_deferred`` (a participating member is never closed out).

        From the same verdicts: the trial's work (``work_refs``, every member that did not leave: the participating
        ones and the closed-out ones, whose actuals stay real work, with their batches by source permanent ref
        ``work_batch_refs``), the members taking part that neither have a trial row nor stay deferred
        (``uncovered_refs``: the base does not cover them, so the draft cannot be adopted), the participating
        unarranged members deferred for material (``released_deferred_refs``: the trial sandbox releases their old
        official planned reservations while keeping any reported actuals and the adoption scope gate), and the batch
        head each source batch shows (``delivery_batches``): a batch taking part shows the admission's own ``Batches``
        row, as the trial would publish it; every other one (deleted or rebuilt under its number, withdrawn, closed
        out whole) the head its source froze."""
        self.admission = admission
        self.execution_operation = execution_operation
        self._execution_reported = execution_reported
        self._parsed_actual_segments: Dict[str, Tuple[Any, ...]] = {}
        withdrawn = withdrawn_batch_refs(self.tables["ScheduleBatchWithdrawals"], admission["baseline"]["version"])
        closed_batch_ids = frozenset(admission["closed_out_batch_ids"])
        exits: Dict[str, str] = {}
        closed_ops, participating_batches, work_batches = [], {}, []
        for batch_ref, batch in self.batches.items():
            taking_part = working = False
            for op in self.operations[batch["batch_id"]]:
                ref = self.refs_by_op_id[op["id"]]
                if self.admission_refs_by_op_id.get(op["id"]) != ref:
                    exits[ref] = IDENTITY_CHANGED
                elif batch["batch_id"] in closed_batch_ids:
                    closed_ops.append(op["id"])
                    working = True
                elif batch_ref in withdrawn:
                    exits[ref] = BATCH_WITHDRAWN
                else:
                    taking_part = working = True
            if taking_part:
                participating_batches[batch_ref] = batch["batch_id"]
            if working:
                work_batches.append(batch_ref)
        self.exit_reasons = exits
        self.exited_refs: FrozenSet[str] = frozenset(exits)
        self.work_refs: FrozenSet[str] = self.operation_refs - self.exited_refs
        self.work_batch_refs: Tuple[str, ...] = tuple(work_batches)
        self.closed_out_op_ids: FrozenSet[int] = frozenset(closed_ops)
        self.closed_out_refs: FrozenSet[str] = frozenset(self.refs_by_op_id[op_id] for op_id in closed_ops)
        self.participating_refs: FrozenSet[str] = self.work_refs - self.closed_out_refs
        self.participating_batch_refs: FrozenSet[str] = frozenset(participating_batches)
        self.participating_batch_ids: FrozenSet[str] = frozenset(participating_batches.values())
        self.uncovered_refs: FrozenSet[str] = frozenset(
            ref for ref in self._unarranged_work if ref in self.participating_refs and ref not in self.source_deferred
        )
        self.released_deferred_refs: FrozenSet[str] = frozenset(
            ref for ref in self._unarranged_work if ref in self.participating_refs and ref in self.source_deferred
        )
        self.delivery_batches: Dict[str, Dict[str, Any]] = {
            ref: self._admission_batches[batch["batch_id"]] if ref in participating_batches else self._source_batch_heads[ref]
            for ref, batch in self.batches.items()
        }
        self.unarranged: Dict[str, Dict[str, Any]] = {
            ref: {
                "operation": op,
                "batch_ref": batch_ref,
                "batch": batch,
                "arranged": False,
                "closed_out": op["id"] in self.closed_out_op_ids,
                "source_deferred": ref in self.source_deferred,
                "participating": ref in self.participating_refs,
                "exit_reason": exits.get(ref),
            }
            for ref, (op, batch_ref, batch) in self._unarranged_work.items()
        }

    def is_pinned(self, batch_ref: str) -> bool:
        """Whether ``batch_ref`` was pinned in the admission's live ``Batches`` table by permanent identity."""
        batch_id = self.batches[batch_ref]["batch_id"]
        if self.admission_entity_refs.get(("batch", batch_id)) != batch_ref:
            return False
        return bool(self._admission_batches[batch_id]["pinned"])

    def admitted_work(self, operation_ref: str) -> Tuple[Mapping[str, Any], int]:
        """``(operation, batch quantity)`` of ``operation_ref`` as the draft's admission held it: its operation
        (``execution_operation``) and its batch's admitted ``Batches`` row, the work its completed actuals stand for,
        where a row's ``original`` is its source's. A draft being created and one read back (``saved``) agree."""
        operation = self.execution_operation(operation_ref)
        return operation, self._admission_batches[operation["batch_id"]]["quantity"]

    def admission_actual_segments(self, ref: str, parse: Callable[[Mapping[str, Any]], Tuple[Any, ...]]) -> Tuple[Any, ...]:
        """The actual segments of ``ref``'s execution snapshot in this admission (``admission["execution"]``): read
        directly from ``execution_reported[ref].segments`` while creating, otherwise parsed by ``parse`` (the trial's
        one archived-execution parse, ``trial.occupancy``) once per admission so closed-out capacity and changeover
        completed work share the same segments."""
        if self._execution_reported is not None:
            return self._execution_reported[ref].segments
        if ref not in self._parsed_actual_segments:
            self._parsed_actual_segments[ref] = parse(self.admission["execution"][ref])
        return self._parsed_actual_segments[ref]

    def effective_refs(self, active_refs: FrozenSet[str], identity_changed) -> FrozenSet[str]:
        """The trial's members still effective at one check: ``active_refs`` (the operation refs of the rows in the
        trial whose operation was still the live one) and its unarranged work members (``work_refs``) but
        ``identity_changed``, the unarranged ones deleted or replaced since the draft's creation. A draft check gives
        both (``TrialEvaluation``); a saved scenario restores them from what its save recorded
        (``trial_scenario_archive.saved_effective_members``)."""
        return active_refs | frozenset(
            ref for ref in self.unarranged if ref in self.work_refs and ref not in identity_changed
        )

    def contexts(self, rows):
        """Bind one stage's rows and every member's source-time execution; arranged rows come first. A row's context
        holds what the trial's delivery and requirement readings take of it (its batch by ``batch_ref``); a member
        without a row keeps its whole ``unarranged`` entry, which the unplanned list also reads (its batch, why it
        left and, for a candidate source, its disposition's predecessors)."""
        execution = self.source_execution
        result = {
            row["operation_ref"]: {
                "operation": row["original"]["operation"],
                "batch_ref": row["original"]["batch_ref"],
                "arranged": True,
                "source_deferred": row["operation_ref"] in self.source_deferred,
                "execution": row["original"]["execution"],
            }
            for row in rows
        }
        for ref, member in self.unarranged.items():
            if ref not in execution:
                invalid_trial_snapshot()
            result[ref] = self.source.unarranged_context(ref, member, execution[ref])
        return result
