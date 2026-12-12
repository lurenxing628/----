"""One transaction owns lossless production originals and their business views.

A saved production facts archive has one shape: ``{"columns", "tables", "revisions"}``. ``tables`` holds
exactly ``SCOPED_ARCHIVE_TABLES``, each row a list in the order of that table's ``columns``, which are the
table's current declared columns (one Schema version; an older database is refused, never migrated).
``revisions`` are the source revisions it was captured under.
"""

from dataclasses import dataclass
from functools import cached_property
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Tuple

from core.infrastructure.schema_declaration import declared_capture_tables, declared_tables
from core.models.calendar_periods import PeriodFacts
from core.services.scheduler.resource_pool_builder import RESOURCE_FACT_TABLES, CapturedResourceFacts
from core.services.workbench.facts.history_documents import HistoryDocuments
from core.services.workbench.facts.source_revisions import PREFLIGHT_SOURCE_KEYS, read_source_revisions
from core.services.workbench.facts.version_archive import (
    NO_ACTIVE_CHASSIS,
    ActiveChassis,
    VersionArchive,
    active_chassis,
    entity_ref_rows,
    live_batch_ids_by_ref,
    live_version_batches,
    operation_ref_rows,
    operation_refs_by_id,
)
from core.shared.strict_parse import is_exact_positive_int
from data.repositories.workbench_preflight_facts_repo import (
    WorkbenchActiveScopeRepository,
    WorkbenchPreflightFactsRepository,
    capture_scope,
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
        "ScheduleVersionBatches",
        "ScheduleDeferredOperations",
        "ScheduleBatchWithdrawals",
    )
)
#: 运行归档的五张版本表：有基线时只装基线版本自身的行，没有基线时为空。
_VERSION_TABLES = (
    "ScheduleHistory", "Schedule", "ScheduleVersionBatches", "ScheduleDeferredOperations", "ScheduleBatchWithdrawals",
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
) -> CaptureScope:
    """在调用方的读快照里点查活跃闭包：最新正式版本；``batch_refs`` 的有效批次、这一版批次头里身份仍有效的批次
    （含整批待料、没有排程行的批次）与 ``extra_batch_ids``。"""
    return scope_at_version(conn, WorkbenchActiveScopeRepository(conn).latest_version(), batch_refs=batch_refs,
                            extra_batch_ids=extra_batch_ids)


def scope_at_version(
    conn,
    latest_version: Optional[int],
    *,
    batch_refs: Iterable[str] = (),
    extra_batch_ids: Iterable[str] = (),
    extra_versions: Iterable[int] = (),
) -> CaptureScope:
    """``resolve_active_scope`` for a caller that already read the newest official version (``None`` when none was
    adopted) in this same read snapshot, also reading ``extra_versions`` (the version a trial is based on) and
    the still-live batches of their batch heads."""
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
    adopted). The plan's rows are that version's own archive (``source.version_archive_scope``), its frozen
    execution-seed segments its gantt graph (``source.history_documents``): ``source`` builds each version's archive
    and decodes each history row once, so every reader of this plan in the same read source shares them. The plan is
    a plain comparable document (``content.same``), which a trial admission also saves."""
    histories = source.table("ScheduleHistory")
    if not histories:
        return {"plan_ref": None, "version": None, "rows": (), "frozen_segments": {}}, None
    latest = max(histories, key=lambda row: row["version"])
    rows = source.version_archive_scope(latest["version"]).rows
    frozen_segments: Dict[str, List[Dict[str, Any]]] = (
        source.history_documents(latest).frozen_segments if rows else {}
    )
    return (
        {"plan_ref": latest["plan_ref"], "version": latest["version"], "rows": rows, "frozen_segments": frozen_segments},
        latest,
    )


def official_baseline(source) -> Dict[str, Any]:
    """The newest official plan in ``source``: its plan ref, version, Schedule rows by id and frozen execution-seed
    segments (from ``ScheduleHistory.gantt_graph_json``), or no version when none was adopted. That version's batch
    heads and deferred operations are read through the same archive (``source.version_archive_scope``).

    ``source`` reads tables by name: this transaction's ``ProductionFactsCapture``, or an admitted run archive
    (``candidate_facts.GenerationFacts``). A run archive keeps that version's ScheduleHistory row and every Schedule
    row of it and of its version tables (``ProductionFactsCapture.scoped_archive``), so both read the same plan.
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


