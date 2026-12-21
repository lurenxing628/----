"""Candidate base source for trial drafts and scenarios, backed directly by its run archive."""

from collections import defaultdict
from dataclasses import dataclass
from functools import cached_property
from typing import Any, Callable, Dict, FrozenSet, Iterable, Mapping, Tuple

from core.models.workbench_preflight import HoldWindowSpec, RunDates
from core.models.workbench_trial import reject
from core.services.workbench.facts.candidate_facts import GenerationFacts
from core.services.workbench.facts.candidate_read_source import RunArchive, load_saved_run_archive
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.preflight_dependencies import material_deferred_reasons

_TRIAL_FACTS_INVALID = "试调草稿保存的现场资料已损坏，不能继续核对或采用，正式计划没有改变。请从当前正式计划重新发起试调。"


@dataclass(frozen=True)
class CandidateTrialSource:
    """A candidate base as its draft stores it (``trial/base._candidate``), holding the archive of the run the
    candidate was generated from (``RunArchive``): the ``SavedRun`` ``read_candidate_source`` read when the draft is
    created, the head-less ``SavedRunArchive`` ``from_stored`` reads back when a stored draft is loaded
    (``trial_policy.load_draft_source``). The draft stores only the run/candidate refs, never a duplicate of the run's
    dispositions."""

    document: Mapping[str, Any]
    saved_run: RunArchive

    @classmethod
    def from_stored(cls, store: CandidateStore, document: Mapping[str, Any]) -> "CandidateTrialSource":
        """Read a stored candidate trial source from its run archive through the caller's request-local ``store``
        (input and GenerationFacts only, without loading the candidate artifact, its tasks or sibling candidates):
        readers sharing one store read and admit one run's archive once."""
        run_ref = document.get("run_ref")
        candidate_ref = document["identity"].get("candidate_ref")
        if type(run_ref) is not str or not run_ref or type(candidate_ref) is not str or not candidate_ref:
            reject("trial_snapshot_invalid", _TRIAL_FACTS_INVALID)
        # 候选运行记录自身的损坏与超限由读取方如实报出，不改说成草稿损坏。
        return cls(document, load_saved_run_archive(store, run_ref))

    @property
    def run_ref(self) -> str:
        return self.saved_run.run_ref

    @property
    def facts(self) -> GenerationFacts:
        return self.saved_run.facts

    @property
    def disposition(self) -> Dict[str, Dict[str, Any]]:
        return self.saved_run.disposition

    @cached_property
    def deferred_reasons(self) -> Dict[int, str]:
        return material_deferred_reasons(self.disposition.values(), self.settings)

    @property
    def closed_out_op_ids(self) -> FrozenSet[int]:
        return self.saved_run.closed_out_op_ids

    @property
    def settings(self) -> Dict[str, Any]:
        return self.saved_run.capture["input"].settings

    @property
    def dates(self) -> RunDates:
        return self.saved_run.capture["input"].dates

    @property
    def hold_spec(self) -> HoldWindowSpec:
        return self.saved_run.capture["input"].hold_spec

    @property
    def slot_operation_types(self) -> Dict[str, Dict[str, Any]]:
        """The type a new slot of each arranged operation holds, by operation ref: a candidate's tasks carry their
        operations' own types, so it is the table the run recorded (``operation_types``)."""
        return self.document["operation_types"]

    def source_execution(self, admission: Mapping[str, Any]) -> Mapping[str, Any]:
        """The source-time execution snapshot of a candidate base: its run capture's execution map."""
        return self.facts.execution

    def delivery_scope(
        self,
        rows: Iterable[Mapping[str, Any]],
        *,
        admission_op_ids: Mapping[str, int],
        admission_operations: Mapping[int, Dict[str, Any]],
        admission_entity_refs: Mapping[Tuple[str, str], str],
        admission_batches: Mapping[str, Dict[str, Any]],
    ) -> Tuple[
        Dict[str, Dict[str, Any]],
        Dict[str, list],
        Dict[int, str],
        FrozenSet[str],
        FrozenSet[str],
        Dict[str, Dict[str, Any]],
    ]:
        """A candidate keeps its run archive's batches, operations, material-deferred operations and closed-out
        members, reading dispositions and closeout directly from ``saved_run``."""
        facts, settings = self.facts, self.settings
        # Every selected ref is an archived batch's (``AdmissionBaseline``). The delivery comparison and the
        # unplanned list keep the archive's ref order, the order these batches' refs were created.
        selected = {
            ref: facts.related("Batches", facts.batch_id(ref))
            for ref in settings["batch_refs"]
        }
        batches = {
            ref: selected[ref]
            for (kind, _), ref in facts.entity_refs.items()
            if kind == "batch" and ref in selected
        }
        by_batch: Dict[str, list] = defaultdict(list)
        for operation in facts.tables["BatchOperations"].values():
            by_batch[operation["batch_id"]].append(operation)
        refs = facts.operation_refs
        source_deferred = frozenset(refs[op_id] for op_id in self.deferred_reasons)
        source_closed_out_refs = frozenset(refs[op_id] for op_id in self.closed_out_op_ids)
        return batches, by_batch, refs, source_deferred, source_closed_out_refs, batches

    def unarranged_context(
        self, ref: str, member: Mapping[str, Any], execution: Mapping[str, Any]
    ) -> Dict[str, Any]:
        """Bind one unarranged member's source-time execution and run disposition (``RunArchive.disposition`` already
        verified full coverage over the run's admitted operations)."""
        return {**member, "execution": execution, "disposition": self.disposition[ref]}

    def record_slot_operation_types(self, resolver: Callable[[], Dict[str, Dict[str, Any]]]) -> None:
        """候选来源的槽位工种已随运行归档记入 ``operation_types``，建稿不再另写。"""
