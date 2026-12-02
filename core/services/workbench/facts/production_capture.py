"""One transaction owns lossless production originals and their business views.

A saved production facts archive has one shape: ``{"columns", "tables", "revisions"}``. ``tables`` holds
exactly ``SCOPED_ARCHIVE_TABLES``, each row a list in the order of that table's ``columns``, which are the
table's current declared columns (one Schema version; an older database is refused, never migrated).
``revisions`` are the source revisions it was captured under.
"""

from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Tuple

from core.infrastructure.schema_declaration import declared_tables
from core.models.calendar_periods import PeriodFacts
from core.models.content import read_stored_json
from core.services.scheduler.resource_pool_builder import RESOURCE_FACT_TABLES, CapturedResourceFacts
from core.services.workbench.facts.source_revisions import PREFLIGHT_SOURCE_KEYS, read_source_revisions
from core.shared.strict_parse import is_exact_positive_int
from data.repositories.workbench_preflight_facts_repo import (
    WorkbenchActiveScopeRepository,
    WorkbenchPreflightFactsRepository,
    batch_scope,
)

SCOPED_ARCHIVE_FULL_TABLES = (
    "SchemaVersion",
    "ScheduleConfig",
    "Machines",
    "MachineOpTypes",
    "MachineDowntimes",
    "Operators",
    "OperatorSkill",
    "OperatorMachine",
    "WorkbenchOperatorProfiles",
    "Suppliers",
    "WorkbenchSupplierOpTypes",
    "WorkbenchSupplierProfiles",
    "OpTypes",
    "WorkbenchOpTypePolicies",
    "WorkbenchMachineGroups",
    "WorkbenchMachineGroupMembers",
    "WorkCalendar",
    "OperatorCalendar",
    "WorkbenchShiftProfiles",
    "WorkbenchShiftPatternDays",
    "WorkbenchCalendarDefaults",
)

SCOPED_ARCHIVE_TABLES = frozenset(
    SCOPED_ARCHIVE_FULL_TABLES
    + (
        "WorkbenchEntityRefs",
        "Batches",
        "Parts",
        "BatchOperations",
        "WorkbenchPlanSourceRefs",
        "BatchMaterials",
        "BatchMaterialStages",
        "BatchMaterialArrivals",
        "BatchExternalContexts",
        "ScheduleHistory",
        "Schedule",
    )
)

CORRUPT_ARCHIVE = "Corrupt production facts archive"


@dataclass(frozen=True)
class CaptureScope:
    """一份捕获的活跃闭包：要读的正式版本（升序，含最新正式版本）与它们、所选范围涉及的批次。"""
    versions: Tuple[int, ...]
    batch_ids: FrozenSet[str]


def resolve_active_scope(
    conn,
    *,
    batch_refs: Iterable[str] = (),
    extra_batch_ids: Iterable[str] = (),
    extra_versions: Iterable[int] = (),
) -> CaptureScope:
    """在调用方的读快照里点查活跃闭包：最新正式版本并上 ``extra_versions``；``batch_refs`` 的有效批次、这些版本
    排到的工序所在批次与 ``extra_batch_ids``。"""
    return scope_at_version(conn, WorkbenchActiveScopeRepository(conn).latest_version(), batch_refs=batch_refs,
                            extra_batch_ids=extra_batch_ids, extra_versions=extra_versions)


def scope_at_version(
    conn,
    latest_version: Optional[int],
    *,
    batch_refs: Iterable[str] = (),
    extra_batch_ids: Iterable[str] = (),
    extra_versions: Iterable[int] = (),
) -> CaptureScope:
    """``resolve_active_scope`` for a caller that already read the newest official version (``None`` when none was
    adopted) in this same read snapshot."""
    versions = tuple(sorted({*extra_versions, *(() if latest_version is None else (latest_version,))}))
    batch_ids = WorkbenchActiveScopeRepository(conn).batch_ids(batch_refs=batch_refs, versions=versions)
    return CaptureScope(versions, batch_ids | frozenset(extra_batch_ids))


def _valid_revisions(revisions):
    return (type(revisions) is dict and bool(revisions)
            and all(type(key) is str and key and is_exact_positive_int(value) for key, value in revisions.items()))


