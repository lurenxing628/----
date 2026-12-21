"""正式版本的两条读取原语，与按业务键找身份只认有效行这一条规则。

- **版本自有归档（铁律①）** ``VersionArchive``：回看任一已发布版本只读这一版的 ``Schedule`` 行、
  ``ScheduleVersionBatches`` 批次头、``ScheduleDeferredOperations`` 待料工序、``ScheduleFrozenSegments``
  冻结历史报工分段与 ``ScheduleVersionRelations`` 冻结工艺前驱（共五部分，不包含 ``ScheduleCriticalChain``）。
  批次头的交期、数量、图号、零件名与永久编号都取自版本批次头，工序范围是本版排到的与待料的工序，不反查活表
  ``Batches`` / ``BatchOperations``，所以批次删改、撤出或同号重建都不改变已发布版本的回看。
- **当前在用底盘（铁律②）** ``ActiveChassis``：最新正式版的批次头按永久编号扣除已删除（身份失效）与登记撤出的
  批次（``chassis_batch_ids``），再在当下活表上展开存活批次与存活工序；派工、报工准入、预检覆盖与结案范围都按它判定。
- **有效身份**：捕获与运行归档的两张身份表还保留正式版本点名、实体已删除的失效身份（``active = 0``），版本归档按它们
  回看已删除的批次与工序。按业务键找身份、按永久编号找活表实体只认有效行（``entity_ref_rows`` /
  ``operation_ref_rows``），身份的读者都经这两个索引。

表读取都经调用方的读源（``ProductionFactsCapture`` 或已准入的运行归档 ``GenerationFacts``）按名读表，归档与在线读同一份口径。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Tuple

from core.models.content import StoredJsonCorrupt, read_stored_json

from .history_documents import FrozenSegment, group_frozen_segments


def entity_ref_rows(rows) -> Dict[Tuple[str, str], str]:
    """``WorkbenchEntityRefs`` 行里每个存活实体的永久编号，按 ``(kind, 业务键)``：删除后被重用的业务键只指向
    它的有效行，所以只有有效身份按键索引。"""
    return {(row["kind"], row["entity_key"]): row["ref"] for row in rows if row["active"]}


def operation_ref_rows(rows) -> Dict[str, int]:
    """``WorkbenchPlanSourceRefs`` 行里每道存活工序的主键，按永久编号；版本点名后已删除的工序的失效身份不指向活表。"""
    return {row["ref"]: int(row["source_key"]) for row in rows if row["active"]}


def operation_refs_by_id(operation_ids_by_ref: Mapping[str, int]) -> Dict[int, str]:
    """有效工序身份的反向索引（``operation_ref_rows`` 反转）：当前工序主键 → 永久编号。"""
    return {op_id: ref for ref, op_id in operation_ids_by_ref.items()}


def live_batch_ids_by_ref(entity_refs: Mapping[Tuple[str, str], str]) -> Dict[str, str]:
    """有效批次身份（``entity_ref_rows`` 的批次部分）：永久编号 → 当前批次号。"""
    return {ref: key for (kind, key), ref in entity_refs.items() if kind == "batch"}


class VersionArchive:
    """正式版本 ``version`` 自有的归档（共五部分，不包含 ``ScheduleCriticalChain``）：本版排程行（按行 id 升序）、
    批次头（按版本内批次号）、待料工序（按工序永久编号）、冻结历史报工分段（按工序永久编号）与冻结工艺前驱。

    只存在两种真实形态：绑定读源的惰性版本 ``VersionArchive(version, source=source)``（五部分按需读取并缓存，
    只读排程行或批次头时不急切加载待料宽行、冻结分段或工艺前驱）与零查源空常量 ``NO_VERSION_ARCHIVE``。
    """

    def __init__(self, version: int, *, source: Any):
        self.version = version
        self._source = source
        self._rows: Optional[Tuple[Mapping[str, Any], ...]] = None
        self._batches: Optional[Mapping[str, Mapping[str, Any]]] = None
        self._deferred: Optional[Mapping[str, Mapping[str, Any]]] = None
        self._frozen_segment_rows: Optional[Tuple[Mapping[str, Any], ...]] = None
        self._frozen_segments: Optional[Mapping[str, Tuple[FrozenSegment, ...]]] = None
        self._relations: Optional[Mapping[str, List[str]]] = None

    @classmethod
    def _empty(cls) -> VersionArchive:
        instance = object.__new__(cls)
        instance.version = 0
        instance._source = None
        instance._rows = ()
        instance._batches = {}
        instance._deferred = {}
        instance._frozen_segment_rows = ()
        instance._frozen_segments = {}
        instance._relations = {}
        return instance

    @property
    def rows(self) -> Tuple[Mapping[str, Any], ...]:
        if self._rows is None:
            self._rows = tuple(row for row in self._source.table("Schedule") if row["version"] == self.version)
        return self._rows

    @property
    def batches(self) -> Mapping[str, Mapping[str, Any]]:
        if self._batches is None:
            self._batches = {
                row["batch_id"]: row
                for row in self._source.table("ScheduleVersionBatches")
                if row["version"] == self.version
            }
        return self._batches

    @property
    def deferred(self) -> Mapping[str, Mapping[str, Any]]:
        if self._deferred is None:
            self._deferred = {
                row["operation_ref"]: row
                for row in self._source.table("ScheduleDeferredOperations")
                if row["version"] == self.version
            }
        return self._deferred

    @property
    def frozen_segment_rows(self) -> Tuple[Mapping[str, Any], ...]:
        if self._frozen_segment_rows is None:
            self._frozen_segment_rows = tuple(
                row for row in self._source.table("ScheduleFrozenSegments") if row["version"] == self.version
            )
        return self._frozen_segment_rows

    @property
    def frozen_segments(self) -> Mapping[str, Tuple[FrozenSegment, ...]]:
        if self._frozen_segments is None:
            self._frozen_segments = group_frozen_segments(self.frozen_segment_rows)
        return self._frozen_segments

    @property
    def relations(self) -> Mapping[str, List[str]]:
        if self._relations is None:
            matched = [
                row for row in self._source.table("ScheduleVersionRelations") if row["version"] == self.version
            ]
            if len(matched) != 1:
                raise StoredJsonCorrupt()
            self._relations = read_stored_json(matched[0]["predecessor_refs_json"], dict)
        return self._relations

    def operation_refs_by_batch(self) -> Dict[str, FrozenSet[str]]:
        """本版每个批次纳入范围的工序永久编号：排到的与待料的；交付分母与完整性都按它判定。"""
        grouped: Dict[str, List[str]] = {batch_id: [] for batch_id in self.batches}
        for row in self.rows:
            grouped[row["batch_id"]].append(row["operation_ref"])
        for row in self.deferred.values():
            grouped[row["batch_id"]].append(row["operation_ref"])
        return {batch_id: frozenset(refs) for batch_id, refs in grouped.items()}


NO_VERSION_ARCHIVE = VersionArchive._empty()


def live_version_batches(archive: VersionArchive, batch_ids_by_ref: Mapping[str, str]) -> Dict[str, str]:
    """``archive`` 批次头里身份仍有效的批次：永久编号 → 当前批次号。``batch_ids_by_ref`` 是读源的有效批次身份
    （``live_batch_ids_by_ref``）：已删除批次的身份已失效，同号重建的新批次是另一个永久编号，都不在其中。SQL 侧的
    同一条规则是 ``schedule_version_archive_repo.LIVE_VERSION_BATCH_IDS_SQL``。"""
    return {row["batch_ref"]: batch_ids_by_ref[row["batch_ref"]] for row in archive.batches.values()
            if row["batch_ref"] in batch_ids_by_ref}


def withdrawn_batch_refs(withdrawals: Iterable[Mapping[str, Any]], version) -> FrozenSet[str]:
    """正式版本 ``version`` 登记撤出的批次的永久编号，取自 ``ScheduleBatchWithdrawals`` 行 ``withdrawals``：在用底盘
    （``chassis_batch_ids``）、试调草稿准入（``TrialOrigin.bind_admission``）与之后的现场核对（``trial.work_scope``、
    ``trial.adoption_validation``）都按这一条规则判定撤出。"""
    return frozenset(row["batch_ref"] for row in withdrawals if row["version"] == version)


def chassis_batch_ids(source, archive: VersionArchive, batch_ids_by_ref: Mapping[str, str]) -> FrozenSet[str]:
    """在用底盘的批次（铁律②）：最新正式版 ``archive`` 批次头里身份仍有效（``live_version_batches``）、没有在这一版
    登记撤出（``source`` 的 ``ScheduleBatchWithdrawals``，``withdrawn_batch_refs``）的批次的当前批次号。SQL 侧的同一条
    规则是 ``schedule_version_archive_repo.ACTIVE_CHASSIS_BATCH_IDS_SQL``。"""
    withdrawn = withdrawn_batch_refs(source.table("ScheduleBatchWithdrawals"), archive.version)
    return frozenset(batch_id for ref, batch_id in live_version_batches(archive, batch_ids_by_ref).items()
                     if ref not in withdrawn)


@dataclass(frozen=True)
class ActiveChassis:
    """最新正式版 ``version`` 的当前在用底盘（无正式版时 ``version`` 为 0、底盘为空）。

    ``batch_ids`` 是 ``chassis_batch_ids``；``plan_rows`` 是本版排程行里工序身份仍有效、所在批次在底盘里的那些，按
    当下工序主键索引，每行补上活表工序的 ``batch_id``、``source``。
    """

    version: int
    batch_ids: FrozenSet[str]
    plan_rows: Mapping[int, Mapping[str, Any]]


NO_ACTIVE_CHASSIS = ActiveChassis(0, frozenset(), {})


def active_chassis(
    archive: VersionArchive,
    *,
    batch_ids: FrozenSet[str],
    operation_ids_by_ref: Mapping[str, int],
    operations: Mapping[int, Mapping[str, Any]],
) -> ActiveChassis:
    """``archive`` 是最新正式版的归档，``batch_ids`` 是它的在用底盘批次（``chassis_batch_ids``）；
    ``operation_ids_by_ref`` 是读源的有效工序身份（``operation_ref_rows``），``operations`` 是活表工序按主键的索引。"""
    plan_rows: Dict[int, Mapping[str, Any]] = {}
    for row in archive.rows:
        op_id = operation_ids_by_ref.get(row["operation_ref"])
        if op_id is None:
            continue
        operation = operations[op_id]
        if operation["batch_id"] in batch_ids:
            plan_rows[op_id] = {**row, "batch_id": operation["batch_id"], "source": operation["source"]}
    return ActiveChassis(archive.version, batch_ids, {op_id: plan_rows[op_id] for op_id in sorted(plan_rows)})
