"""预检事实读仓储：按共享捕获绑定的活跃闭包读原始存储值。"""

from __future__ import annotations

import json
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Tuple

from core.infrastructure.schema_declaration import declared_capture_tables

from .base_repo import BaseRepository
from .schedule_version_archive_repo import ACTIVE_CHASSIS_BATCH_IDS_SQL, LIVE_VERSION_BATCH_IDS_SQL

_BATCHES = "(SELECT value FROM json_each(:batch_ids))"
_VERSION_LIST = "(SELECT value FROM json_each(:versions))"
_VERSIONS = "version IN " + _VERSION_LIST
_REQUIREMENTS = 'requirement_id IN (SELECT id FROM "BatchMaterials" WHERE batch_id IN ' + _BATCHES + ")"
# 非批次身份按种类范围读有效行：钉住只含有效行的唯一部分索引 (kind, entity_key) WHERE active = 1；否则优化器会顺
# (kind, active) 索引扫进全部已失效的历史身份。
_ACTIVE_REF = 'SELECT rowid FROM "WorkbenchEntityRefs" INDEXED BY idx_workbench_refs_active_key WHERE active = 1 AND kind '
# 批次身份按批次号逐个点查有效身份的唯一索引 (kind, entity_key)，不顺 (kind, active) 扫全部批次身份。
_BATCH_REFS = ('SELECT r.rowid FROM json_each(:batch_ids) j CROSS JOIN "WorkbenchEntityRefs" r'
               " WHERE r.kind = 'batch' AND r.entity_key = j.value AND r.active = 1")
# 闭包正式版本批次头点名的批次身份（含已删除批次的失效身份），按永久编号主键点查。
_VERSION_BATCH_REFS = ('SELECT r.rowid FROM "ScheduleVersionBatches" v CROSS JOIN "WorkbenchEntityRefs" r'
                       " ON r.ref = v.batch_ref WHERE v." + _VERSIONS)
# 闭包正式版本排程行与待料工序点名的工序身份（含已删除工序的失效身份），按永久编号主键点查。
_VERSION_OPERATION_REFS = (
    'SELECT p.rowid FROM "Schedule" s CROSS JOIN "WorkbenchPlanSourceRefs" p ON p.ref = s.operation_ref'
    " WHERE s." + _VERSIONS
    + ' UNION ALL SELECT p.rowid FROM "ScheduleDeferredOperations" d CROSS JOIN "WorkbenchPlanSourceRefs" p'
    " ON p.ref = d.operation_ref WHERE d." + _VERSIONS
)

#: 绑定活跃闭包后，随历史增长的表只读闭包内的行，每张都按主键或索引查找、照旧 rowid 序：正式版本按版本号；批次与它的
#: 零件、工序、物料及下属复核/分段/到货、外协冻结记录按批次号；计划来源编号按工序编号的十进制文本（``source_key``
#: 是 TEXT）。身份编号读有效行（批次身份按批次号，其他种类整类保留），另加闭包正式版本点名的批次与工序身份
#: （含失效身份，版本归档按它们回看已删除的批次与工序；按业务键找身份的读取方只认有效行）。
SCOPED_TABLE_PREDICATES: Dict[str, str] = {
    "ScheduleHistory": _VERSIONS,
    "Schedule": _VERSIONS,
    "ScheduleVersionBatches": _VERSIONS,
    "ScheduleDeferredOperations": _VERSIONS,
    "ScheduleBatchWithdrawals": _VERSIONS,
    "ScheduleFrozenSegments": _VERSIONS,
    "ScheduleVersionRelations": _VERSIONS,
    "Batches": "batch_id IN " + _BATCHES,
    "Parts": 'part_no IN (SELECT part_no FROM "Batches" WHERE batch_id IN ' + _BATCHES + ")",
    "BatchOperations": "batch_id IN " + _BATCHES,
    "BatchExternalContexts": 'operation_id IN (SELECT id FROM "BatchOperations" WHERE batch_id IN ' + _BATCHES + ")",
    "WorkbenchPlanSourceRefs": 'rowid IN (SELECT rowid FROM "WorkbenchPlanSourceRefs" WHERE active = 1 AND source_key IN'
                               ' (SELECT CAST(id AS TEXT) FROM "BatchOperations" WHERE batch_id IN ' + _BATCHES + ")"
                               " UNION ALL " + _VERSION_OPERATION_REFS + ")",
    "BatchMaterials": "batch_id IN " + _BATCHES,
    "BatchMaterialStages": _REQUIREMENTS,
    "BatchMaterialArrivals": _REQUIREMENTS,
    "WorkbenchEntityRefs": "rowid IN (" + _ACTIVE_REF + "< 'batch' UNION ALL " + _ACTIVE_REF + "> 'batch' UNION ALL "
                           + _BATCH_REFS + " UNION ALL " + _VERSION_BATCH_REFS + ")",
}

