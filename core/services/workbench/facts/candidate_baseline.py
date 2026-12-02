"""Decode admission facts and bind their archived Schedule identities."""

from typing import NoReturn

from core.models.workbench_load_limits import MAX_RUN_RECORD_TASKS
from core.models.workbench_preflight import AdmittedRunInput
from core.models.workbench_run_candidate import reject
from core.shared.local_datetime import row_interval

from .candidate_tasks import frozen_occupied_segment_details
from .candidate_values import bounded_size
from .decision_metrics import admission_operation_refs
from .plan_closeout import closeout_operation_refs, closeout_scope
from .zero_duration import point_event_dto


def invalid_baseline() -> NoReturn:
    reject("candidate_baseline_invalid", "排产时的对照资料不完整，无法对比。请重新排产后查看。", 500)


class ArchivedAdmissionPlan:
    """The official plan an admission captured, read from its archived ScheduleHistory and Schedule rows."""

    def __init__(self, facts):
        self.facts = facts
        self.baseline = facts.baseline
        self._bindings()

    def _bindings(self):
        """Bind each baseline row to its stored identities. The rows are the archived Schedule rows of the baseline
        version (``official_baseline``): ``validate_production_archive`` admits the archive's structure, column sets,
        row widths and revisions, while permanent refs, instants, point flag, ``source`` and one row per
        ``(version, op_id)`` are held by table ``CHECK`` and unique constraints on write and captured verbatim in the
        read snapshot. A row's ``op_id`` must be its ``operation_ref``'s, so one row per ``op_id`` is also one row per
        operation."""
        rows = self.baseline["rows"]
        bounded_size(len(rows), MAX_RUN_RECORD_TASKS)
        self.by_operation = {}
        for row in rows:
            ref = row["operation_ref"]
            if self.facts.operations.get(ref) != row["op_id"] or row["op_id"] not in self.facts.tables["BatchOperations"]:
                invalid_baseline()
            self.by_operation[ref] = {**row, "row_ref": row["task_ref"]}


class AdmissionBaseline(ArchivedAdmissionPlan):
    """Bind saved admission execution without replaying its historical formulas."""

    def __init__(self, capture, facts, disposition):
        super().__init__(facts)
        self.segment_intervals = {}
        self.run_input = self._run_input(capture["input"])
        self.selected = self._selected(disposition)
        self._execution()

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
        """The admitted operations, which ``disposition`` must cover exactly, each with its archived operation and batch.

        A selected operation's archived row and batch ref are read through the archive relations
        (``GenerationFacts.operation``, ``entity_ref``); ``admission_operation_refs`` already read both for every
        selected ref. Each row's ``op_id`` is indexed directly (``completed_dispositions`` admits it on stored reads;
        acceptance builds it). A stored row's ``batch_ref`` is admitted only here, so its absence stays a mismatch."""
        facts = self.facts
        selected = admission_operation_refs(facts, self.run_input.settings)
        if selected != set(disposition):
            invalid_baseline()
        for ref, item in disposition.items():
            op = facts.operation(ref)
            if item["op_id"] != op["id"] or item.get("batch_ref") != facts.entity_ref("batch", op["batch_id"]):
                invalid_baseline()
        return selected

    def _execution_scope(self):
        """Every operation with a permanent ref of the selected batches and of the baseline version's own batches,
        the scope the admission projected (``run_execution_projections``: closeout is judged per whole batch)."""
        facts = self.facts
        selected_batches = {facts.operation(ref)["batch_id"] for ref in self.selected}
        scope = closeout_scope(
            facts.tables["BatchOperations"].values(), selected_batches, {row["op_id"]: row for row in self.baseline["rows"]}
        )
        return closeout_operation_refs(scope, facts.operation_refs)

    def _execution(self):
        expected = self._execution_scope()
        projected = self.facts.execution
        if not expected <= projected.keys():
            invalid_baseline()
        for ref, projection in projected.items():
            if ref not in expected and (ref not in self.facts.operations or projection["execution_state"] == "unreported"):
                invalid_baseline()
            current = projection["current_task_ref"]
            if ref in self.by_operation:
                if current != self.by_operation[ref]["task_ref"]:
                    invalid_baseline()
            elif current is not None:
                invalid_baseline()

    def operation_segment(self, ref):
        """The operation's one baseline row (one Schedule row per version and operation), or None when unarranged."""
        return self.segment(self.by_operation[ref]) if ref in self.by_operation else None

    @staticmethod
    def _row_resource(row, kind):
        """The row's ``kind`` resource: an adopted task records its id, permanent ref and name together
        (``official_persistence.build_task_snapshot``), and neither ref nor name without one. The name is the one the
        adoption recorded: a run's archived ``NOT NULL`` name, which every write entry admits, or the one a trial
        saved at the time it chose."""
        ref = row[kind + "_ref"]
        if ref is None:
            return None
        return {"ref": ref, "label": row[kind + "_label"]}

    def segment(self, row):
        start, end = row_interval(row)
        start_iso = start.isoformat()
        point = point_event_dto() if row["is_point_event"] else {}
        self.segment_intervals[row["row_ref"]] = (start, end)
        item = {
            "row_ref": row["row_ref"],
            "start": start_iso,
            "end": start_iso if start == end else end.isoformat(),
            **point,
            "elapsed_hours": (end - start).total_seconds() / 3600,
            "machine": self._row_resource(row, "machine"),
            "operator": self._row_resource(row, "operator"),
            "source": row["source"],
            "supplier": self._row_resource(row, "supplier"),
            "effective_processing_hours": None,
        }
        if start == end or item["source"] != "internal":
            occupied_machines, occupied_operators, occupied_segments = [], [], []
        elif row["basis_kind"] == "execution_seed":
            frozen = self.baseline["frozen_segments"].get(row["operation_ref"])
            if not frozen:
                invalid_baseline()
            occupied_machines, occupied_operators, occupied_segments = frozen_occupied_segment_details(frozen)
        else:
            occupied_machines = [] if item["machine"] is None else [item["machine"]["ref"]]
            occupied_operators = [] if item["operator"] is None else [item["operator"]["ref"]]
            occupied_segments = []
        item["occupied_machine_refs"] = occupied_machines
        item["occupied_operator_refs"] = occupied_operators
        item["occupied_segments"] = occupied_segments
        return item