def validate_production_archive(archived):
    """Admit a saved production facts archive's top-level structure, declared columns, row widths and revisions."""
    if (type(archived) is not dict or archived.keys() != {"columns", "tables", "revisions"}
            or not _valid_revisions(archived["revisions"])):
        raise ValueError(CORRUPT_ARCHIVE)
    columns, tables = archived["columns"], archived["tables"]
    if type(columns) is not dict or type(tables) is not dict or columns.keys() != SCOPED_ARCHIVE_TABLES \
            or tables.keys() != SCOPED_ARCHIVE_TABLES:
        raise ValueError(CORRUPT_ARCHIVE)
    declared = declared_tables()
    for name, rows in tables.items():
        names = columns[name]
        if (type(names) is not list or tuple(names) != declared[name].columns or type(rows) is not list
                or any(type(row) is not list or len(row) != len(names) for row in rows)):
            raise ValueError(CORRUPT_ARCHIVE)


def _named_rows(columns, rows) -> List[Dict[str, Any]]:
    return [dict(zip(columns, row)) for row in rows]


def table_rows(archive, name) -> List[Dict[str, Any]]:
    """One table of an admitted archive (or of its saved calendar part), each row named by its columns."""
    return _named_rows(archive["columns"][name], archive["tables"][name])


def official_baseline_and_history(source) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """The newest official plan in ``source`` paired with its ``ScheduleHistory`` row (or ``None`` when none was
    adopted)."""
    histories = source.table("ScheduleHistory")
    if not histories:
        return {"plan_ref": None, "version": None, "rows": [], "frozen_segments": {}}, None
    latest = max(histories, key=lambda row: row["version"])
    version = latest["version"]
    rows = sorted((row for row in source.table("Schedule") if row["version"] == version), key=lambda row: row["id"])
    has_frozen_seeds = any(
        row["source"] == "internal" and row["basis_kind"] == "execution_seed" and not row["is_point_event"]
        for row in rows
    )
    frozen_segments: Dict[str, List[Dict[str, Any]]] = {}
    if has_frozen_seeds:
        graph = read_stored_json(latest["gantt_graph_json"], dict)
        frozen_segments = {
            node["operation_ref"]: node["segments"]
            for node in graph["nodes"]
            if "segments" in node and node["segments"]
        }
    return (
        {
            "plan_ref": latest["plan_ref"],
            "version": version,
            "rows": rows,
            "frozen_segments": frozen_segments,
        },
        latest,
    )


def official_baseline(source) -> Dict[str, Any]:
    """The newest official plan in ``source``: its plan ref, version, Schedule rows by id and frozen execution-seed
    segments (from ``ScheduleHistory.gantt_graph_json``), or no version when none was adopted.

    ``source`` reads tables by name: this transaction's ``ProductionFactsCapture``, or an admitted run archive
    (``candidate_facts.GenerationFacts``). A run archive keeps that version's ScheduleHistory row and every Schedule
    row of it (``ProductionFactsCapture.scoped_archive``), so both read the same plan.
    """
    return official_baseline_and_history(source)[0]


class ArchivedTables:
    """An admitted archive's tables read by name, each decoded once; it reads like ``trial.facts.LiveTables``."""

    def __init__(self, archive):
        self._archive, self._tables = archive, {}

    def __getitem__(self, name):
        if name not in self._tables:
            self._tables[name] = table_rows(self._archive, name)
        return self._tables[name]


def _apply_sqlite_codec(convert, value):
    if value is None or value == "" or value == b"":
        return None
    if isinstance(value, str):
        return convert(value.encode("utf-8"))
    if isinstance(value, bytes):
        return convert(value)
    return value