# 所选批次与闭包正式版本批次头的身份都按永久编号主键点查（种类、有效标记加一元 + 不参与选索引），取有效身份的
# 当前批次号：已删除批次不再展开活表。
_ACTIVE_BATCHES_SQL = (
    "SELECT entity_key FROM \"WorkbenchEntityRefs\" WHERE ref IN (SELECT value FROM json_each(:refs))"
    " AND +kind = 'batch' AND +active = 1"
    " UNION " + LIVE_VERSION_BATCH_IDS_SQL + "IN " + _VERSION_LIST
)


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def capture_scope(versions: Iterable[int], batch_ids: Iterable[str]) -> Dict[str, str]:
    """一份闭包（正式版本与批次）的读取参数：一次排序编码，绑定的捕获（``bind_scope``）与按批次另读的批次表
    （``capture_batches``）共用，同一闭包的各张表复用这一份。"""
    return {"versions": json.dumps(list(versions)), "batch_ids": json.dumps(sorted(batch_ids))}


class WorkbenchActiveScopeRepository(BaseRepository):
    """一份捕获的活跃闭包在读快照里的点查：最新正式计划头与闭包涉及的批次。"""

    def latest_official_head(self) -> Dict[str, Any]:
        """最新正式计划的两列标量头 ``{"plan_ref", "version"}``，还没有正式计划时两值皆为 None：一个读快照里正式头的
        唯一点查，活跃闭包（``CaptureScope.official_head``）、台账的当前正式计划与续用检查票的版本比对都读这一份。"""
        row = self.fetchone('SELECT plan_ref, version FROM "ScheduleHistory" ORDER BY version DESC LIMIT 1')
        return {"plan_ref": None, "version": None} if row is None else row

    def batch_ids(self, *, batch_refs: Iterable[str], versions: Iterable[int]) -> FrozenSet[str]:
        """``batch_refs`` 的有效批次与 ``versions`` 各版批次头里身份仍有效的批次。"""
        params = {"refs": json.dumps(list(batch_refs)), "versions": json.dumps(list(versions))}
        return frozenset(row[0] for row in self.execute(_ACTIVE_BATCHES_SQL, params))

    def active_chassis_batch_refs(self, version: Optional[int]) -> Tuple[str, ...]:
        """正式版 ``version`` 在用底盘批次的永久编号（升序），与 ``ACTIVE_CHASSIS_BATCH_IDS_SQL`` 同源。"""
        if version is None:
            return ()
        rows = self.execute(
            'SELECT r.ref FROM "WorkbenchEntityRefs" r '
            "WHERE r.kind = 'batch' AND r.active = 1 AND r.entity_key IN ("
            + ACTIVE_CHASSIS_BATCH_IDS_SQL
            + ") ORDER BY r.ref",
            (version,),
        )
        return tuple(row[0] for row in rows)

    def selected_operation_count(self, batch_refs: Iterable[str]) -> int:
        """按有效范围批次永久编号直接统计它们展开后的工序总数，不读配置、正式计划版本与非批次身份。"""
        return self.fetchvalue(
            'SELECT COUNT(*) FROM "WorkbenchEntityRefs" r '
            'JOIN "BatchOperations" bo ON bo.batch_id = r.entity_key '
            "WHERE r.ref IN (SELECT value FROM json_each(?)) "
            "AND +r.kind = 'batch' AND +r.active = 1",
            (json.dumps(list(batch_refs)),),
        )


class WorkbenchPreflightFactsRepository(BaseRepository):
    def __init__(self, conn):
        super().__init__(conn)
        self.tables = declared_capture_tables()
        self._scope: Optional[Dict[str, str]] = None

    def bind_scope(self, versions: Iterable[int], batch_ids: Iterable[str]) -> None:
        """之后读 ``SCOPED_TABLE_PREDICATES`` 的表只读这些正式版本与批次的闭包；未绑定时整表读取。"""
        self._scope = capture_scope(versions, batch_ids)

    def capture_table(self, name) -> List[Dict[str, Any]]:
        """Capture original storage values once in rowid order, within the bound scope, each row named by the table's
        declared columns."""
        return self._capture(name, self._scope)

    def capture_batches(self, name, scope: Dict[str, str]) -> List[Dict[str, Any]]:
        """``capture_table`` 之外，按 ``capture_scope`` 编码的另一份闭包读一张批次相关的表。"""
        return self._capture(name, scope)

    def _capture(self, name, scope) -> List[Dict[str, Any]]:
        spec = self.tables[name]
        where, params = self._capture_predicate(name, scope)
        columns = spec.columns
        return [dict(zip(columns, row)) for row in self.execute(
            "SELECT " + spec.projection + " FROM " + _quote(name) + where + " ORDER BY rowid", params)]

    def _capture_predicate(self, name, scope):
        if scope is not None and name in SCOPED_TABLE_PREDICATES:
            return " WHERE " + SCOPED_TABLE_PREDICATES[name], scope
        return "", ()
