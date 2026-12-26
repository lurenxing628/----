"""One transaction owns lossless production originals and their business views.

A saved production facts archive has one shape: ``{"columns", "tables", "revisions", "schedule_config"}``. ``tables``
holds exactly ``SCOPED_ARCHIVE_TABLES``, each row a list in the order of that table's ``columns``, which are the
table's current declared columns (one Schema version; an older database is refused, never migrated).
``revisions`` are the source revisions it was captured under, and ``schedule_config`` freezes the static delivery
scheduling configuration adopted at capture time.
"""

import weakref
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cached_property, partial
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Tuple,
)

from core.infrastructure.schema_declaration import declared_tables
from core.models.schedule_config_runtime_snapshot import (
    default_schedule_config_archive,
    is_valid_archived_schedule_config,
)
from core.services.workbench.facts.captured_resources import RESOURCE_FACT_TABLES, CapturedResourceFacts
from core.services.workbench.facts.history_documents import HistoryDocuments, frozen_segment_dicts
from core.services.workbench.facts.source_revisions import PREFLIGHT_SOURCE_KEYS, read_source_revisions
from core.services.workbench.facts.version_archive import (
    NO_ACTIVE_CHASSIS,
    ActiveChassis,
    VersionArchive,
    active_chassis,
    chassis_batch_ids,
    entity_ref_rows,
    live_batch_ids_by_ref,
    live_version_batches,
    operation_ref_rows,
    operation_refs_by_id,
)
from core.shared.strict_parse import is_exact_positive_int
from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository
from data.repositories.workbench_preflight_facts_repo import (
    WorkbenchActiveScopeRepository,
    WorkbenchPreflightFactsRepository,
    capture_scope,
)

if TYPE_CHECKING:
    from .archived_capture import ArchivedFactsCapture

SCOPED_ARCHIVE_FULL_TABLES = (
    "SchemaVersion",
    "Machines",
    "MachineOpTypes",
    "MachineDowntimes",
    "Operators",
    "OperatorSkill",
    "OperatorMachine",
    "WorkbenchOperatorProfiles",
    "Suppliers",
    "WorkbenchSupplierOpTypes",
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
        "ScheduleFrozenSegments",
        "ScheduleVersionRelations",
    )
)
#: 运行归档按批次切片的表：忙工序落在绑定闭包之外时按扩大后的批次集另读。
_BATCH_SLICE_TABLES = (
    "WorkbenchEntityRefs",
    "Batches",
    "Parts",
    "BatchOperations",
    "WorkbenchPlanSourceRefs",
    "BatchMaterials",
    "BatchMaterialStages",
    "BatchMaterialArrivals",
    "BatchExternalContexts",
)
#: 正式版本的七张业务版本表（不含纯展示关键链表 ``ScheduleCriticalChain``）：运行归档有基线时只装基线版本自身的行，没有基线时为空。
VERSION_TABLES = (
    "ScheduleHistory",
    "Schedule",
    "ScheduleVersionBatches",
    "ScheduleDeferredOperations",
    "ScheduleBatchWithdrawals",
    "ScheduleFrozenSegments",
    "ScheduleVersionRelations",
)

CORRUPT_ARCHIVE = "Corrupt production facts archive"


class ArchiveTargets(NamedTuple):
    """What one run archive keeps besides the whole tables, settled once in the read transaction that reads it
    (``ProductionFactsCapture.prepare_scoped_archive``) and consumed by ``scoped_archive``."""

    selected_batch_refs: FrozenSet[str]
    busy_operation_refs: FrozenSet[str]
    batch_ids: FrozenSet[str]
    archived_batch_refs: FrozenSet[str]
    archived_operation_refs: FrozenSet[str]
    version_tables: Dict[str, Iterable[Mapping[str, Any]]]


