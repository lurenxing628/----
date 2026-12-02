"""Read one run's saved results and one verified candidate source inside the caller's existing snapshot."""

from dataclasses import dataclass, field
from functools import cached_property
from typing import Any, Dict, Optional, Sequence, Tuple, cast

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
from .decision_metrics import admission_operation_refs
from .gantt_graph import candidate_gantt_graph
from .plan_closeout import closed_out_disposition_ids


def candidate_snapshot_identity(run_ref, candidate_ref):
    """Permanent source identity; query scope is bound by the read context."""
    return {"read_contract_version": 1, "run_ref": run_ref, "candidate_ref": candidate_ref}


@dataclass(frozen=True)
class SavedRun:
    """One run's saved archive as this snapshot read it: its head, its receipt (None while the run is queued or
    running) bound to the run's candidate list, its capture and the capture's generation facts. Dispositions load
    on demand from ``WorkbenchRunJobs.dispositions_json``."""

    run: Dict[str, Any]
    receipt: Optional[RunReceipt]
    capture: Dict[str, Any]
    facts: GenerationFacts
    _store: Any = field(repr=False, compare=False)

    @property
    def persisted(self) -> PersistedReceipt:
        """The receipt of a run with candidates: only a persisted receipt lists any (``validate_manifest``)."""
        return cast(PersistedReceipt, self.receipt)

    @cached_property
    def disposition(self) -> Dict[str, Dict[str, Any]]:
        """The run's admitted operation dispositions from ``WorkbenchRunJobs.dispositions_json``, covering its
        admitted operations."""
        return completed_dispositions(
            self._store.dispositions(self.run["run_ref"]),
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


def load_saved_run(store, run, catalog: Sequence[Dict[str, Any]]) -> SavedRun:
    """The one load of a run's saved archive. ``catalog`` is the run's candidate list (store rows or the saved
    decision header's); the receipt must list exactly those candidates."""
    receipt = store.receipt(run)
    validate_manifest(catalog, receipt)
    capture = store.capture(run["run_ref"])
    return SavedRun(run, receipt, capture, store.generation_facts(capture), store)


def load_saved_candidate(store, candidate_ref: str, *, run_ref: str) -> Tuple[SavedRun, Dict[str, Any]]:
    """Load one run's saved archive and one verified candidate record inside it without scanning sibling artifacts.

    ``run_ref`` is the run the candidate's own relation row names (``CandidateStore.candidate_run``), read by the
    caller from the same row ``store.candidate`` reads."""
    run = store.run(run_ref)
    receipt = store.receipt(run)
    candidate = store.candidate(candidate_ref)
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
    _saved_run: SavedRun = field(repr=False, compare=False)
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
        return self._saved_run.closed_out_op_ids

    @cached_property
    def tasks(self):
        return self.project_tasks(self.raw_tasks)

    @cached_property
    def unplanned(self):
        return unplanned_projection(
            self.disposition,
            self.facts,
            closed_out_ids=self.closed_out_op_ids,
            scheduled_op_ids=self.scheduled_op_ids,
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
        )

    @cached_property
    def gantt_graph(self):
        resource_keys = {
            row["row_ref"]: (row["machine_id"], row["operator_id"])
            for row in self.raw_tasks
        }
        return candidate_gantt_graph(
            self.tasks,
            self.facts,
            resource_keys,
            scope="full_candidate",
            unavailable_reason="此候选方案未保存完整的工艺前后关系，暂时无法显示关联线和关键链。",
            task_intervals=self.task_intervals,
        )

    @cached_property
    def operation_effort_projection(self):
        return candidate_operation_effort_projection(self)


def read_candidate_source(store, candidate_ref) -> CandidateReadSource:
    """Load one candidate's source on its own: its run, lightweight candidate manifest, the target candidate's
    artifact and its saved tasks (without decoding sibling candidates' artifacts). ``candidate_ref`` is an admitted
    external reference (``workbench_trial.create_input``)."""
    run_ref = store.candidate_run(candidate_ref)
    saved, candidate = load_saved_candidate(store, candidate_ref, run_ref=run_ref)
    return CandidateReadSource.of(saved, candidate, validate_candidate_tasks(store, candidate, saved.facts))
