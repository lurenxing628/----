"""Immutable trial scope shared by delivery, operation views and saved archives."""

from collections import defaultdict
from dataclasses import dataclass
from typing import Any, ClassVar, Dict, FrozenSet, NoReturn, Optional, Set, Tuple, Union

from core.models.workbench_preflight import HoldWindowSpec, RunDates, admit_run_window
from core.models.workbench_trial import reject
from core.services.workbench.facts.archived_calendar import CALENDAR_TABLES
from core.services.workbench.facts.candidate_facts import (
    GenerationFacts,
    batch_operation_rows,
    entity_ref_rows,
    index_rows,
    operation_ref_rows,
    operation_refs_by_id,
)
from core.services.workbench.facts.plan_closeout import closed_out_disposition_ids
from core.services.workbench.facts.preflight_dependencies import material_deferred_ids
from core.services.workbench.facts.production_capture import ArchivedTables

TRIAL_FACTS_INVALID = "试调草稿保存的现场资料已损坏，不能继续核对或采用，正式计划没有改变。请从当前正式计划重新发起试调。"


def invalid_trial_snapshot() -> NoReturn:
    reject("trial_snapshot_invalid", TRIAL_FACTS_INVALID)


@dataclass(frozen=True)
class OfficialTrialSource:
    """An official plan base as its draft stores it (``trial/base._plan_capture``): the slot types and suppliers it
    arranged, the plan's validated material policy and the pending work the plan recorded: its deferred operation
    ids, and every batch it deferred whole (``deferred_batches``) as the plan's source archive held it, with that
    batch's operations and their permanent refs, so a member replaced or deleted since keeps its identity.

    The plan records only its material policy (``ready_check``, ``material_strategy``, the run dates and the optional
    hold window), not a whole run input: ``dates`` and ``hold_spec`` are that policy's run window, admitted once
    (``admit_run_window``) when the source is built (``of``)."""

    document: Dict[str, Any]
    dates: RunDates
    hold_spec: HoldWindowSpec
    # The run settings this source recorded, at this path under the admission's ``source``.
    settings_path: ClassVar[str] = "material_policy"

    @classmethod
    def of(cls, document: Dict[str, Any]) -> "OfficialTrialSource":
        return cls(document, *admit_run_window(document["material_policy"]))

    @property
    def settings(self) -> Dict[str, Any]:
        return self.document["material_policy"]

    @property
    def slot_operation_types(self) -> Dict[str, Dict[str, Any]]:
        """The type a new slot of each arranged operation holds, by operation ref: the operation's own type when the
        draft was created (``trial_operation_types``). The plan's recorded types (``operation_types``) stay as they
        were adopted, so after a rename the two differ."""
        return self.document["trial_operation_types"]


@dataclass(frozen=True)
class CandidateTrialSource:
    """A candidate base as its draft stores it (``trial/base._candidate``), with the run archive the candidate was
    generated from: read with the candidate when the draft is created, read back from the run's records when a
    stored draft is loaded (``trial_policy.load_draft``); the draft itself stores only the run's ref."""

    document: Dict[str, Any]
    capture: Dict[str, Any]
    facts: GenerationFacts
    closed_out_op_ids: Optional[FrozenSet[int]] = None
    settings_path: ClassVar[str] = "capture.input"

    @property
    def settings(self) -> Dict[str, Any]:
        return self.capture["input"].settings

    @property
    def dates(self) -> RunDates:
        return self.capture["input"].dates

    @property
    def hold_spec(self) -> HoldWindowSpec:
        return self.capture["input"].hold_spec

    @property
    def slot_operation_types(self) -> Dict[str, Dict[str, Any]]:
        """The type a new slot of each arranged operation holds, by operation ref: a candidate's tasks carry their
        operations' own types, so it is the table the run recorded (``operation_types``)."""
        return self.document["operation_types"]


TrialSource = Union[OfficialTrialSource, CandidateTrialSource]


def load_admission_operation_refs(tables) -> Dict[int, str]:
    """Build active operation ref index once from admission tables (live or archived)."""
    return operation_refs_by_id(operation_ref_rows(tables["WorkbenchPlanSourceRefs"]))


