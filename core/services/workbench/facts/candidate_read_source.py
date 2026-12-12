"""Read one run's saved results and one verified candidate source inside the caller's existing snapshot."""

from dataclasses import dataclass, field
from functools import cached_property
from typing import Any, Dict, Optional, Sequence, Tuple, cast

from core.models.content import read_stored_json
from core.models.scheduler_public_errors import failure_reasons_by_op_id
from core.models.workbench_run_receipt import PersistedReceipt, RunReceipt

from .candidate_effort import candidate_operation_effort_projection
from .candidate_facts import GenerationFacts
from .candidate_projection import completed_dispositions, validate_manifest, validate_single_candidate_receipt
from .candidate_tasks import (
    ValidatedCandidateTasks,
    project_validated_tasks,
    unplanned_projection,
    validate_candidate_tasks,
)
from .candidate_values import corrupt
from .decision_metrics import admission_operation_refs
from .gantt_graph import candidate_gantt_graph
from .plan_closeout import closed_out_disposition_ids
from .preflight_dependencies import material_deferred_reasons


def candidate_snapshot_identity(run_ref, candidate_ref):
    """Permanent source identity; query scope is bound by the read context."""
    return {"read_contract_version": 1, "run_ref": run_ref, "candidate_ref": candidate_ref}


class RunArchive:
    """One run's saved archive as this snapshot read it: its capture and the capture's generation facts, held by each
    kind of read (``SavedRunArchive``, ``SavedRun``). The admitted dispositions and the closeout they settle load here
    on their first read, from the same store."""

    capture: Dict[str, Any]
    facts: GenerationFacts
    _store: Any

    @property
    def run_ref(self) -> str:
        """The run whose archive this is, as its capture names it (``CandidateStore.capture``)."""
        return self.capture["run_ref"]

    @cached_property
    def disposition(self) -> Dict[str, Dict[str, Any]]:
        """The run's admitted operation dispositions from ``WorkbenchRunJobs.dispositions_json``, covering its
        admitted operations."""
        return completed_dispositions(
            self._store.dispositions(self.run_ref),
            expected_refs=admission_operation_refs(self.facts, self.capture["input"].settings),
        )

    @cached_property
    def closed_out_op_ids(self):
        return closed_out_disposition_ids(
            self.disposition.values(),
            self.capture["input"].dates.start,
            operations=self.facts.tables["BatchOperations"].values(),
            context_verdicts=self.facts.context_verdicts,
            batches_by_id=self.facts.tables["Batches"],
        )[1]


@dataclass(frozen=True)
class SavedRunArchive(RunArchive):
    """A run's archive read without its head or receipt (``load_saved_run_archive``)."""

    capture: Dict[str, Any]
    facts: GenerationFacts
    _store: Any = field(repr=False, compare=False)


@dataclass(frozen=True)
class SavedRun(RunArchive):
    """A run's archive read with its head and its receipt (None while the run is queued or running) bound to the
    run's candidate list."""

    run: Dict[str, Any]
    receipt: Optional[RunReceipt]
    capture: Dict[str, Any]
    facts: GenerationFacts
    _store: Any = field(repr=False, compare=False)

    @property
    def persisted(self) -> PersistedReceipt:
        """The receipt of a run with candidates: only a persisted receipt lists any (``validate_manifest``)."""
        return cast(PersistedReceipt, self.receipt)


def load_saved_run(store, run, catalog: Sequence[Dict[str, Any]]) -> SavedRun:
    """The one load of a run's saved archive. ``catalog`` is the run's candidate list (store rows or the saved
    decision header's); the receipt must list exactly those candidates."""
    receipt = store.receipt(run)
    validate_manifest(catalog, receipt)
    capture = store.capture(run["run_ref"])
    return SavedRun(run, receipt, capture, store.generation_facts(capture), store)


def load_saved_run_archive(store, run_ref: str) -> SavedRunArchive:
    """Load only one run's input capture and admitted GenerationFacts without reading its head, receipt, any
    candidate artifact, candidate tasks or sibling candidates."""
    capture = store.capture(run_ref)
    return SavedRunArchive(capture, store.generation_facts(capture), store)


def load_saved_candidate(store, candidate_ref: str) -> Tuple[SavedRun, Dict[str, Any]]:
    """Load one verified candidate record and the saved archive of the run its own row names, without scanning
    sibling artifacts."""
    candidate = store.candidate(candidate_ref)
    run_ref = candidate["run_ref"]
    run = store.run(run_ref)
    receipt = store.receipt(run)
    validate_single_candidate_receipt(candidate, receipt)
    capture = store.capture(run_ref)
    return SavedRun(run, receipt, capture, store.generation_facts(capture), store), candidate


