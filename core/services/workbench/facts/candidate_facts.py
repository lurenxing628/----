"""Interpret acceptance-time facts only; current replacement entities are irrelevant."""

from collections import defaultdict
from datetime import datetime
from functools import cached_property
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

from core.models.target_quantity import target_quantity
from core.models.workbench_run_candidate import reference
from core.models.workbench_run_compute import CandidateRunInputError
from core.services.execution.projection import ordered_positive_segments

from .candidate_values import corrupt, gap, is_blob_metadata, number
from .delivery_projection import parse_stored_due_date
from .plan_closeout import is_valid_completed_execution
from .preflight_checks import ExternalContextVerdicts
from .production_capture import ArchivedTables, official_baseline_and_history, validate_production_archive
from .run_input_codec import PreparedExecutionArchive, prepare_execution_projections

OccupiedSegmentTuple = Tuple[datetime, datetime, Dict[str, str], Dict[str, str]]

# The key column each archived table besides ``BatchOperations`` is read by.
TABLE_KEYS = {"Batches": "batch_id", "Parts": "part_no", "Machines": "machine_id",
              "Operators": "operator_id", "Suppliers": "supplier_id", "OpTypes": "op_type_id"}


def index_rows(rows, key):
    return {row[key]: row for row in rows}


def batch_operation_rows(rows):
    return {row["id"]: row for row in rows}


def entity_ref_rows(rows):
    return {(row["kind"], row["entity_key"]): row["ref"] for row in rows}


def operation_ref_rows(rows):
    return {row["ref"]: int(row["source_key"]) for row in rows}


def operation_refs_by_id(operations):
    return {op_id: ref for ref, op_id in operations.items()}


def operation_type_identity(refs, op_types, type_id):
    """An operation type's permanent ref and name in one set of facts (``refs`` keyed ``("op_type", id)``, ``op_types``
    by id): every reader of an operation's type takes it from the operation through here. An operation without a type
    (``BatchOperations.op_type_id`` is nullable) has neither. Any other type is registered: ``OpTypes`` is archived
    whole with every active permanent ref, a type in use cannot be deleted and every type row keeps one active ref
    (``wb_ref_op_type_*``); a missing one is a corrupt archive."""
    if type_id is None:
        return None, None
    return refs[("op_type", type_id)], op_types[type_id]["name"]


# The archived table of each resource kind an operation or arrangement assigns.
RESOURCE_TABLES = {"machine": "Machines", "operator": "Operators", "supplier": "Suppliers"}