class TrialOrigin:
    """One trial source's members, prepared once from its typed source and the rows' immutable originals.

    ``tables`` reads the admission's environment tables by name: this transaction's ``LiveTables`` while the
    draft is being created, the stored admission's ``ArchivedTables`` (``saved``) afterwards.
    """

    def __init__(self, admission, rows, *, tables, source: TrialSource, admission_refs_by_op_id: Dict[int, str]):
        self.admission = admission
        self.tables = tables
        self.source = source
        self._arranged_refs: FrozenSet[str] = frozenset(row["operation_ref"] for row in rows)
        self.admission_operations: Dict[int, Dict[str, Any]] = batch_operation_rows(tables["BatchOperations"])
        self.admission_refs_by_op_id: Dict[int, str] = admission_refs_by_op_id
        self._delivery_scope(rows)
        self._unarranged_work = self._source_unarranged_work()
        self.operation_refs: FrozenSet[str] = self._arranged_refs | frozenset(self._unarranged_work)

    @classmethod
    def saved(cls, admission, rows, source: TrialSource):
        """The origin of a stored draft admission and its source, both read by ``trial_policy.load_draft``."""
        tables = ArchivedTables(admission["facts"])
        origin = cls(
            admission,
            rows,
            tables=tables,
            source=source,
            admission_refs_by_op_id=load_admission_operation_refs(tables),
        )
        origin.bind_admission(admission)
        return origin

    @property
    def calendar_tables(self):
        """The calendar tables from the draft admission snapshot."""
        return {name: self.tables[name] for name in CALENDAR_TABLES}

    @property
    def source_execution(self):
        """The source-time execution snapshot: the candidate's run capture, or the draft admission's for an
        official plan source."""
        if isinstance(self.source, CandidateTrialSource):
            return self.source.facts.execution
        return self.admission.get("execution")

    def _delivery_scope(self, rows):
        """Every source member, as the source holds it: its batches (``batches``, by permanent ref), each batch's
        operations (``operations``, by batch id) and their permanent refs (``refs_by_op_id``). A candidate keeps its
        run archive's; an official plan its arranged rows' batches with their admission operations, plus every batch
        it deferred whole with that source's members: one still under its permanent ref as the admission holds it,
        one replaced or deleted since as the source archive held it, so it stays in the scope."""
        source = self.source
        by_batch = defaultdict(list)
        if isinstance(source, CandidateTrialSource):
            facts, settings = source.facts, source.settings
            dispositions = source.document["dispositions"]
            if source.closed_out_op_ids is not None:
                closed_ops = source.closed_out_op_ids
            else:
                _, closed_ops = closed_out_disposition_ids(
                    dispositions.values(),
                    source.dates.start,
                    operations=facts.tables["BatchOperations"].values(),
                    context_verdicts=facts.context_verdicts,
                    batches_by_id=facts.tables["Batches"],
                )
            # Every selected ref is an archived batch's (``AdmissionBaseline``). The delivery comparison and the
            # unplanned list keep the archive's ref order, the order these batches' refs were created.
            selected = {
                ref: facts.related("Batches", facts.batch_id(ref))
                for ref in settings["batch_refs"]
            }
            batches = {ref: selected[ref] for (kind, _), ref in facts.entity_refs.items() if kind == "batch" and ref in selected}
            for operation in facts.tables["BatchOperations"].values():
                by_batch[operation["batch_id"]].append(operation)
            refs = facts.operation_refs
            source_deferred = material_deferred_ids(dispositions.values(), settings)
            self.source_closed_out_op_ids: FrozenSet[int] = closed_ops
        else:
            self.source_closed_out_op_ids = frozenset()
            batches = {row["original"]["batch_ref"]: row["original"]["batch"] for row in rows}
            for operation in self.admission_operations.values():
                by_batch[operation["batch_id"]].append(operation)
            refs = dict(self.admission_refs_by_op_id)
            # 正式计划来源在创建试调时就记下了原计划的待料工序编号，与整批待料批次在来源存档里的成员。仍是同一永久
            # 身份的批次与工序取草稿准入时的现场原样（建稿前改的交期、数量照样算数）；建稿前已删除或被替换的成员没有
            # 现场原样，留来源存档的，由 TrialProtection 报 operation_identity_changed。
            document = source.document
            source_deferred = set(document["deferred_operation_ids"])
            if document["deferred_batches"]:
                admission_batches = index_rows(self.tables["Batches"], "batch_id")
                entity_refs = entity_ref_rows(self.tables["WorkbenchEntityRefs"])
                for entry in document["deferred_batches"]:
                    batch_ref, batch_id = entry["batch_ref"], entry["batch"]["batch_id"]
                    # 批次身份随批次删除失效（wb_ref_batch_delete），仍有效的永久编号就有它准入时的批次行。
                    live = entity_refs.get(("batch", batch_id)) == batch_ref
                    batches[batch_ref] = admission_batches[batch_id] if live else entry["batch"]
                    members = []
                    for item in entry["operations"]:
                        op_id, op_ref = item["operation"]["id"], item["operation_ref"]
                        members.append(
                            self.admission_operations[op_id]
                            if self.admission_refs_by_op_id.get(op_id) == op_ref
                            else item["operation"]
                        )
                        refs[op_id] = op_ref
                    by_batch[batch_id] = members
        self.batches, self.operations, self.refs_by_op_id = batches, by_batch, refs
        self.source_deferred: Set[int] = source_deferred

    def _source_unarranged_work(self) -> Dict[str, Tuple[Dict[str, Any], str, Dict[str, Any]]]:
        """Every source member without a trial row, by operation ref: ``(operation, batch_ref, batch)`` in batch
        order. It does not depend on the admission, so the trial's whole scope (``operation_refs``) is known
        before the draft's closeout is judged."""
        refs = self.refs_by_op_id
        work = {}
        for batch_ref, batch in self.batches.items():
            for op in self.operations[batch["batch_id"]]:
                ref = refs.get(op["id"])
                if ref is None:
                    reject("trial_snapshot_invalid", "保存来源中的工序永久编号缺失，请核对保存记录。")
                if ref not in self._arranged_refs:
                    work[ref] = (op, batch_ref, batch)
        return work

    def bind_admission(self, admission):
        """Bind this trial's admission: the batches it settled as closed out when the draft was created
        (``closed_out_batch_ids``, the live ``plan_closeout.official_scope`` of that transaction) leave every
        reading of it; the rest of the source's pending work stays deferred. Every member state (``deferred``,
        ``closed_out_op_ids``, ``unarranged``) is settled here once.

        A closed-out batch's member closes out only while its permanent operation ref is still the admission's
        live one: a source operation replaced since (``batch.sync_confirm``) has no completed actuals of its own
        and stays an ordinary member, which ``TrialProtection`` reports as ``operation_identity_changed``. Every
        selected member has a source ref (``_source_unarranged_work``)."""
        self.admission = admission
        self.closed_out_op_ids: FrozenSet[int] = frozenset(
            op["id"]
            for batch_id in admission["closed_out_batch_ids"]
            for op in self.operations[batch_id]
            if self.admission_refs_by_op_id.get(op["id"]) == self.refs_by_op_id[op["id"]]
        )
        self.deferred: Set[int] = self.source_deferred - self.closed_out_op_ids
        self.unarranged: Dict[str, Dict[str, Any]] = {
            ref: {
                "operation": op,
                "batch_ref": batch_ref,
                "batch": batch,
                "arranged": False,
                "deferred": op["id"] in self.deferred,
                "closed_out": op["id"] in self.closed_out_op_ids,
                "source_deferred": op["id"] in self.source_deferred,
            }
            for ref, (op, batch_ref, batch) in self._unarranged_work.items()
        }

    def contexts(self, rows):
        """Bind one stage's rows and every member's source-time execution; arranged rows come first."""
        execution = self.source_execution
        if not isinstance(execution, dict):
            invalid_trial_snapshot()
        result = {
            row["operation_ref"]: {
                "operation": row["original"]["operation"],
                "batch_ref": row["original"]["batch_ref"],
                "batch": row["original"]["batch"],
                "arranged": True,
                "deferred": row["original"]["operation"]["id"] in self.deferred,
                "closed_out": row["original"]["operation"]["id"] in self.closed_out_op_ids,
                "source_deferred": row["original"]["operation"]["id"] in self.source_deferred,
                "execution": row["original"]["execution"],
            }
            for row in rows
        }
        for ref, member in self.unarranged.items():
            if ref not in execution:
                invalid_trial_snapshot()
            result[ref] = dict(member, execution=execution[ref])
        if isinstance(self.source, CandidateTrialSource):
            dispositions = self.source.document["dispositions"]
            # 候选来源保存了所选批次全部工序的处置；正式计划来源没有处置。
            for ref, context in result.items():
                if ref not in dispositions:
                    invalid_trial_snapshot()
                context["disposition"] = dispositions[ref]
        return result
