"""Interpret acceptance-time facts only; current replacement entities are irrelevant."""

from collections import defaultdict
from datetime import datetime
from functools import cached_property
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Tuple, cast

from core.models.batch import DueDateRecord, parse_stored_due_date
from core.models.target_quantity import target_quantity
from core.models.workbench_run_candidate import reference
from core.models.workbench_run_compute import CandidateRunInputError
from core.services.execution.projection import execution_report_timeline

from .archived_capture import ArchivedFactsCapture
from .arrangement_segments import HistorySegment
from .candidate_values import corrupt, gap, is_blob_metadata, number
from .history_documents import HistoryDocuments
from .plan_closeout import is_valid_completed_execution
from .preflight_checks import ExternalContextVerdicts
from .production_capture import official_baseline_and_history, validate_production_archive
from .run_input_codec import PreparedExecutionArchive, prepare_execution_projections, restore_execution_projection
from .version_archive import NO_VERSION_ARCHIVE, VersionArchive

OccupiedSegmentTuple = Tuple[datetime, datetime, Dict[str, str], Dict[str, str]]

# The key column each archived table besides ``BatchOperations`` is read by.
TABLE_KEYS = {
    "Batches": "batch_id",
    "Parts": "part_no",
    "Machines": "machine_id",
    "Operators": "operator_id",
    "Suppliers": "supplier_id",
    "OpTypes": "op_type_id",
}


def operation_type_ref(refs, type_id) -> Optional[str]:
    """An operation type's permanent ref in one set of facts (``refs`` keyed ``("op_type", id)``): every reader of an
    operation's type takes it from the operation through here, its name with it (``operation_type_identity``) or
    alone. An operation without a type (``BatchOperations.op_type_id`` is nullable) has none. Any other type is
    registered: ``OpTypes`` is archived whole with every active permanent ref, a type in use cannot be deleted and every
    type row keeps one active ref (``wb_ref_op_type_*``); a missing one is a corrupt archive."""
    return None if type_id is None else refs[("op_type", type_id)]


def operation_type_identity(refs, op_types, type_id):
    """An operation type's permanent ref (``operation_type_ref``) and its name in the same facts (``op_types`` by id);
    an operation without a type has neither."""
    ref = operation_type_ref(refs, type_id)
    return ref, None if ref is None else op_types[type_id]["name"]


# The archived table of each resource kind an operation or arrangement assigns.
RESOURCE_TABLES = {"machine": "Machines", "operator": "Operators", "supplier": "Suppliers"}


def recorded_resource(row, kind):
    """The ``kind`` resource a published version's ``Schedule`` or ``ScheduleDeferredOperations`` row froze: an adopted
    task or deferred operation records its id, permanent ref and name together (``official_persistence``
    ``build_task_snapshot`` / ``build_work_snapshot``), and neither ref nor name without one. The name is the one the
    adoption recorded: a run's archived ``NOT NULL`` name, which every write entry admits, or the one a trial saved at
    the time it chose."""
    ref = row[kind + "_ref"]
    if ref is None:
        return None
    return {"ref": ref, "label": row[kind + "_label"]}


def admit_generation_facts(capture) -> "GenerationFacts":
    """The one admission of a stored generation capture, at its storage boundary: the production archive
    (``validate_production_archive``) and the permanent refs its execution rows are keyed by, each belonging to an
    archived operation. An archive this process has just built is indexed as it is (``GenerationFacts``)."""
    try:
        validate_production_archive(capture["facts"])
    except ValueError:
        corrupt()
    facts = GenerationFacts(capture)
    for ref in facts.execution:
        reference(ref, stored=True)
        if ref not in facts.operations:
            corrupt()
    return facts