@dataclass(frozen=True)
class CaptureScope:
    """一份捕获的活跃闭包：要读的正式版本（升序，含最新正式版本）与它们、所选范围涉及的批次，以及这次读快照点查到的
    最新正式计划头 ``official_head``（``WorkbenchActiveScopeRepository.latest_official_head``，``{"plan_ref",
    "version"}``，还没有正式计划时两值皆为 None）。"""

    versions: Tuple[int, ...]
    batch_ids: FrozenSet[str]
    official_head: Mapping[str, Any]

    @property
    def latest_version(self) -> Optional[int]:
        """这份闭包所在读快照的最新正式版本号（还没有正式版本时为 None）。"""
        return self.official_head["version"]


def resolve_active_scope(
    conn,
    *,
    batch_refs: Iterable[str] = (),
) -> CaptureScope:
    """在调用方的读快照里点查活跃闭包：最新正式计划头（只查这一次）；``batch_refs`` 的有效批次与这一版批次头里
    身份仍有效的批次（含整批待料、没有排程行的批次）。"""
    return scope_at_version(
        conn,
        WorkbenchActiveScopeRepository(conn).latest_official_head(),
        batch_refs=batch_refs,
    )


def scope_at_version(
    conn,
    official_head: Mapping[str, Any],
    *,
    batch_refs: Iterable[str] = (),
    extra_batch_ids: Iterable[str] = (),
    extra_versions: Iterable[int] = (),
) -> CaptureScope:
    """``resolve_active_scope`` for a caller that already read the newest official plan head
    (``WorkbenchActiveScopeRepository.latest_official_head``) in this same read snapshot, also reading
    ``extra_versions`` (the version a trial is based on) and the still-live batches of their batch heads."""
    latest_version = official_head["version"]
    versions = tuple(sorted({*extra_versions, *(() if latest_version is None else (latest_version,))}))
    batch_ids = WorkbenchActiveScopeRepository(conn).batch_ids(batch_refs=batch_refs, versions=versions)
    return CaptureScope(versions, batch_ids | frozenset(extra_batch_ids), official_head)


def _valid_revisions(revisions):
    return (
        type(revisions) is dict
        and bool(revisions)
        and all(type(key) is str and key and is_exact_positive_int(value) for key, value in revisions.items())
    )


def validate_production_archive(archived):
    """Admit a saved production facts archive's top-level structure, declared columns, row widths, revisions and
    frozen schedule_config."""
    if (
        type(archived) is not dict
        or archived.keys() != {"columns", "tables", "revisions", "schedule_config"}
        or not _valid_revisions(archived["revisions"])
        or not is_valid_archived_schedule_config(archived["schedule_config"])
    ):
        raise ValueError(CORRUPT_ARCHIVE)
    columns, tables = archived["columns"], archived["tables"]
    if (
        type(columns) is not dict
        or type(tables) is not dict
        or columns.keys() != SCOPED_ARCHIVE_TABLES
        or tables.keys() != SCOPED_ARCHIVE_TABLES
    ):
        raise ValueError(CORRUPT_ARCHIVE)
    declared = declared_tables()
    for name, rows in tables.items():
        names = columns[name]
        if (
            type(names) is not list
            or tuple(names) != declared[name].columns
            or type(rows) is not list
            or any(type(row) is not list or len(row) != len(names) for row in rows)
        ):
            raise ValueError(CORRUPT_ARCHIVE)


def table_rows(archive, name) -> List[Dict[str, Any]]:
    """One table of an admitted archive (or of its saved calendar part), each row named by its columns."""
    columns = archive["columns"][name]
    return [dict(zip(columns, row)) for row in archive["tables"][name]]


def latest_history(source) -> Optional[Dict[str, Any]]:
    """The ``ScheduleHistory`` row of the newest official version ``source`` holds (None when none was adopted): the
    current official plan of a live capture bound to its closure, or the baseline a run archive kept."""
    histories: List[Dict[str, Any]] = source.table("ScheduleHistory")
    return max(histories, key=lambda row: row["version"]) if histories else None