class FactsCaptureBase:
    """Shared read-source views over raw table rows: indexes, codecs, identities, version archives and active chassis."""

    def __init__(self):
        self.runtime_resources = None
        self.period_facts: Dict[str, PeriodFacts] = {}
        self.tables: Dict[str, List[Dict[str, Any]]] = {}
        self._indexes: Dict[Tuple[str, str], Dict[Any, Dict[str, Any]]] = {}
        self._business_tables: Dict[str, List[Dict[str, Any]]] = {}
        self._resource_facts: Optional[CapturedResourceFacts] = None
        self._version_archives: Dict[int, VersionArchive] = {}
        self._history_documents: Dict[int, HistoryDocuments] = {}
        self._chassis: Dict[int, ActiveChassis] = {}

    def _read_table(self, name: str) -> List[Dict[str, Any]]:
        raise NotImplementedError

    def table(self, name: str) -> List[Dict[str, Any]]:
        if name not in self.tables:
            self.tables[name] = self._read_table(name)
        return self.tables[name]

    def business_table(self, name: str) -> List[Dict[str, Any]]:
        """Apply the original registered SQLite codecs once, preserving the raw archive."""
        if name not in self._business_tables:
            originals = self.table(name)
            codecs = declared_capture_tables()[name].converters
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

    def index(self, name: str, key: str) -> Dict[Any, Dict[str, Any]]:
        identity = name, key
        if identity not in self._indexes:
            self._indexes[identity] = {row[key]: row for row in self.table(name)}
        return self._indexes[identity]

    @cached_property
    def entity_refs(self) -> Dict[Tuple[str, str], str]:
        """这份捕获的有效身份按 ``(kind, 业务键)``（``entity_ref_rows``）：身份的读者共用这一份索引。"""
        return entity_ref_rows(self.table("WorkbenchEntityRefs"))

    @cached_property
    def entity_keys_by_ref(self) -> Dict[Tuple[str, str], str]:
        """有效身份的反向索引：``(kind, 永久编号)`` → 业务键（``entity_refs`` 的唯一反查），身份的读者共用这一份。"""
        return {(kind, ref): key for (kind, key), ref in self.entity_refs.items()}

    @cached_property
    def batch_ids_by_ref(self) -> Dict[str, str]:
        """有效批次身份：永久编号 → 当前批次号（``live_batch_ids_by_ref``）。"""
        return live_batch_ids_by_ref(self.entity_refs)

    @cached_property
    def operation_ids_by_ref(self) -> Dict[str, int]:
        """有效工序身份：永久编号 → 当前工序主键（``operation_ref_rows``）。"""
        return operation_ref_rows(self.table("WorkbenchPlanSourceRefs"))

    @cached_property
    def operation_refs(self) -> Dict[int, str]:
        """有效工序身份的反向索引：当前工序主键 → 永久编号（``operation_refs_by_id``）。"""
        return operation_refs_by_id(self.operation_ids_by_ref)

    def version_archive_scope(self, version: int) -> VersionArchive:
        """正式版本 ``version`` 自有的归档（铁律①）：回看这一版只读它，不反查活表。"""
        if version not in self._version_archives:
            self._version_archives[version] = VersionArchive(version, source=self)
        return self._version_archives[version]

    def history_documents(self, history: Mapping[str, Any]) -> HistoryDocuments:
        """这份捕获读到的一行 ``ScheduleHistory`` 的文档，按版本只建一次：同一版的每份文档在这份捕获里只解码一次。"""
        version = history["version"]
        if version not in self._history_documents:
            self._history_documents[version] = HistoryDocuments(history)
        return self._history_documents[version]

    def active_chassis_scope(self, version: int) -> ActiveChassis:
        """最新正式版 ``version`` 的当前在用底盘（铁律②）；``version`` 为 0 表示还没有正式版（与排产侧
        ``prev_version`` 同一约定），底盘为空。

        只认这一版自身的批次头：在先前版本结案退出的批次不在其中，之后也不再回到底盘。"""
        if version == 0:
            return NO_ACTIVE_CHASSIS
        if version not in self._chassis:
            self._chassis[version] = active_chassis(
                self,
                self.version_archive_scope(version),
                batch_ids_by_ref=self.batch_ids_by_ref,
                operation_ids_by_ref=self.operation_ids_by_ref,
                operations=self.index("BatchOperations", "id"),
            )
        return self._chassis[version]