class GenerationFacts:
    def __init__(self, capture, *, admitted_execution: Optional[PreparedExecutionArchive] = None):
        """Index an admitted compact production archive's original tables and the capture's execution rows."""
        self._init_archive(capture["facts"])
        if admitted_execution is None:
            try:
                admitted_execution = prepare_execution_projections(capture["execution"])
            except CandidateRunInputError:
                corrupt()
        self.execution_archive: PreparedExecutionArchive = admitted_execution
        self.execution: Dict[str, Dict[str, Any]] = admitted_execution.by_ref

    def _init_archive(self, facts):
        self.archive = facts
        self.archived_capture = ArchivedFactsCapture(facts)
        self.tables = {
            "BatchOperations": self.archived_capture.index("BatchOperations", "id"),
            **{name: self.archived_capture.index(name, key) for name, key in TABLE_KEYS.items()},
        }
        self._operation_labels = {}
        self._batch_dues: Dict[str, DueDateRecord] = {}
        self._baseline_batch_dues: Dict[str, DueDateRecord] = {}
        self._execution_history: Dict[str, Optional[Tuple[HistorySegment, ...]]] = {}

    @property
    def entity_refs(self):
        return self.archived_capture.entity_refs

    @property
    def operations(self):
        return self.archived_capture.operation_ids_by_ref

    def table(self, name):
        """An immutable saved table, decoded once for all consumers of this source."""
        return self.archived_capture.table(name)

    def version_archive_scope(self, version: int) -> VersionArchive:
        """An archived official version's own archive (``VersionArchive``), built once for every reader of this
        source; a run archive keeps only its baseline version's (``ProductionFactsCapture.scoped_archive``)."""
        return self.archived_capture.version_archive_scope(version)

    def history_documents(self, history: Mapping[str, Any]) -> HistoryDocuments:
        """The documents of an archived ``ScheduleHistory`` row, built once per version: each is decoded once for
        every reader of this source."""
        return self.archived_capture.history_documents(history)

    @cached_property
    def _official_baseline_pair(self) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        return official_baseline_and_history(self)

    @property
    def baseline(self) -> Dict[str, Any]:
        """The official plan the admission captured, read from this archive (``official_baseline``)."""
        return self._official_baseline_pair[0]

    @property
    def baseline_history(self) -> Optional[Dict[str, Any]]:
        """The ``ScheduleHistory`` row of ``baseline``, located in the same single pass."""
        return self._official_baseline_pair[1]

    @property
    def baseline_archive(self) -> VersionArchive:
        """The baseline version's own archive, the one ``baseline`` was read from (``version_archive_scope``): its
        rows, batch heads and deferred operations. Every official-side read of this run reads the plan through it,
        never through this archive's current batches and operations, so a batch or operation deleted or replaced
        since publication still reads as published."""
        version = self.baseline["version"]
        return NO_VERSION_ARCHIVE if version is None else self.version_archive_scope(version)

    @property
    def baseline_chassis_batch_ids(self) -> FrozenSet[str]:
        """The baseline version's chassis batches as the admission captured them, the archived capture's own
        (``FactsCaptureBase.active_chassis_batch_ids`` over this archive's live batch refs): the capture kept every batch
        head ref of that version with its liveness and the version's withdrawals. Closeout at admission is judged per
        whole batch over them (``closeout_scope``)."""
        version = self.baseline["version"]
        return frozenset() if version is None else self.archived_capture.active_chassis_batch_ids(version)

    @cached_property
    def baseline_batch_refs(self) -> FrozenSet[str]:
        """The permanent refs of the baseline version's batch heads: every batch that version holds, arranged,
        deferred whole or withdrawn since, deleted or not."""
        return frozenset(row["batch_ref"] for row in self.baseline_archive.batches.values())

    @cached_property
    def baseline_operation_batch_refs(self) -> Dict[str, str]:
        """The permanent batch ref of every operation the baseline version names, arranged or deferred, from that
        version's own batch heads."""
        archive = self.baseline_archive
        result = {row["operation_ref"]: archive.batches[row["batch_id"]]["batch_ref"] for row in archive.rows}
        result.update((ref, row["batch_ref"]) for ref, row in archive.deferred.items())
        return result

    @cached_property
    def operation_ids_by_batch(self) -> Dict[str, FrozenSet[int]]:
        grouped: Dict[str, List[int]] = defaultdict(list)
        for operation in self.tables["BatchOperations"].values():
            grouped[operation["batch_id"]].append(operation["id"])
        return {batch_id: frozenset(op_ids) for batch_id, op_ids in grouped.items()}

    @cached_property
    def operation_refs_by_batch(self) -> Dict[str, FrozenSet[str]]:
        """Each archived batch's operations by permanent ref: every archived operation has its active ref."""
        refs = self.operation_refs
        return {
            batch_id: frozenset(refs[op_id] for op_id in op_ids)
            for batch_id, op_ids in self.operation_ids_by_batch.items()
        }

    @property
    def batch_ids_by_ref(self) -> Dict[str, str]:
        return self.archived_capture.batch_ids_by_ref

    @property
    def operation_refs(self):
        return self.archived_capture.operation_refs

    @property
    def external_contexts(self):
        """The archived ``BatchExternalContexts`` by operation id, indexed once for this source's closeout judgement
        and original external relations."""
        return self.archived_capture.index("BatchExternalContexts", "operation_id")

    @cached_property
    def context_verdicts(self) -> ExternalContextVerdicts:
        """The archived external contexts' own verdicts, judged once for every closeout judgement of this source."""
        return ExternalContextVerdicts(self.external_contexts)

    @cached_property
    def resources_by_ref(self) -> Dict[Tuple[str, str], Dict[str, str]]:
        """Archived machines and operators by permanent ref with their archived names (``name`` is ``NOT NULL`` and
        every write entry rejects a blank one)."""
        return {
            (kind, ref): {"ref": ref, "label": self.related(RESOURCE_TABLES[kind], key)["name"]}
            for (kind, key), ref in self.entity_refs.items()
            if kind in ("machine", "operator")
        }

    @cached_property
    def resource_business_codes(self) -> Dict[str, str]:
        """Archived machine, operator and supplier business codes by permanent ref from ``entity_keys_by_ref``."""
        return {
            ref: key for (kind, ref), key in self.archived_capture.entity_keys_by_ref.items() if kind in RESOURCE_TABLES
        }

    def actual_resource(self, kind: str, ref: str) -> Dict[str, str]:
        """A completed internal report's archived machine or operator; its ref is the archive's (``resources_by_ref``)."""
        found = self.resources_by_ref.get((kind, ref))
        if found is None:
            corrupt()
        return found

    def _load_execution_history(self, operation_ref: str) -> Optional[Tuple[HistorySegment, ...]]:
        """Parse and cache historical actual ``HistorySegment`` entries once per ``operation_ref``:
        ``()`` for a valid completed point execution, non-empty tuple for positive segments (including
        truncated open segment when paused), or ``None`` when no valid historical actuals apply."""
        if operation_ref not in self._execution_history:
            record = self.execution.get(operation_ref)
            if record is None or not record["reports"] or record["data_quality"] == "invalid":
                self._execution_history[operation_ref] = None
            else:
                timeline = execution_report_timeline(restore_execution_projection(record))
                history = tuple(
                    HistorySegment(
                        start=seg.start,
                        end=seg.end,
                        machine=self.actual_resource("machine", cast(str, seg.actual_machine_ref)),
                        operator=self.actual_resource("operator", cast(str, seg.actual_operator_ref)),
                        report_ref=seg.report_ref,
                    )
                    for seg in timeline.history_segments
                )
                if is_valid_completed_execution(record):
                    self._execution_history[operation_ref] = history
                else:
                    self._execution_history[operation_ref] = history if history else None
        return self._execution_history[operation_ref]

    def execution_history_segments(self, operation_ref: str) -> Tuple[HistorySegment, ...]:
        """Historical actual segments of an archived operation's execution record (empty when none)."""
        history = self._load_execution_history(operation_ref)
        return () if history is None else history

    def execution_window_operation_refs(self, start: datetime, end: datetime) -> FrozenSet[str]:
        """Archived internal operations with at least one historical actual segment overlapping ``[start, end)``."""
        matched: List[str] = []
        for op_ref, record in self.execution.items():
            if not record["reports"] or record["data_quality"] == "invalid":
                continue
            if self.operation(op_ref)["source"] != "internal":
                continue
            if any(seg.start < end and seg.end > start for seg in self.execution_history_segments(op_ref)):
                matched.append(op_ref)
        return frozenset(matched)

    def execution_occupied_tuples(self, operation_ref: str) -> Optional[Tuple[OccupiedSegmentTuple, ...]]:
        """Occupied historical ``(start, end, machine, operator)`` tuples of an archived operation's reported
        execution record (completed segments, plus truncated open segment when paused)."""
        history = self._load_execution_history(operation_ref)
        if history is None:
            return None
        return tuple((seg.start, seg.end, seg.machine, seg.operator) for seg in history)

    # The archive's relations, read only through these: ``ProductionFactsCapture.scoped_archive`` keeps, in one
    # transaction, every operation of its batches with the batches and parts they belong to (foreign keys), the
    # resource and type tables whole, the active ref of every kept operation (``wb_plan_operation_*``) and of every
    # kept row (``wb_ref_*`` keeps one per row). A relation missing from a stored archive is a corrupt archive.

    def operation(self, ref, op_id=None):
        """The archived operation ``ref`` names; a saved arrangement's ``op_id`` must be the one ``ref`` names."""
        key = self.operations.get(ref)
        if key is None or op_id is not None and op_id != key:
            corrupt()
        return self.related("BatchOperations", key)

    def related(self, name, key):
        """The archived ``name`` row an archived row refers to by ``key``."""
        row = self.tables[name].get(key)
        if row is None:
            corrupt()
        return row

    def entity_ref(self, kind, key):
        """The active permanent ref of an archived row."""
        ref = self.entity_refs.get((kind, key))
        if ref is None:
            corrupt()
        return ref

    def assigned_resource(self, kind, key):
        """The archived resource an operation or a candidate task assigns by its key, with its permanent ref and archived
        name (``name`` is ``NOT NULL`` and every write entry rejects a blank one); one assigning none has none."""
        if key is None or key == "":
            return None
        return {"ref": self.entity_ref(kind, key), "label": self.related(RESOURCE_TABLES[kind], key)["name"]}

    def batch_id(self, ref):
        """The archived batch a permanent batch ref names."""
        key = self.batch_ids_by_ref.get(ref)
        if key is None:
            corrupt()
        return key

    def admitted_batch_due(self, batch_id: str) -> DueDateRecord:
        """An archived batch head's stored due date, parsed once for every candidate delivery, decision delivery and
        operation label of this source; a baseline version's own head is ``baseline_batch_due``'s."""
        if batch_id not in self._batch_dues:
            self._batch_dues[batch_id] = parse_stored_due_date(self.related("Batches", batch_id)["due_date"])
        return self._batch_dues[batch_id]

    def baseline_batch_due(self, batch_id: str) -> DueDateRecord:
        """A baseline version batch head's due date as published (``ScheduleVersionBatches``), parsed once for every
        official delivery and operation label of this source."""
        if batch_id not in self._baseline_batch_dues:
            self._baseline_batch_dues[batch_id] = parse_stored_due_date(
                self.baseline_archive.batches[batch_id]["due_date"]
            )
        return self._baseline_batch_dues[batch_id]

    def operation_batch_ref(self, ref):
        return self.entity_ref("batch", self.operation(ref)["batch_id"])

    def member_batch_ref(self, ref):
        """The permanent batch ref of an operation either side of this run names: one the baseline version names by
        that version's own batch head (it may be gone from this archive since), any other by its archived batch."""
        official = self.baseline_operation_batch_refs
        return official[ref] if ref in official else self.operation_batch_ref(ref)

    def base_operation_labels(self, ref, op):
        """This archived operation's labels, built once per capture: its quantity is its execution's target at
        generation, recorded on the same basis (piece or batch) as the archived batch quantity gives it, and its supplier
        the archived one it names (``assigned_resource``), whether or not this run arranged it."""
        if ref not in self._operation_labels:
            batch = self.related("Batches", op["batch_id"])
            gaps = []
            execution = self._execution_at_generation(ref, gaps)
            basis, _ = target_quantity(op["piece_id"], batch["quantity"])
            quantity = None
            if execution is not None and execution["target_basis"] == basis:
                quantity = execution["target_quantity"]
            else:
                gaps.append(gap("quantity", "source_missing"))
            self._operation_labels[ref] = self._labels(
                ref,
                op,
                self.entity_ref("batch", op["batch_id"]),
                batch,
                self.related("Parts", batch["part_no"])["part_name"],
                self.operation_type_labels(op["op_type_id"]),
                quantity=quantity,
                batch_quantity=batch["quantity"],
                supplier=self.assigned_resource("supplier", op["supplier_id"]),
                execution=execution,
                gaps=gaps,
                due=self.admitted_batch_due(op["batch_id"]),
            )
        return self._operation_labels[ref]

    def baseline_operation_labels(self, row):
        """The labels of an arranged or deferred row of the baseline version, from that version's own archive: the row's
        operation snapshot (sequence, piece, process and its type, source, supplier, target and batch quantities as
        published, ``recorded_resource``) and its batch's head in that version (``ScheduleVersionBatches``: number, part
        name and due date as published). Only its execution at generation is this admission's, by permanent ref; an
        operation deleted before the admission has none."""
        head = self.baseline_archive.batches[row["batch_id"]]
        gaps = []
        execution = self._execution_at_generation(row["operation_ref"], gaps)
        return self._labels(
            row["operation_ref"],
            row,
            head["batch_ref"],
            head,
            head["part_name"],
            {"process_type_ref": row["op_type_ref"], "process_type_label": row["op_type_label"]},
            quantity=row["quantity"],
            batch_quantity=row["batch_quantity"],
            supplier=recorded_resource(row, "supplier"),
            execution=execution,
            gaps=gaps,
            due=self.baseline_batch_due(row["batch_id"]),
        )

    @staticmethod
    def _labels(
        ref,
        op,
        batch_ref,
        batch,
        part_label,
        process_type,
        *,
        quantity,
        batch_quantity,
        supplier,
        execution,
        gaps,
        due: DueDateRecord,
    ):
        """``op`` carries the operation's ``seq``, ``piece_id``, ``op_type_name`` and ``source`` and ``batch`` its batch's
        ``batch_id`` and ``due_date``, which ``due`` holds parsed; ``supplier`` is the operation's own (``None`` naming
        none), arranged or not; ``gaps`` already holds the execution's own."""
        return {
            "operation_ref": ref,
            "batch_ref": batch_ref,
            "batch_label": batch["batch_id"],
            "part_label": part_label,
            "sequence": op["seq"],
            "process_label": op["op_type_name"],
            "source": op["source"],
            "supplier": supplier,
            "piece_id": op["piece_id"],
            "quantity": quantity,
            "batch_quantity": batch_quantity,
            **_stored_date(due, batch["due_date"], gaps),
            "execution_at_generation": execution,
            "data_gaps": gaps,
            **process_type,
        }

    def _execution_at_generation(self, ref, gaps):
        """The execution row of ``ref`` with every projection field (``prepare_execution_projections`` admits a stored
        row's exact fields, acceptance builds it from the projection), its values checked against their domains; an
        operation without one at generation has none."""
        row = self.execution.get(ref)
        if row is None:
            gaps.append(gap("execution_at_generation", "source_missing"))
            return None
        values = {
            key: number(row[key], "execution_at_generation." + key, gaps, integer=True)
            for key in ("target_quantity", "known_completed_quantity", "remaining_quantity")
        }
        domains = {
            "execution_state": ("complete", "partial", "started", "unreported"),
            "data_quality": ("invalid", "incomplete", "complete"),
            "target_basis": ("piece", "batch"),
        }
        for key, allowed in domains.items():
            value = row[key]
            values[key] = value if type(value) is str and value in allowed else None
            if values[key] is None:
                gaps.append(gap("execution_at_generation." + key, "invalid_stored_value"))
        return values

    def operation_type_labels(self, type_id):
        """An archived operation's type as task views and adoption snapshots carry it (``operation_type_identity``)."""
        ref, label = operation_type_identity(self.entity_refs, self.tables["OpTypes"], type_id)
        return {"process_type_ref": ref, "process_type_label": label}


def _stored_date(due: DueDateRecord, value, gaps):
    """A batch head's parsed due date (``due``, from its stored ``value``) as labels carry it, with its gap."""
    due_date, _deadline, due_state, due_issue = due
    if due_issue is not None:
        if due_issue == "due_date_missing":
            code = "not_recorded"
        elif is_blob_metadata(value):
            code = "blob_metadata"
        else:
            code = "invalid_stored_value"
        gaps.append(gap("due_date", code))
    return {"due_date": due_date, "due_state": due_state, "due_issue": due_issue}