def official_baseline_and_history(source) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """The newest official plan in ``source`` paired with its ``ScheduleHistory`` row (or ``None`` when none was
    adopted). The plan's rows and its frozen execution-seed segments (from ``ScheduleFrozenSegments``) come from that
    version's own archive (``source.version_archive_scope``): ``source`` builds each version's archive once, so every
    reader of this plan in the same read source shares them. The plan is a plain comparable document
    (``content.same``), which a trial admission also saves."""
    latest = latest_history(source)
    if latest is None:
        return {"plan_ref": None, "version": None, "rows": (), "frozen_segments": {}}, None
    archive = source.version_archive_scope(latest["version"])
    rows = archive.rows
    frozen_segments: Dict[str, List[Dict[str, str]]] = frozen_segment_dicts(archive.frozen_segments) if rows else {}
    return (
        {
            "plan_ref": latest["plan_ref"],
            "version": latest["version"],
            "rows": rows,
            "frozen_segments": frozen_segments,
        },
        latest,
    )


def official_version(source) -> Optional[int]:
    """The newest official version in ``source`` (``official_baseline``'s ``version``) from its ``ScheduleHistory`` rows
    alone, building none of that plan's rows and decoding none of its documents; None when none was adopted."""
    latest = latest_history(source)
    return None if latest is None else latest["version"]


def official_baseline(source) -> Dict[str, Any]:
    """The newest official plan in ``source``: its plan ref, version, Schedule rows by id and frozen execution-seed
    segments (from ``ScheduleFrozenSegments``), or no version when none was adopted. That version's batch
    heads and deferred operations are read through the same archive (``source.version_archive_scope``).

    ``source`` reads tables by name: this transaction's ``ProductionFactsCapture``, or an admitted run archive
    (``candidate_facts.GenerationFacts``). A run archive keeps that version's ScheduleHistory row and every Schedule
    row of it and of its version tables (``ProductionFactsCapture.scoped_archive``), so both read the same plan.
    """
    return official_baseline_and_history(source)[0]


class ReadSeal:
    """A live capture's sealed state: set when the read transaction that read it ends, lifted for the length of a read
    transaction proven to see the same database state (``resumed``). A reader handed out by the capture
    (``ProductionFactsCapture.history_column_reader``) holds this, never the capture itself."""

    def __init__(self) -> None:
        self.sealed = False

    def require_open(self) -> None:
        if self.sealed:
            raise RuntimeError(
                "A sealed production facts capture reads nothing more: materialize this table, or prepare the run "
                "archive's batch slices (prepare_scoped_archive), in the read transaction (Phase 1) before computing"
            )

    @contextmanager
    def resumed(self) -> Iterator[None]:
        """Read again for the length of a read transaction its caller proved still sees the database state the sealed
        capture read (``command_prefetch.read_at_stamp``); leaving it seals again."""
        self.sealed = False
        try:
            yield
        finally:
            self.sealed = True


def _read_history_column(conn, seal: ReadSeal, version: int, column: str) -> Optional[str]:
    seal.require_open()
    return SchedulePlanQueryRepository(conn).get_history_document_column(version, column)


