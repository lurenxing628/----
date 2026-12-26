"""Saved condition facts with separate trial work and environment provenance."""

from datetime import datetime
from functools import cached_property
from typing import (
    AbstractSet,
    Any,
    Dict,
    FrozenSet,
    Iterator,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from core.models.resource_identity import resource_display_label
from core.models.schedule_arrangement import is_point_work
from core.models.workbench_changeover import ChangeoverPhysicalKey, segment_key
from core.models.workbench_preflight import AdmittedRunInput
from core.services.execution.projection import execution_report_timeline
from core.services.workbench.facts.archived_calendar import CALENDAR_TABLES, ArchivedCalendar
from core.services.workbench.facts.decision_metrics import admission_operation_refs
from core.services.workbench.facts.preparation_projection import (
    build_external_group_labels,
    resolve_external_group_label,
)
from core.services.workbench.facts.production_capture import FactsCaptureBase
from core.services.workbench.facts.run_input_codec import restore_execution_projection
from core.services.workbench.facts.trial_origin import TrialSource
from core.services.workbench.facts.trial_source_candidate import CandidateTrialSource

from .packets import EmptyComparisonPacket, RunPacket, TrialPacket

_RESOURCE_DISPLAY_SPECS = {
    "part": ("Parts", "part_no", "part_name"),
    "op_type": ("OpTypes", "op_type_id", "name"),
    "machine": ("Machines", "machine_id", "name"),
    "operator": ("Operators", "operator_id", "name"),
    "supplier": ("Suppliers", "supplier_id", "name"),
}
_FIELD_RESOURCE_KINDS = {
    ("batch", "part_no"): "part",
    ("requirements", "op_type_id"): "op_type",
    ("requirements", "machine_id"): "machine",
    ("requirements", "operator_id"): "operator",
    ("requirements", "supplier_id"): "supplier",
    ("materials_outsource", "supplier_id"): "supplier",
    ("resource_qualifications", "work_type_ref"): "op_type",
    ("execution_baseline", "actual_machine_ref"): "machine",
    ("execution_baseline", "actual_operator_ref"): "operator",
}


def _table_paths(rows, key, prefix):
    return {row[key]: f"{prefix}[{index}]" for index, row in enumerate(rows)}


def _join_path(prefix, path):
    return prefix + (("" if path.startswith("[") else ".") + path if path else "")


class OutsideReport(NamedTuple):
    """One report of an operation outside the source's work as one actual fact (``ConditionSource.outside_reports``):
    its compared fields and their saved paths, the end of what it occupies (None while open) and the physical key of
    its positive occupied segment, the one an actual changeover scan consults (None for an open or zero-length report,
    which holds no machine time)."""

    operation_ref: str
    report_ref: str
    values: Dict[str, Any]
    paths: Dict[str, str]
    end: Optional[datetime]
    key: Optional[ChangeoverPhysicalKey]


def _occupancy(
    ref, parsed, segment, *, open_ref, point
) -> Optional[Tuple[Optional[datetime], Optional[ChangeoverPhysicalKey]]]:
    """One parsed report's occupied end and physical key (``OutsideReport``): its positive occupied ``segment``'s, or
    for the open report while not paused (``open_ref``) and each other closed one, its own end without a key; None for
    a ``point`` operation's zero-hour completion, which is no actual fact."""
    if segment is not None:
        return segment.end, segment_key(segment.actual_machine_ref, ref, segment.start, segment.end)
    report = parsed.report
    if (
        report.report_ref == open_ref
        or parsed.end is not None
        and not (point and parsed.is_point and report.effective_processing_hours == 0)
    ):
        return parsed.end, None
    return None


def _outside_reports(
    ref: str, row: Mapping[str, Any], operation: Mapping[str, Any], path: str
) -> Iterator[OutsideReport]:
    """``ref``'s report facts from its one report timeline: each positive occupied segment (a closed report, or the
    paused open one truncated at its pause, its end then the pause's), the open report while not paused, and each
    other closed report (zero-length, or without a recorded start) but a point operation's zero-hour completion."""
    timeline = execution_report_timeline(restore_execution_projection(row))
    history = {segment.report_ref: segment for segment in timeline.history_segments}
    open_ref = (
        timeline.open_segment.report.report_ref
        if timeline.open_segment is not None and timeline.paused_at is None
        else None
    )
    point = is_point_work(operation["source"], operation["setup_us"], operation["unit_us"], row["target_quantity"])
    positions = {report["report_ref"]: index for index, report in enumerate(row["reports"])}
    for parsed in timeline.segments:
        report_ref = parsed.report.report_ref
        segment = history.get(report_ref)
        occupancy = _occupancy(ref, parsed, segment, open_ref=open_ref, point=point)
        if occupancy is None:
            continue
        end, key = occupancy
        index = positions[report_ref]
        report, report_path = row["reports"][index], path + ".reports[" + str(index) + "]"
        values = {
            field: report[field]
            for field in ("actual_start", "actual_end", "actual_machine_ref", "actual_operator_ref")
        }
        paths = {field: report_path + "." + field for field in values}
        if segment is not None and report["actual_end"] is None:
            values["actual_end"], paths["actual_end"] = row["open_pause"]["paused_at"], path + ".open_pause.paused_at"
        yield OutsideReport(ref, report_ref, values, paths, end, key)


def _protects(report: OutsideReport, resource_refs: AbstractSet[str], since: datetime) -> bool:
    """Whether ``report`` holds a selected resource past ``since``, the source's run start: still open, or ending
    after it."""
    values = report.values
    return (values["actual_machine_ref"] in resource_refs or values["actual_operator_ref"] in resource_refs) and (
        report.end is None or report.end > since
    )


def outside_execution_facts(
    source: "ConditionSource",
    resource_refs: AbstractSet[str],
    *,
    consulted_actual_keys: AbstractSet[ChangeoverPhysicalKey],
) -> Iterator[OutsideReport]:
    """The outside report facts one side compares, each report once: the protecting ones (``_protects``: an open
    report not paused and a zero-length one included) and the positive segments the comparison's actual changeover
    scans of the compared window consulted (both sides' ``ChangeoverScan.consulted_keys``), wherever they end."""
    since = source.input.dates.start
    return (
        report
        for report in source.outside_reports
        if report.key in consulted_actual_keys or _protects(report, resource_refs, since)
    )


def outside_consulted_keys(
    source: "ConditionSource", consulted_keys: FrozenSet[ChangeoverPhysicalKey]
) -> FrozenSet[ChangeoverPhysicalKey]:
    """The part of ``consulted_keys`` ``outside_execution_facts`` reads from ``source``, all its outside facts depend
    on: the keys of its outside positive segments; none on an empty side, which saved no archive."""
    if not source.available:
        return frozenset()
    return consulted_keys.intersection(report.key for report in source.outside_reports)


def window_dependent_outside(source: "ConditionSource", resource_refs: AbstractSet[str]) -> bool:
    """Whether a changeover scan can add outside facts to the protecting ones: some outside positive segment protects
    nothing, and only a scan of the compared window says whether it is consulted."""
    since = source.input.dates.start
    return any(
        report.key is not None and not _protects(report, resource_refs, since) for report in source.outside_reports
    )


class ConditionSource:
    """Normalize one verified packet without reading current production facts.

    ``operations`` and ``batches`` are permanent-reference indexes of the source's work: a run's archived operations
    and batches, a trial's source members (its draft rows and unarranged members) and their batches. A batch deleted
    and rebuilt under the same number is another batch, so work is matched to its batch by ref, never by batch number.
    ``scope_batch_refs`` and ``scope_operation_refs`` are the work this source answers for: a run's admitted batches
    and their operations (``admission_operation_refs``), a trial's work (``TrialOrigin.work_batch_refs`` /
    ``work_refs``: members that left it when its draft was created are read-only background). Every scope batch is
    one of ``batches``: a run's admitted batch kept its active ref and row in the archive, and a trial's work batch has
    at least one member, a draft row or an unarranged one. ``source`` locates an original ``operations.<ref>`` or
    ``batches.<ref>`` path only for these indexed refs.
    ``execution_operations`` are the operations whose execution the source saved, by ref: for a trial also the ones
    its admission read live beyond its members (outside the trial, read only for their actual occupancy). ``execution``
    is the saved operation-reference index; empty collections retain real zero.
    ``operation_refs_by_id`` gives every operation of the environment tables its permanent ref by that table's id: a
    run's archived identities, a trial admission's (``TrialOrigin.admission_refs_by_op_id``). A material stage keeps its
    operation's identity through it whether or not the operation is in scope.
    Trial environment tables always belong to the draft admission. Its business work stays
    in ``rows.original`` or the source capture for saved unplanned operations. The empty
    comparison side keeps only its issue; every field it reports has the empty side's location.
    """

    def __init__(self, packet: Union[EmptyComparisonPacket, RunPacket, TrialPacket]):
        self.kind, self.ref = packet.kind, packet.ref
        self.issue = packet.source_issue if isinstance(packet, EmptyComparisonPacket) else None
        self.available = self.issue is None
        # Every available source records its input, execution and baseline. The input is the one its read boundary
        # admitted: a run's ``AdmittedRunInput``, a trial's source (an official plan records only its material policy).
        self.input: Union[AdmittedRunInput, TrialSource]
        self.execution: Dict[str, Any]
        self.baseline: Dict[str, Any]
        self.saved: Dict[str, Any]  # trial sources only: the saved draft or scenario snapshot
        self.operation_refs_by_id: Dict[int, str]
        self.artifact = self.raw_tasks = self.trial_rows = None
        self.origin = self.trial_contexts = None
        self.operations, self.batches, self.entity_refs = {}, {}, {}
        self.execution_operations: Dict[str, Dict[str, Any]] = self.operations
        self.scope_batch_refs: Sequence[str] = ()
        self.scope_operation_refs: FrozenSet[str] = frozenset()
        self.original_entity_refs = {}
        self._operation_paths: Dict[str, Tuple[str, Optional[str], str]] = {}
        self._batch_paths: Dict[str, Tuple[str, Optional[str], str]] = {}
        self._origins: Dict[str, Tuple[str, Optional[str], str]] = {}
        # Every available source binds, once, the archived captures its tables and display indexes read from:
        # its environment capture, and the capture its original work relations were saved in (the same one except
        # for a trial based on a run candidate).
        self._environment_capture: FactsCaptureBase
        self._original_capture: FactsCaptureBase
        self._archived_schedule_config: Mapping[str, str] = {}
        self._source_cache = {}
        if isinstance(packet, RunPacket):
            self._run(packet)
        elif isinstance(packet, TrialPacket):
            self._trial(packet)

    def _run(self, packet: RunPacket):
        facts, capture = packet.facts, packet.capture
        candidate = packet.candidate
        self._origins = {
            "environment": ("run", self.ref, "capture.facts"),
            "original": ("run", self.ref, "capture.facts"),
            "input": ("run", self.ref, "capture.input"),
            "execution": ("run", self.ref, "capture.execution"),
            "tasks": ("run", self.ref, "raw_tasks"),
        }
        self.input = capture["input"]
        self.execution, self.baseline = facts.execution, facts.baseline
        self.artifact = candidate["artifact"] if candidate is not None else None
        self.raw_tasks = packet.raw_tasks
        self.entity_refs = self.original_entity_refs = facts.entity_refs
        self.operation_refs_by_id = facts.operation_refs
        self._environment_capture = self._original_capture = facts.archived_capture
        self._archived_schedule_config = facts.archived_capture.archive["schedule_config"]
        self._work_indexes(
            facts.tables["BatchOperations"],
            facts.tables["Batches"],
            facts.operations,
            "capture.facts",
        )
        settings = self.input.settings
        self.scope_batch_refs = settings["batch_refs"]
        self.scope_operation_refs = frozenset(admission_operation_refs(facts, settings))

    def _work_indexes(self, operations, batches, operation_refs, prefix):
        op_paths = _table_paths(operations.values(), "id", prefix + ".tables.BatchOperations")
        batch_paths = _table_paths(batches.values(), "batch_id", prefix + ".tables.Batches")
        for ref, key in operation_refs.items():
            self.operations[ref] = operations[key]
            self._operation_paths[ref] = ("run", self.ref, op_paths[key])
        for (kind, key), ref in self.entity_refs.items():
            if kind == "batch":
                self.batches[ref] = batches[key]
                self._batch_paths[ref] = ("run", self.ref, batch_paths[key])

    def _trial(self, packet: TrialPacket):
        self.saved, self.trial_rows = packet.saved, packet.rows
        self._origins = {
            "environment": ("trial", self.ref, "head.admission.facts"),
            "execution": ("trial", self.ref, "head.admission.execution"),
            "tasks": ("trial", self.ref, "rows"),
            "saved": ("trial", self.ref, "saved"),
        }
        admission = packet.head["admission"]
        self.execution, self.baseline = admission["execution"], admission["baseline"]
        self._environment_capture = packet.origin.capture
        self._archived_schedule_config = admission["facts"].archive["schedule_config"]
        self.entity_refs = packet.origin.admission_entity_refs
        self.operation_refs_by_id = packet.origin.admission_refs_by_op_id
        for index, row in enumerate(self.trial_rows):
            original, ref = row["original"], row["operation_ref"]
            self.operations[ref] = original["operation"]
            self._operation_paths[ref] = ("trial", self.ref, f"rows[{index}].original.operation")
            batch_ref = original["batch_ref"]
            if batch_ref not in self.batches:
                self.batches[batch_ref] = original["batch"]
                self._batch_paths[batch_ref] = ("trial", self.ref, f"rows[{index}].original.batch")
        self._trial_unplanned(packet.origin)

    def _trial_unplanned(self, origin):
        source = origin.source
        self.input = source
        if isinstance(source, CandidateTrialSource):
            facts = source.facts
            op_rows = facts.tables["BatchOperations"].values()
            batch_rows = facts.tables["Batches"].values()
            entity_refs = facts.entity_refs
            origin_kind, origin_ref, prefix = "run", source.run_ref, "capture.facts"
            self._origins["input"] = ("run", source.run_ref, "capture.input")
            self._original_capture = facts.archived_capture
            located = {}
        else:
            op_rows, batch_rows = self.table("BatchOperations"), self.table("Batches")
            entity_refs = self.entity_refs
            origin_kind, origin_ref, prefix = "trial", self.ref, "head.admission.facts"
            self._origins["input"] = ("trial", self.ref, "head.admission.source.material_policy")
            self._original_capture = self._environment_capture
            # 正式计划来源里建稿前已删除或被替换的待料工序没有现场原样，工序与批次取来源记下的（retired_deferred）。
            located = {}
            for index, item in enumerate(source.document["retired_deferred"]):
                path = f"head.admission.source.retired_deferred[{index}]"
                located[item["operation_ref"]] = (
                    ("trial", self.ref, path + ".operation"),
                    ("trial", self.ref, path + ".batch"),
                )
        self.origin = origin
        self.scope_batch_refs = origin.work_batch_refs
        self.scope_operation_refs = origin.work_refs
        self.original_entity_refs = entity_refs
        self._origins["original"] = (origin_kind, origin_ref, prefix)
        self.trial_contexts = origin.contexts(self.trial_rows)
        # 其余未排成员的工序与批次按来源表里的行定位；只在有这样的成员时才给来源表建位置索引。
        live = {ref: member for ref, member in origin.unarranged.items() if ref not in located}
        if live:
            op_paths = _table_paths(op_rows, "id", prefix + ".tables.BatchOperations")
            batch_paths = _table_paths(batch_rows, "batch_id", prefix + ".tables.Batches")
            located.update(
                (
                    ref,
                    (
                        (origin_kind, origin_ref, op_paths[member["operation"]["id"]]),
                        (origin_kind, origin_ref, batch_paths[member["batch"]["batch_id"]]),
                    ),
                )
                for ref, member in live.items()
            )
        for ref, member in origin.unarranged.items():
            operation, batch_ref, batch = member["operation"], member["batch_ref"], member["batch"]
            op_path, batch_path = located[ref]
            self.operations[ref], self._operation_paths[ref] = operation, op_path
            if batch_ref not in self.batches:
                self.batches[batch_ref], self._batch_paths[batch_ref] = batch, batch_path
        # 建稿时现场读到的其余工序（之后同步替换进来源批次的新工序、在用底盘与范围外报工的工序）不是这次试调的工作，
        # 只供范围外实占读它的工艺。
        self.execution_operations = {
            **{ref: origin.admission_operations[op_id] for op_id, ref in origin.admission_refs_by_op_id.items()},
            **self.operations,
        }

    @cached_property
    def execution_paths(self) -> Dict[str, str]:
        """Each saved execution's path under the ``execution`` origin: a run's by position, a trial's by its ref."""
        if self.kind == "run":
            return {ref: "[" + str(index) + "]" for index, ref in enumerate(self.execution)}
        return {ref: ref for ref in self.execution}

    @cached_property
    def outside_reports(self) -> Tuple[OutsideReport, ...]:
        """The report facts of every reported internal operation whose execution this source saved outside its work
        (``_outside_reports``), located once per archive with their physical keys."""
        return tuple(
            report
            for ref, row in self.execution.items()
            if ref not in self.scope_operation_refs
            and row["reports"]
            and self.execution_operations[ref]["source"] != "external"
            for report in _outside_reports(ref, row, self.execution_operations[ref], self.execution_paths[ref])
        )

    @cached_property
    def calendar(self):
        return ArchivedCalendar({name: self.table(name) for name in CALENDAR_TABLES}, source_ref=self.ref)

    @cached_property
    def schedule_config(self) -> Dict[str, Tuple[str, str]]:
        """Frozen ``schedule_config`` entries indexed once by key to ``(value, archive_path)``."""
        return {key: (value, f"schedule_config.{key}") for key, value in self._archived_schedule_config.items()}

    @cached_property
    def batch_pinned(self) -> Dict[str, Tuple[bool, str]]:
        """Admitted ``Batches.pinned`` indexed by permanent batch ref with its ``tables.Batches[i].pinned`` path."""
        return {
            self.entity_refs[("batch", row["batch_id"])]: (bool(row["pinned"]), f"tables.Batches[{index}].pinned")
            for index, row in enumerate(self.table("Batches"))
        }

    @cached_property
    def baseline_rows_by_operation(self) -> Dict[str, Mapping[str, Any]]:
        """Saved baseline ``Schedule`` rows indexed by permanent operation ref for frozen resource labels."""
        return {row["operation_ref"]: row for row in self.baseline["rows"]}

    @cached_property
    def external_group_labels(self) -> Dict[Tuple[str, str, Optional[str]], str]:
        """Stable readable external-group labels built once from the original archive's external contexts."""
        ops_by_id = self._original_capture.index("BatchOperations", "id")
        entries = []
        for row in self.original_table("BatchExternalContexts"):
            group_ref = row["group_ref"]
            if group_ref is None:
                continue
            op = ops_by_id[row["operation_id"]]
            entries.append((op["batch_id"], group_ref, op["piece_id"], op["seq"]))
        return build_external_group_labels(entries)

    def _resource_display(self, kind: str, ref: str, *, origin: str) -> Optional[str]:
        capture = self._original_capture if origin == "original" else self._environment_capture
        code = capture.entity_keys_by_ref.get((kind, ref))
        if code is None:
            return None
        table_name, key_col, name_col = _RESOURCE_DISPLAY_SPECS[kind]
        row = capture.index(table_name, key_col).get(code)
        return resource_display_label(code, row[name_col]) if row is not None else code

    def display_value(
        self, *, category: str, entity: str, field: str, value: Any, origin: str, path: Optional[str]
    ) -> Optional[str]:
        """Materialize a human-readable label for a compared permanent ref or external group from this side's archive."""
        if not self.available or type(value) is not str:
            return None
        kind = _FIELD_RESOURCE_KINDS.get((category, field))
        if kind is not None:
            return self._resource_display(kind, value, origin=origin)
        if category == "execution_baseline" and field in ("machine_id", "operator_id") and entity.endswith(":formal:0"):
            row = self.baseline_rows_by_operation[entity[: -len(":formal:0")]]
            res_kind = "machine" if field == "machine_id" else "operator"
            return resource_display_label(row[res_kind + "_id"], row[res_kind + "_label"]) or None
        if category == "materials_outsource":
            if field == "group_ref":
                op = self.operations[entity]
                return resolve_external_group_label(
                    self.external_group_labels,
                    batch_id=op["batch_id"],
                    group_ref=value,
                    piece_id=op["piece_id"],
                )
            if field == "material_ref":
                return self._environment_capture.entity_keys_by_ref[("material", value)]
            if field == "use_operation_ref":
                op = self.operations[value]
                return f"{op['op_code']} · {op['op_type_name']}"
        if category == "resource_qualifications" and field == "resource_ref":
            res_kind = "machine" if path is not None and path.startswith("tables.Machines") else "operator"
            return self._resource_display(res_kind, value, origin=origin)
        return None

    def table(self, name):
        """One admitted archive table, decoded once."""
        return self._environment_capture.table(name)

    def original_table(self, name):
        """Read original work relations without replacing trial environment facts."""
        return self._original_capture.table(name)

    def source(self, path, origin="environment"):
        """Locate saved fields, including original work indexed by permanent ref."""
        if not self.available:
            return EmptyComparisonPacket.location()
        key = (path, origin)
        cached = self._source_cache.get(key)
        if cached is not None:
            return cached
        if path is None:
            kind, ref, saved_path = self.kind, self.ref, None
        elif origin == "original" and path.startswith(("operations.", "batches.")):
            entry_kind, entry_ref, *tail = path.split(".")
            kind, ref, saved_path = (self._operation_paths if entry_kind == "operations" else self._batch_paths)[
                entry_ref
            ]
            if tail:
                saved_path += "." + ".".join(tail)
        elif path.startswith(("capture.", "candidate.", "receipt.", "head.", "rows[", "saved.")):
            kind, ref, saved_path = self.kind, self.ref, path
        else:
            kind, ref, prefix = self._origins[origin]
            saved_path = _join_path(prefix, path)
        result = {"kind": kind, "ref": ref, "path": saved_path}
        self._source_cache[key] = result
        return result