class ProductionFactsCapture(FactsCaptureBase):
    """Lazily capture each raw table once, within the caller's current transaction."""

    def __init__(self, conn):
        super().__init__()
        self.conn = conn
        self.repo = WorkbenchPreflightFactsRepository(conn)
        self._raw_tables: Dict[str, List[Any]] = {}
        self._revisions = None
        # 现场仍与之吻合的已准入归档：整表在首次读取时从它取（``use_admitted_tables``）。
        self._admitted: Optional[Mapping[str, Any]] = None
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

    def use_admitted_tables(self, archived) -> None:
        """While production still matches an admitted archive, read each whole table from it instead of the database,
        each on its first read like every other table, so a table no reader asks for is never materialized.

        Only ``SCOPED_ARCHIVE_FULL_TABLES`` are archived whole; tables this capture already read keep what it read.
        """
        if self.matches_admitted(archived):
            self._admitted = archived

    def _raw_table(self, name):
        self.table(name)
        return self._raw_tables[name]

    def _read_table(self, name: str) -> List[Dict[str, Any]]:
        if self._admitted is not None and name in SCOPED_ARCHIVE_FULL_TABLES:
            self._raw_tables[name] = self._admitted["tables"][name]
            return table_rows(self._admitted, name)
        columns, rows = self.repo.capture_table(name)
        self._raw_tables[name] = rows
        return _named_rows(columns, rows)

    def scoped_archive(
        self,
        batch_refs: Iterable[str],
        *,
        baseline_version: Optional[int],
        busy_operation_refs: Iterable[str],
        extra_batch_ids: Iterable[str] = (),
    ) -> Dict[str, Any]:
        """A run archive: the whole ``SCOPED_ARCHIVE_FULL_TABLES``; of the growing tables, the batches selected by
        ``batch_refs``, ``extra_batch_ids``, the busy operations' batches and the still-live batches of
        ``baseline_version``'s batch heads, with their parts, operations, refs, materials and frozen external contexts, and that
        version's ``ScheduleHistory`` row, its own archive (``version_archive_scope``: plan rows, batch heads and deferred
        operations) and its withdrawals, keeping the permanent refs they name even after the batch or operation was
        deleted. Without a baseline the five version tables are empty.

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
        if baseline_version is None:
            # 无基线时五张版本表不读，归档里是声明列的空表。
            archived_batch_refs: FrozenSet[str] = frozenset()
            archived_operation_refs: FrozenSet[str] = frozenset()
            version_tables: Dict[str, Iterable[Mapping[str, Any]]] = dict.fromkeys(_VERSION_TABLES, ())
        else:
            # 基线版本批次头里身份仍有效的批次（含登记撤出的）随归档保留全部工序，与归档保留的这版工序身份对得上；
            # 正式范围由归档按在用底盘另判。
            archive = self.version_archive_scope(baseline_version)
            archived_batch_refs = frozenset(row["batch_ref"] for row in archive.batches.values())
            target_batch_ids.update(live_version_batches(archive, self.batch_ids_by_ref).values())
            archived_operation_refs = frozenset(row["operation_ref"] for row in archive.rows).union(archive.deferred)
            # 这一版的排程行、批次头与待料工序就是它的版本归档（都是 rowid 序）；头行与撤出登记按版本切片。
            version_tables = {
                "ScheduleHistory": [row for row in self.table("ScheduleHistory") if row["version"] == baseline_version],
                "Schedule": archive.rows,
                "ScheduleVersionBatches": archive.batches.values(),
                "ScheduleDeferredOperations": archive.deferred.values(),
                "ScheduleBatchWithdrawals": [row for row in self.table("ScheduleBatchWithdrawals")
                                             if row["version"] == baseline_version],
            }
        # 绑定的捕获读过闭包里的全部批次，其中已删除的批次在哪张表里都没有行。
        if target_batch_ids <= bound.batch_ids:
            source = self.table
        else:
            scope = capture_scope(bound.versions, target_batch_ids)

            def source(name):
                return _named_rows(*self.repo.capture_batches(name, scope))

        kept_batches = [row for row in source("Batches") if row["batch_id"] in target_batch_ids]
        target_part_nos = {row["part_no"] for row in kept_batches}
        kept_ops = [row for row in source("BatchOperations") if row["batch_id"] in target_batch_ids]
        target_op_ids = {row["id"] for row in kept_ops}
        kept_materials = [row for row in source("BatchMaterials") if row["batch_id"] in target_batch_ids]
        target_req_ids = {row["id"] for row in kept_materials}
        scoped: Dict[str, Iterable[Mapping[str, Any]]] = {
            "WorkbenchEntityRefs": [row for row in source("WorkbenchEntityRefs") if (
                row["kind"] != "batch" or row["ref"] in selected_batch_refs or row["ref"] in archived_batch_refs
                or (row["active"] and row["entity_key"] in target_batch_ids))],
            "Batches": kept_batches,
            "Parts": [row for row in source("Parts") if row["part_no"] in target_part_nos],
            "BatchOperations": kept_ops,
            "WorkbenchPlanSourceRefs": [row for row in source("WorkbenchPlanSourceRefs")
                                        if (row["active"] and int(row["source_key"]) in target_op_ids)
                                        or row["ref"] in busy_op_refs or row["ref"] in archived_operation_refs],
            "BatchMaterials": kept_materials,
            **{name: [row for row in source(name) if row["requirement_id"] in target_req_ids]
               for name in ("BatchMaterialStages", "BatchMaterialArrivals")},
            "BatchExternalContexts": [row for row in source("BatchExternalContexts")
                                      if row["operation_id"] in target_op_ids],
            **version_tables,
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