def admit_generation_facts(
    capture, *, admitted_execution: Optional[PreparedExecutionArchive] = None
) -> "GenerationFacts":
    """The one admission of a stored generation capture, at its storage boundary: the production archive
    (``validate_production_archive``) and the permanent refs its execution rows are keyed by, each belonging to an
    archived operation. An archive this process has just built is indexed as it is (``GenerationFacts``)."""
    try:
        validate_production_archive(capture["facts"])
    except ValueError:
        corrupt()
    facts = GenerationFacts(capture, admitted_execution=admitted_execution)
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
        self._tables = ArchivedTables(facts)
        self.tables = {
            "BatchOperations": batch_operation_rows(self.table("BatchOperations")),
            **{name: index_rows(self.table(name), key) for name, key in TABLE_KEYS.items()},
        }
        self.entity_refs = entity_ref_rows(self.table("WorkbenchEntityRefs"))
        self.operations = operation_ref_rows(self.table("WorkbenchPlanSourceRefs"))
        self._operation_labels = {}
        self._execution_occupied: Dict[str, Optional[Tuple[OccupiedSegmentTuple, ...]]] = {}

    def table(self, name):
        """An immutable saved table, decoded once for all consumers of this source."""
        return self._tables[name]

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

    @cached_property
    def operation_ids_by_batch(self) -> Dict[str, FrozenSet[int]]:
        grouped: Dict[str, List[int]] = defaultdict(list)
        for operation in self.tables["BatchOperations"].values():
            grouped[operation["batch_id"]].append(operation["id"])
        return {batch_id: frozenset(op_ids) for batch_id, op_ids in grouped.items()}

    @cached_property
    def batch_ids_by_ref(self):
        return {ref: key for (kind, key), ref in self.entity_refs.items() if kind == "batch"}

    @cached_property
    def operation_refs(self):
        return operation_refs_by_id(self.operations)

    @cached_property
    def external_contexts(self):
        """The archived ``BatchExternalContexts`` by operation id, indexed once for this source's closeout judgement
        and original external relations."""
        return {row["operation_id"]: row for row in self.table("BatchExternalContexts")}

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

    def actual_resource(self, kind: str, ref: str) -> Dict[str, str]:
        """A completed internal report's archived machine or operator; its ref is the archive's (``resources_by_ref``)."""
        found = self.resources_by_ref.get((kind, ref))
        if found is None:
            corrupt()
        return found

    def execution_occupied_tuples(self, operation_ref: str) -> Optional[Tuple[OccupiedSegmentTuple, ...]]:
        """Occupied ``(start, end, machine, operator)`` tuples of an archived operation's valid completed execution
        record, parsed and cached once per ``operation_ref`` on this capture."""
        if operation_ref not in self._execution_occupied:
            record = self.execution.get(operation_ref)
            if record is None or not is_valid_completed_execution(record):
                self._execution_occupied[operation_ref] = None
            else:
                segs = ordered_positive_segments(
                    (
                        datetime.fromisoformat(report["actual_start"]),
                        datetime.fromisoformat(report["actual_end"]),
                        report,
                    )
                    for report in record["reports"]
                )
                self._execution_occupied[operation_ref] = tuple(
                    (
                        seg_start,
                        seg_end,
                        self.actual_resource("machine", report["actual_machine_ref"]),
                        self.actual_resource("operator", report["actual_operator_ref"]),
                    )
                    for seg_start, seg_end, report in segs
                )
        return self._execution_occupied[operation_ref]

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

    def batch_id(self, ref):
        """The archived batch a permanent batch ref names."""
        key = self.batch_ids_by_ref.get(ref)
        if key is None:
            corrupt()
        return key

    def operation_batch_ref(self, ref):
        return self.entity_ref("batch", self.operation(ref)["batch_id"])

    def base_operation_labels(self, ref, op):
        """This archived operation's labels, built once per capture."""
        if ref not in self._operation_labels:
            self._operation_labels[ref] = self._operation_labels_from(ref, op)
        return self._operation_labels[ref]

    def _operation_labels_from(self, ref, op):
        gaps = []
        batch = self.related("Batches", op["batch_id"])
        part = self.related("Parts", batch["part_no"])
        piece_id = op["piece_id"]
        basis, _ = target_quantity(piece_id, batch["quantity"])
        execution = self._execution_at_generation(ref, gaps)
        quantity = execution["target_quantity"] if execution is not None else None
        if execution is None or execution["target_basis"] != basis:
            quantity = None
            gaps.append(gap("quantity", "source_missing"))
        result = {"operation_ref": ref, "batch_ref": self.entity_ref("batch", op["batch_id"]),
                  "batch_label": batch["batch_id"],
                  "part_label": part["part_name"],
                  "sequence": op["seq"],
                  "process_label": op["op_type_name"],
                  "piece_id": piece_id, "quantity": quantity,
                  "batch_quantity": batch["quantity"],
                  **_stored_date(batch["due_date"], "due_date", gaps),
                  "execution_at_generation": execution, "data_gaps": gaps}
        result.update(self.operation_type_labels(op["op_type_id"]))
        return result

    def _execution_at_generation(self, ref, gaps):
        row = self.execution.get(ref)
        if row is None:
            gaps.append(gap("execution_at_generation", "source_missing"))
            return None
        values = {key: number(row.get(key), "execution_at_generation." + key, gaps, integer=True)
                  for key in ("target_quantity", "known_completed_quantity", "remaining_quantity")}
        domains = {"execution_state": ("complete", "partial", "started", "unreported"),
                   "data_quality": ("invalid", "incomplete", "complete"), "target_basis": ("piece", "batch")}
        for key, allowed in domains.items():
            value = row.get(key)
            values[key] = value if type(value) is str and value in allowed else None
            if values[key] is None:
                gaps.append(gap("execution_at_generation." + key, "invalid_stored_value"))
        return values

    def operation_type_labels(self, type_id):
        """An archived operation's type as task views and adoption snapshots carry it (``operation_type_identity``)."""
        ref, label = operation_type_identity(self.entity_refs, self.tables["OpTypes"], type_id)
        return {"process_type_ref": ref, "process_type_label": label}


def _stored_date(value, field, gaps):
    due_date, _deadline, due_state, due_issue = parse_stored_due_date(value)
    if due_issue is not None:
        if due_issue == "due_date_missing":
            code = "not_recorded"
        elif is_blob_metadata(value):
            code = "blob_metadata"
        else:
            code = "invalid_stored_value"
        gaps.append(gap(field, code))
    return {"due_date": due_date, "due_state": due_state, "due_issue": due_issue}
