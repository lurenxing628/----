"""Decode admission facts and bind their archived Schedule identities."""

from typing import Dict, NoReturn, Tuple

from core.models.workbench_load_limits import MAX_RUN_RECORD_TASKS
from core.models.workbench_preflight import AdmittedRunInput
from core.models.workbench_run_candidate import reject
from core.shared.local_datetime import row_interval

from .arrangement_segments import (
    ArrangementSegment,
    arrangement_segments,
    frozen_history_segments,
    occupied_resource_refs,
    occupied_segment_dtos,
)
from .candidate_facts import recorded_resource
from .candidate_values import bounded_size
from .plan_closeout import closeout_operation_refs, closeout_scope
from .zero_duration import point_event_dto


def invalid_baseline() -> NoReturn:
    reject("candidate_baseline_invalid", "排产时的对照资料不完整，无法对比。请重新排产后查看。", 500)


class AdmissionBaseline:
    """Bind saved admission execution to the official plan it captured without replaying its historical formulas.

    The plan is read only from its baseline version's own archive (``GenerationFacts.baseline_archive``): an operation
    or batch deleted, replaced or withdrawn since publication still reads as that version published it."""

    def __init__(self, capture, facts, disposition):
        self.facts = facts
        self.baseline = facts.baseline
        self.by_operation = self._bindings()
        self.segment_intervals = {}
        self.segments_by_row: Dict[str, Tuple[ArrangementSegment, ...]] = {}
        self.run_input = self._run_input(capture["input"])
        self.selected = self._selected(disposition)
        self._execution()

    def _bindings(self):
        """Each baseline row by its permanent operation ref. The rows are the archived Schedule rows of the baseline
        version (``GenerationFacts.baseline_archive``): ``validate_production_archive`` admits the archive's
        structure, column sets, row widths and revisions, while permanent refs, instants, point flag, ``source`` and
        one row per ``(version, operation_ref)`` (``idx_schedule_version_op_ref_unique``) are held by table ``CHECK``
        and unique constraints on write and captured verbatim in the read snapshot. A row's ``task_ref`` is its public
        ``row_ref`` (``segment``)."""
        rows = self.facts.baseline_archive.rows
        bounded_size(len(rows), MAX_RUN_RECORD_TASKS)
        return {row["operation_ref"]: row for row in rows}

    def _run_input(self, run_input: AdmittedRunInput) -> AdmittedRunInput:
        """``run_input`` is the run's admitted input: ``run_history_projection.admitted_run_input`` on every stored
        read, the preflight's admitted input while the run is being accepted. Only this baseline's own conditions
        remain: at least one batch, each one an archived batch."""
        batch_refs = run_input.settings["batch_refs"]
        if not batch_refs:
            invalid_baseline()
        batches = {
            ref
            for (kind, key), ref in self.facts.entity_refs.items()
            if kind == "batch" and key in self.facts.tables["Batches"]
        }
        if not set(batch_refs) <= batches:
            invalid_baseline()
        return run_input

    def _selected(self, disposition):
        """The admitted operations: ``disposition``'s keys, which already cover exactly the run's admitted operations. A
        stored run's are checked against ``admission_operation_refs`` (``SavedRun.disposition``), the worker's against the
        scope its admission saved (``build_decision_read_models``), and acceptance builds one row per operation of the
        selected batches.

        Each row is bound to its archived operation and batch (``GenerationFacts.operation``, ``entity_ref``): its
        ``op_id`` is indexed directly (``completed_dispositions`` admits it on stored reads; acceptance builds it). A
        stored row's ``batch_ref`` is admitted only here, so its absence stays a mismatch."""
        facts = self.facts
        for ref, item in disposition.items():
            op = facts.operation(ref)
            if item["op_id"] != op["id"] or item.get("batch_ref") != facts.entity_ref("batch", op["batch_id"]):
                invalid_baseline()
        return disposition.keys()

    def _execution_scope(self):
        """Every operation with a permanent ref of the selected batches and of the baseline version's chassis batches,
        the scope the admission projected (``run_execution_projections``: closeout is judged per whole batch)."""
        facts = self.facts
        selected_batches = {facts.operation(ref)["batch_id"] for ref in self.selected}
        scope = closeout_scope(
            facts.tables["BatchOperations"].values(), selected_batches, facts.baseline_chassis_batch_ids)
        return closeout_operation_refs(scope, facts.operation_refs)

    def _execution(self):
        """The saved execution projections cover the admission's scope, each naming its current task: an operation the
        baseline version arranged whose batch is still in that version's chassis (``baseline_chassis_batch_ids``: not
        withdrawn, not deleted) has that row's task; every other operation has none, including one the version arranged
        in a batch withdrawn from it since, whose archived row stays in ``by_operation`` for comparison."""
        facts = self.facts
        expected = self._execution_scope()
        projected = facts.execution
        if not expected <= projected.keys():
            invalid_baseline()
        chassis = facts.baseline_chassis_batch_ids
        for ref, projection in projected.items():
            if ref not in expected and (ref not in facts.operations or projection["execution_state"] == "unreported"):
                invalid_baseline()
            row = self.by_operation.get(ref)
            current = None
            if row is not None and facts.operation(ref)["batch_id"] in chassis:
                current = row["task_ref"]
            if projection["current_task_ref"] != current:
                invalid_baseline()

    def operation_segment(self, ref):
        """The operation's one baseline row (one Schedule row per version and operation), or None when unarranged."""
        return self.segment(self.by_operation[ref]) if ref in self.by_operation else None

    def segment(self, row):
        start, end = row_interval(row)
        start_iso = start.isoformat()
        point = point_event_dto() if row["is_point_event"] else {}
        self.segment_intervals[row["task_ref"]] = (start, end)
        item = {
            "row_ref": row["task_ref"],
            "start": start_iso,
            "end": start_iso if start == end else end.isoformat(),
            **point,
            "elapsed_hours": (end - start).total_seconds() / 3600,
            "machine": recorded_resource(row, "machine"),
            "operator": recorded_resource(row, "operator"),
            "source": row["source"],
            "supplier": recorded_resource(row, "supplier"),
            "effective_processing_hours": None,
        }
        frozen = (
            self.baseline["frozen_segments"].get(row["operation_ref"])
            if item["source"] == "internal"
            else None
        )
        if start != end and item["source"] == "internal" and row["basis_kind"] == "execution_seed" and not frozen:
            invalid_baseline()
        segments = arrangement_segments(
            source=item["source"],
            retention_reason=row["retention_reason"],
            interval=(start, end),
            machine=item["machine"],
            operator=item["operator"],
            history=frozen_history_segments(frozen),
        )
        self.segments_by_row[row["task_ref"]] = segments
        occupied_machines, occupied_operators = occupied_resource_refs(segments)
        item["occupied_machine_refs"] = occupied_machines
        item["occupied_operator_refs"] = occupied_operators
        item["occupied_segments"] = occupied_segment_dtos(segments)
        return item