@dataclass(frozen=True)
class CandidateReadSource:
    run: Dict[str, Any]
    candidate: Dict[str, Any]
    disposition: Dict[str, Dict[str, Any]]
    capture: Dict[str, Any]
    facts: GenerationFacts
    receipt: PersistedReceipt
    raw_tasks: list
    scheduled_op_ids: set
    task_intervals: dict
    prepared_tasks: dict
    saved_run: SavedRun = field(repr=False, compare=False)
    _task_by_row_ref: dict = field(default_factory=dict, repr=False)

    @classmethod
    def of(cls, run: SavedRun, candidate, tasks: ValidatedCandidateTasks) -> "CandidateReadSource":
        """A candidate of a run already read in this snapshot."""
        return cls(
            run.run, candidate, run.disposition, run.capture, run.facts, run.persisted,
            tasks.raw_tasks, tasks.scheduled_op_ids, tasks.task_intervals, tasks.prepared_tasks,
            run,
        )

    @property
    def closed_out_op_ids(self):
        return self.saved_run.closed_out_op_ids

    @cached_property
    def tasks(self):
        return self.project_tasks(self.raw_tasks)

    @cached_property
    def failure_reasons(self) -> Dict[int, Dict[str, str]]:
        return failure_reasons_by_op_id(self.candidate["artifact"]["summary"]["failure_details"])

    @cached_property
    def unplanned(self):
        return unplanned_projection(
            self.disposition,
            self.facts,
            closed_out_ids=self.closed_out_op_ids,
            scheduled_op_ids=self.scheduled_op_ids,
            failure_reasons=self.failure_reasons,
        )

    def project_tasks(self, rows):
        missing = [row for row in rows if row["row_ref"] not in self._task_by_row_ref]
        if missing:
            for task in project_validated_tasks(
                missing, self.facts, self.task_intervals, prepared_tasks=self.prepared_tasks,
            ):
                self._task_by_row_ref[task["row_ref"]] = task
        return [self._task_by_row_ref[row["row_ref"]] for row in rows]

    def project_unplanned_for_batch(self, batch_ref):
        batch_disposition = {
            ref: row
            for ref, row in self.disposition.items()
            if self.facts.operation_batch_ref(ref) == batch_ref
        }
        return unplanned_projection(
            batch_disposition,
            self.facts,
            closed_out_ids=self.closed_out_op_ids,
            scheduled_op_ids=self.scheduled_op_ids,
            failure_reasons=self.failure_reasons,
        )

    @cached_property
    def gantt_graph(self):
        resource_keys = {
            row["row_ref"]: (row["machine_id"], row["operator_id"])
            for row in self.raw_tasks
        }
        return candidate_gantt_graph(self.tasks, self.facts, resource_keys, task_intervals=self.task_intervals)

    @cached_property
    def material_deferred_reasons(self) -> Dict[int, str]:
        """The run's material-deferred operations, op id → deferral reason (``material_deferred_reasons``): the
        candidate's effort and delivery views read this one result."""
        return material_deferred_reasons(self.disposition.values(), self.capture["input"].settings)

    @cached_property
    def operation_effort_projection(self):
        return candidate_operation_effort_projection(self)


def saved_candidate_catalog(store, candidate: Dict[str, Any]) -> Dict[str, Any]:
    """按候选编号窄读 ``WorkbenchRunCandidateReadModels.summary_json`` 预存的 ``catalog``（不做读侧重算）。"""
    row = store.run_repo.candidate_catalog(candidate["candidate_ref"])
    if row is None or row[0] != candidate["run_ref"] or row[1] is None:
        corrupt()
    catalog = read_stored_json(row[1], dict)
    if catalog.get("candidate_ref") != candidate["candidate_ref"] or catalog.get("run_ref") != candidate["run_ref"]:
        corrupt()
    return catalog


def read_candidate_source(store, candidate_ref) -> CandidateReadSource:
    """Load one candidate's source on its own: the candidate's record, its run's saved archive and its saved tasks
    (without decoding sibling candidates' artifacts). ``candidate_ref`` is an admitted external reference
    (``workbench_trial.create_input``)."""
    saved, candidate = load_saved_candidate(store, candidate_ref)
    return CandidateReadSource.of(saved, candidate, validate_candidate_tasks(store, candidate, saved.facts))