class FactsCaptureBase:
    """Shared read-source views over raw table rows: indexes, codecs, identities, version archives and active chassis."""

    def __init__(self):
        self.tables: Dict[str, List[Dict[str, Any]]] = {}
        self._indexes: Dict[Tuple[str, str], Dict[Any, Dict[str, Any]]] = {}
        self._resource_facts: Optional[CapturedResourceFacts] = None
        self._version_archives: Dict[int, VersionArchive] = {}
        self._history_documents: Dict[int, HistoryDocuments] = {}
        self._chassis: Dict[int, ActiveChassis] = {}
        self._chassis_batch_ids: Dict[int, FrozenSet[str]] = {}

    def _read_table(self, name: str) -> List[Dict[str, Any]]:
        raise NotImplementedError

    def holds(self, name: str) -> bool:
        """Table ``name`` is readable without opening a read transaction."""
        raise NotImplementedError

    def table(self, name: str) -> List[Dict[str, Any]]:
        if name not in self.tables:
            self.tables[name] = self._read_table(name)
        return self.tables[name]

    def resource_facts(self) -> CapturedResourceFacts:
        """这份读源的资源事实，建一次；人员目录就是这份读源按人员编号的索引（``index``），检查的人员目录共用同一份。"""
        if self._resource_facts is None:
            self._resource_facts = CapturedResourceFacts(
                {name: self.table(name) for name in RESOURCE_FACT_TABLES},
                operators=self.index("Operators", "operator_id"),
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
        """正式版本 ``version`` 自有的归档（铁律①）：回看这一版只读它，不反查活表。归档由这份读源持有、只在读源存活时
        使用，按弱引用读表（``weakref.proxy``），读源与它缓存的归档之间不成强引用环。"""
        if version not in self._version_archives:
            self._version_archives[version] = VersionArchive(version, source=weakref.proxy(self))
        return self._version_archives[version]

    def history_documents(self, history: Mapping[str, Any]) -> HistoryDocuments:
        """这份捕获读到的一行 ``ScheduleHistory`` 的文档，按版本只建一次：同一版的每份文档在这份捕获里只解码一次；只知道版本号
        的读者按版本取同一份（``saved_history_documents``）。"""
        version = history["version"]
        if version not in self._history_documents:
            self._history_documents[version] = HistoryDocuments(history.__getitem__)
        return self._history_documents[version]

    def saved_history_documents(self, version: int) -> Optional[HistoryDocuments]:
        """正式版本 ``version`` 的文档，只在这份捕获已持有的 ``ScheduleHistory`` 里找（``holds``），不读库；与
        ``history_documents`` 按版本共用同一份。持有的头行里没有这一版（在捕获闭包之外）时为 None。"""
        if not self.holds("ScheduleHistory"):
            return None
        history = self.index("ScheduleHistory", "version").get(version)
        return None if history is None else self.history_documents(history)

    def active_chassis_batch_ids(self, version: int) -> FrozenSet[str]:
        """最新正式版 ``version`` 在用底盘的批次（``chassis_batch_ids``，``active_chassis_scope`` 的 ``batch_ids``）；
        ``version`` 为 0 时为空。只读这一版的批次头、撤出登记与批次身份，不读本版排程行。"""
        if version == 0:
            return frozenset()
        if version not in self._chassis_batch_ids:
            self._chassis_batch_ids[version] = chassis_batch_ids(
                self, self.version_archive_scope(version), self.batch_ids_by_ref
            )
        return self._chassis_batch_ids[version]

    def active_chassis_scope(self, version: int) -> ActiveChassis:
        """最新正式版 ``version`` 的当前在用底盘（铁律②）；``version`` 为 0 表示还没有正式版（与排产侧
        ``prev_version`` 同一约定），底盘为空。

        只认这一版自身的批次头：在先前版本结案退出的批次不在其中，之后也不再回到底盘。"""
        if version == 0:
            return NO_ACTIVE_CHASSIS
        if version not in self._chassis:
            self._chassis[version] = active_chassis(
                self.version_archive_scope(version),
                batch_ids=self.active_chassis_batch_ids(version),
                operation_ids_by_ref=self.operation_ids_by_ref,
                operations=self.index("BatchOperations", "id"),
            )
        return self._chassis[version]


class ProductionFactsCapture(FactsCaptureBase):
    """Capture each raw table once, within the caller's current read transaction.

    A command reads what it needs in its read transaction (``materialize``, ``prepare_scoped_archive``) and then
    seals the capture (``seal``) before computing with no transaction open: a sealed capture serves what it read and
    refuses any further database read instead of reading a newer state."""

    def __init__(self, conn):
        super().__init__()
        self.conn = conn
        self.repo = WorkbenchPreflightFactsRepository(conn)
        self._revisions = None
        # 现场仍与之吻合的已准入归档：整表在首次读取时从它取（``use_admitted_tables``）。
        self._admitted: Optional[ArchivedFactsCapture] = None
        # 绑定前首次读的随历史增长的表整表读取；绑定后只读这份闭包。
        self.scope: Optional[CaptureScope] = None
        self.read_seal = ReadSeal()
        # 忙工序落在绑定闭包之外时，按扩大后的批次集另读的批次切片（``prepare_scoped_archive``）。
        self._batch_slices: Dict[FrozenSet[str], Dict[str, List[Dict[str, Any]]]] = {}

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
            self.read_seal.require_open()
            self._revisions = read_source_revisions(self.conn, PREFLIGHT_SOURCE_KEYS)
        return self._revisions

    def materialize(self, names: Iterable[str]) -> None:
        """Read the tables ``names`` now, in the caller's read transaction, each once like any first read."""
        for name in names:
            self.table(name)

    def seal(self) -> None:
        """End this capture's database reads with the read transaction that took them: what it read stays readable,
        a table or batch slice it has not read is refused (``ReadSeal.require_open``)."""
        self.read_seal.sealed = True

    def bind_scope(self, scope: CaptureScope) -> None:
        """之后首次读的随历史增长的表只读 ``scope`` 的闭包；在读这些表之前绑定。"""
        self.scope = scope
        self.repo.bind_scope(scope.versions, scope.batch_ids)

    def revisions_record(self) -> Dict[str, Any]:
        return {"revisions": self.revisions}

    def matches_admitted(self, archived: "ArchivedFactsCapture") -> bool:
        """Production unchanged since an admitted archive's capture."""
        return archived.revisions == self.revisions

    def matches_recorded(self, recorded):
        """Production unchanged since a stored ``revisions_record()``, admitted here at its storage boundary."""
        if (
            type(recorded) is not dict
            or recorded.keys() != {"revisions"}
            or not _valid_revisions(recorded["revisions"])
        ):
            raise ValueError(CORRUPT_ARCHIVE)
        return recorded["revisions"] == self.revisions

    def use_admitted_tables(self, archived: "ArchivedFactsCapture") -> None:
        """While production still matches an admitted archive, read each whole table from it instead of the database,
        each on its first read like every other table, so a table no reader asks for is never materialized. A table
        read from it is the archive's own decoded rows (``ArchivedFactsCapture.table``), shared, never decoded again.

        Only ``SCOPED_ARCHIVE_FULL_TABLES`` are archived whole; tables this capture already read keep what it read.
        """
        if self.matches_admitted(archived):
            self._admitted = archived

    def holds(self, name: str) -> bool:
        """Table ``name`` is read already, or is served whole from the admitted archive production still matches
        (``use_admitted_tables``): reading it opens no read transaction."""
        return name in self.tables or (self._admitted is not None and name in SCOPED_ARCHIVE_FULL_TABLES)

    def index(self, name: str, key: str) -> Dict[Any, Dict[str, Any]]:
        """``FactsCaptureBase.index``; a whole table this capture serves from the admitted archive
        (``use_admitted_tables``) shares the archive's own index of those rows instead of building a second one."""
        if (
            self._admitted is not None
            and name in SCOPED_ARCHIVE_FULL_TABLES
            and (name not in self.tables or self.tables[name] is self._admitted.table(name))
        ):
            return self._admitted.index(name, key)
        return super().index(name, key)

    def saved_history_documents(self, version: int) -> Optional[HistoryDocuments]:
        """``FactsCaptureBase.saved_history_documents``; a version this capture's own ``ScheduleHistory`` rows lack is
        looked up in the admitted archive production still matches (``use_admitted_tables``), sharing its documents."""
        documents = super().saved_history_documents(version)
        if documents is None and self._admitted is not None:
            return self._admitted.saved_history_documents(version)
        return documents

    def history_column_reader(self, version: int) -> Callable[[str], Optional[str]]:
        """Read one ``ScheduleHistory`` document column of ``version`` on demand. It holds this capture's connection and
        seal (``read_seal``), never the capture: a sealed capture refuses it outside a resumed read transaction. The
        column text never enters ``tables``."""
        return partial(_read_history_column, self.conn, self.read_seal, version)

    def _read_table(self, name: str) -> List[Dict[str, Any]]:
        if self._admitted is not None and name in SCOPED_ARCHIVE_FULL_TABLES:
            return self._admitted.table(name)
        self.read_seal.require_open()
        return self.repo.capture_table(name)

    def _archive_targets(
        self,
        batch_refs: Iterable[str],
        *,
        baseline_version: Optional[int],
        busy_operations: Mapping[str, str],
        extra_batch_ids: Iterable[str],
    ) -> ArchiveTargets:
        """What a run archive keeps (``scoped_archive``): its batches, the batch refs and operation refs of
        ``baseline_version``'s archive and that version's tables."""
        if self.scope is None:
            raise RuntimeError("A run archive is captured under a bound closure (bind_scope)")
        selected_batch_refs = frozenset(batch_refs)
        target_batch_ids = {
            row["entity_key"]
            for row in self.table("WorkbenchEntityRefs")
            if row["kind"] == "batch" and row["ref"] in selected_batch_refs
        }
        target_batch_ids.update(extra_batch_ids)
        target_batch_ids.update(busy_operations.values())
        if baseline_version is None:
            # 无基线时七张版本表不读，归档里是声明列的空表。
            archived_batch_refs: FrozenSet[str] = frozenset()
            archived_operation_refs: FrozenSet[str] = frozenset()
            version_tables: Dict[str, Iterable[Mapping[str, Any]]] = dict.fromkeys(VERSION_TABLES, ())
        else:
            # 基线版本批次头里身份仍有效的批次（含登记撤出的）随归档保留全部工序，与归档保留的这版工序身份对得上；
            # 正式范围由归档按在用底盘另判。
            archive = self.version_archive_scope(baseline_version)
            archived_batch_refs = frozenset(row["batch_ref"] for row in archive.batches.values())
            target_batch_ids.update(live_version_batches(archive, self.batch_ids_by_ref).values())
            archived_operation_refs = frozenset(row["operation_ref"] for row in archive.rows).union(archive.deferred)
            # 这一版的排程行、批次头、待料工序与冻结分段就是它的版本归档（都是 rowid 序）；头行、撤出登记与关系按版本切片。
            version_tables = {
                "ScheduleHistory": [row for row in self.table("ScheduleHistory") if row["version"] == baseline_version],
                "Schedule": archive.rows,
                "ScheduleVersionBatches": archive.batches.values(),
                "ScheduleDeferredOperations": archive.deferred.values(),
                "ScheduleBatchWithdrawals": [
                    row for row in self.table("ScheduleBatchWithdrawals") if row["version"] == baseline_version
                ],
                "ScheduleFrozenSegments": archive.frozen_segment_rows,
                "ScheduleVersionRelations": [
                    row for row in self.table("ScheduleVersionRelations") if row["version"] == baseline_version
                ],
            }
        return ArchiveTargets(
            selected_batch_refs,
            frozenset(busy_operations),
            frozenset(target_batch_ids),
            archived_batch_refs,
            archived_operation_refs,
            version_tables,
        )

    def _batch_source(self, target_batch_ids: FrozenSet[str]):
        """The batch tables a run archive slices: the capture's own while its bound closure holds every target batch
        (a deleted batch has rows in no table), else the target batches' slices read in this read transaction."""
        if self.scope is None:
            raise RuntimeError("A run archive is captured under a bound closure (bind_scope)")
        if target_batch_ids <= self.scope.batch_ids:
            return self.table
        if target_batch_ids not in self._batch_slices:
            self.read_seal.require_open()
            scope = capture_scope(self.scope.versions, target_batch_ids)
            self._batch_slices[target_batch_ids] = {
                name: self.repo.capture_batches(name, scope) for name in _BATCH_SLICE_TABLES
            }
        return self._batch_slices[target_batch_ids].__getitem__

    def prepare_scoped_archive(
        self,
        batch_refs: Iterable[str],
        *,
        baseline_version: Optional[int],
        busy_operations: Mapping[str, str],
        extra_batch_ids: Iterable[str] = (),
    ) -> ArchiveTargets:
        """Settle in the caller's read transaction what a run archive keeps and read everything ``scoped_archive`` reads
        for it: the whole tables, the version tables, and the batch tables of the bound closure or, when busy operations
        lie outside it, the slices of the widened batch set; ``scoped_archive`` then reads nothing once the capture is
        sealed. ``busy_operations`` maps each operation with effective reports to its batch, as the ledger rows its
        execution was read with give it."""
        targets = self._archive_targets(
            batch_refs,
            baseline_version=baseline_version,
            busy_operations=busy_operations,
            extra_batch_ids=extra_batch_ids,
        )
        source = self._batch_source(targets.batch_ids)
        for name in _BATCH_SLICE_TABLES:
            source(name)
        self.materialize(SCOPED_ARCHIVE_FULL_TABLES)
        return targets

    def scoped_archive(self, targets: ArchiveTargets) -> Dict[str, Any]:
        """A run archive: the whole ``SCOPED_ARCHIVE_FULL_TABLES``; of the growing tables, the batches ``targets`` keeps
        (``prepare_scoped_archive``: the batches selected by ``batch_refs``, ``extra_batch_ids``, the busy operations'
        batches and the still-live batches of ``baseline_version``'s batch heads), with their parts, operations, refs,
        materials and frozen external contexts, and that version's ``ScheduleHistory`` row, its own archive
        (``version_archive_scope``: plan rows, batch heads, deferred operations and frozen segments), its withdrawals
        and its frozen process relations, keeping the permanent refs they name even after the batch or operation was
        deleted. Without a baseline the seven version tables are empty.

        The capture is bound (``bind_scope``) to a closure holding ``baseline_version``. When a busy operation lies
        outside that closure (its finish reaching past the run start) the archive's batch slices are those read for the
        widened batch set instead of the capture's, in the same rowid order."""
        (
            selected_batch_refs,
            busy_op_refs,
            target_batch_ids,
            archived_batch_refs,
            archived_operation_refs,
            version_tables,
        ) = targets
        source = self._batch_source(target_batch_ids)
        kept_batches = [row for row in source("Batches") if row["batch_id"] in target_batch_ids]
        target_part_nos = {row["part_no"] for row in kept_batches}
        kept_ops = [row for row in source("BatchOperations") if row["batch_id"] in target_batch_ids]
        target_op_ids = {row["id"] for row in kept_ops}
        kept_materials = [row for row in source("BatchMaterials") if row["batch_id"] in target_batch_ids]
        target_req_ids = {row["id"] for row in kept_materials}
        scoped: Dict[str, Iterable[Mapping[str, Any]]] = {
            "WorkbenchEntityRefs": [
                row
                for row in source("WorkbenchEntityRefs")
                if (
                    row["kind"] != "batch"
                    or row["ref"] in selected_batch_refs
                    or row["ref"] in archived_batch_refs
                    or (row["active"] and row["entity_key"] in target_batch_ids)
                )
            ],
            "Batches": kept_batches,
            "Parts": [row for row in source("Parts") if row["part_no"] in target_part_nos],
            "BatchOperations": kept_ops,
            "WorkbenchPlanSourceRefs": [
                row
                for row in source("WorkbenchPlanSourceRefs")
                if (row["active"] and int(row["source_key"]) in target_op_ids)
                or row["ref"] in busy_op_refs
                or row["ref"] in archived_operation_refs
            ],
            "BatchMaterials": kept_materials,
            **{
                name: [row for row in source(name) if row["requirement_id"] in target_req_ids]
                for name in ("BatchMaterialStages", "BatchMaterialArrivals")
            },
            "BatchExternalContexts": [
                row for row in source("BatchExternalContexts") if row["operation_id"] in target_op_ids
            ],
            **version_tables,
        }
        declared = declared_tables()
        tables: Dict[str, List[Any]] = {}
        for name in sorted(SCOPED_ARCHIVE_TABLES):
            columns = declared[name].columns
            rows = scoped[name] if name in scoped else self.table(name)
            tables[name] = [[row[column] for column in columns] for row in rows]

        return {
            "columns": {name: list(declared[name].columns) for name in tables},
            "tables": tables,
            "revisions": self.revisions,
            "schedule_config": default_schedule_config_archive(),
        }