class ProductionFactsCapture:
    """Lazily capture each raw table once, within the caller's current transaction."""

    def __init__(self, conn):
        self.conn = conn
        self.runtime_resources = None
        self.period_facts: Dict[str, PeriodFacts] = {}
        self.repo = WorkbenchPreflightFactsRepository(conn)
        self.tables, self._raw_tables, self._indexes = {}, {}, {}
        self._business_tables = {}
        self._resource_facts = None
        self._latest_plans = {}
        self._revisions = None
        # 绑定前首次读的随历史增长的表整表读取；绑定后只读这份闭包。
        self.scope: Optional[CaptureScope] = None

    @classmethod
    def under_revisions(cls, conn, revisions):
        """A capture whose source revisions the caller already read in this transaction: ``revisions`` cover at least
        ``PREFLIGHT_SOURCE_KEYS`` and the capture keeps exactly those keys, the key set an admitted archive records
        (``matches_admitted``)."""
        capture = cls(conn)
        capture._revisions = {key: revisions[key] for key in PREFLIGHT_SOURCE_KEYS}
        return capture

    @property
    def revisions(self):
        if self._revisions is None:
            self._revisions = read_source_revisions(self.conn, PREFLIGHT_SOURCE_KEYS)
        return self._revisions

    def bind_scope(self, scope: CaptureScope) -> None:
        """之后首次读的随历史增长的表只读 ``scope`` 的闭包；在读这些表之前绑定。"""
        self.scope = scope
        self.repo.bind_scope(scope.versions, scope.batch_ids)

    def revisions_record(self) -> Dict[str, Any]:
        return {"revisions": self.revisions}

    def matches_admitted(self, archived):
        """Production unchanged since an admitted archive's capture."""
        return archived["revisions"] == self.revisions

    def matches_recorded(self, recorded):
        """Production unchanged since a stored ``revisions_record()``, admitted here at its storage boundary."""
        if type(recorded) is not dict or recorded.keys() != {"revisions"} or not _valid_revisions(recorded["revisions"]):
            raise ValueError(CORRUPT_ARCHIVE)
        return recorded["revisions"] == self.revisions

    def prefill_from_admitted(self, archived) -> bool:
        """While production still matches an admitted archive, fill each unread whole table from it.

        Only ``SCOPED_ARCHIVE_FULL_TABLES`` are archived whole; tables this capture already read keep what it read.
        Returns whether production still matches ``archived``'s revisions.
        """
        if not self.matches_admitted(archived):
            return False
        for name in SCOPED_ARCHIVE_FULL_TABLES:
            if name not in self.tables:
                self._raw_tables[name] = archived["tables"][name]
                self.tables[name] = table_rows(archived, name)
        return True

    def _raw_table(self, name):
        self.table(name)
        return self._raw_tables[name]

    def table(self, name):
        if name not in self.tables:
            columns, rows = self.repo.capture_table(name)
            self._raw_tables[name] = rows
            self.tables[name] = _named_rows(columns, rows)
        return self.tables[name]

    def business_table(self, name):
        """Apply the original registered SQLite codecs once, preserving the raw archive."""
        if name not in self._business_tables:
            originals = self.table(name)
            codecs = self.repo.table_converters(name)
            self._business_tables[name] = originals if not codecs else [
                {
                    **row,
                    **{
                        column: _apply_sqlite_codec(convert, row[column])
                        for column, convert in codecs.items()
                    },
                }
                for row in originals
            ]
        return self._business_tables[name]

    def resource_facts(self) -> CapturedResourceFacts:
        if self._resource_facts is None:
            self._resource_facts = CapturedResourceFacts(
                {name: self.business_table(name) for name in RESOURCE_FACT_TABLES}
            )
        return self._resource_facts

    def index(self, name, key):
        identity = name, key
        if identity not in self._indexes:
            self._indexes[identity] = {row[key]: row for row in self.table(name)}
        return self._indexes[identity]

    def latest_plan_rows(self, version):
        """The rows of official plan ``version`` itself, by operation (a version schedules an operation at most once).

        Only that version counts as the official scope: a batch closed out and left out of a later version stays out
        of every later scope. Version 0 (no official plan) has none."""
        if version not in self._latest_plans:
            operations = self.index("BatchOperations", "id")
            rows = {}
            for row in self.business_table("Schedule"):
                if row["version"] == version:
                    # Schedule.op_id references BatchOperations(id) ON DELETE CASCADE.
                    operation = operations[row["op_id"]]
                    rows[row["op_id"]] = {**row, "schedule_id": row["id"],
                                          "batch_id": operation["batch_id"], "source": operation["source"]}
            self._latest_plans[version] = {op_id: rows[op_id] for op_id in sorted(rows)}
        return self._latest_plans[version]

    def scoped_archive(
        self,
        batch_refs: Iterable[str],
        *,
        baseline_version: Optional[int] = None,
        extra_batch_ids: Iterable[str] = (),
        busy_operation_refs: Iterable[str] = (),
    ) -> Dict[str, Any]:
        """A run archive: the whole ``SCOPED_ARCHIVE_FULL_TABLES``; of the growing tables, the batches selected by
        ``batch_refs``, ``extra_batch_ids``, the busy operations' batches and those of ``baseline_version``'s own rows,
        with their parts, operations, refs, materials and frozen external contexts, and that version's plan rows.

        The capture is bound (``bind_scope``) to a closure holding ``baseline_version``. A busy operation outside that
        closure (its finish reaching past the run start) has its batch looked up by primary key; the archive's batch
        slices are then read in this same read transaction instead of from the capture, in the same rowid order."""
        bound = self.scope
        if bound is None:
            raise RuntimeError("A run archive is captured under a bound closure (bind_scope)")
        selected_batch_refs, busy_op_refs = set(batch_refs), set(busy_operation_refs)
        target_batch_ids = {row["entity_key"] for row in self.table("WorkbenchEntityRefs")
                            if row["kind"] == "batch" and row["ref"] in selected_batch_refs}
        target_batch_ids.update(extra_batch_ids)
        if busy_op_refs:
            ops_by_id = self.index("BatchOperations", "id")
            busy = {row["ref"]: ops_by_id[int(row["source_key"])]["batch_id"]
                    for row in self.table("WorkbenchPlanSourceRefs") if row["ref"] in busy_op_refs}
            target_batch_ids.update(busy.values())
            if busy.keys() != busy_op_refs:
                target_batch_ids.update(self.repo.operation_batch_ids(busy_op_refs - busy.keys()))
        if baseline_version is not None:
            # 正式范围只认基线版本自身的行（latest_plan_rows）；它所涉批次的全部工序随归档保留。
            target_batch_ids.update(row["batch_id"] for row in self.latest_plan_rows(baseline_version).values())
        # 绑定的捕获读过闭包里的全部批次，其中已删除的批次在哪张表里都没有行。
        if target_batch_ids <= bound.batch_ids:
            source = self.table
        else:
            scope = batch_scope(target_batch_ids)

            def source(name):
                return _named_rows(*self.repo.capture_batches(name, scope))

        kept_batches = [row for row in source("Batches") if row["batch_id"] in target_batch_ids]
        target_part_nos = {row["part_no"] for row in kept_batches}
        kept_ops = [row for row in source("BatchOperations") if row["batch_id"] in target_batch_ids]
        target_op_ids = {row["id"] for row in kept_ops}
        kept_materials = [row for row in source("BatchMaterials") if row["batch_id"] in target_batch_ids]
        target_req_ids = {row["id"] for row in kept_materials}
        scoped = {
            "WorkbenchEntityRefs": [row for row in source("WorkbenchEntityRefs") if (
                row["kind"] != "batch" or row["ref"] in selected_batch_refs or row["entity_key"] in target_batch_ids)],
            "Batches": kept_batches,
            "Parts": [row for row in source("Parts") if row["part_no"] in target_part_nos],
            "BatchOperations": kept_ops,
            "WorkbenchPlanSourceRefs": [row for row in source("WorkbenchPlanSourceRefs")
                                        if int(row["source_key"]) in target_op_ids or row["ref"] in busy_op_refs],
            "BatchMaterials": kept_materials,
            **{name: [row for row in source(name) if row["requirement_id"] in target_req_ids]
               for name in ("BatchMaterialStages", "BatchMaterialArrivals")},
            "BatchExternalContexts": [row for row in source("BatchExternalContexts")
                                      if row["operation_id"] in target_op_ids],
            # Without a baseline Schedule and ScheduleHistory stay unread; their (empty) tables keep the declared columns.
            **{name: [row for row in self.table(name) if row["version"] == baseline_version]
               if baseline_version is not None else [] for name in ("ScheduleHistory", "Schedule")},
        }
        declared = declared_tables()
        tables: Dict[str, List[Any]] = {}
        for name in sorted(SCOPED_ARCHIVE_TABLES):
            if name in scoped:
                columns = declared[name].columns
                tables[name] = [[row[column] for column in columns] for row in scoped[name]]
            else:
                tables[name] = self._raw_table(name)

        return {
            "columns": {name: list(declared[name].columns) for name in tables},
            "tables": tables,
            "revisions": self.revisions,
        }
