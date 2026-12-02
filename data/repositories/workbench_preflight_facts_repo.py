"""预检事实读仓储：按共享捕获绑定的活跃闭包读原始存储值，并保留转换器输入。"""

from __future__ import annotations

import json
from typing import Dict, FrozenSet, Iterable, Optional

from core.infrastructure.schema_declaration import declared_capture_tables

from .base_repo import BaseRepository

_BATCHES = "(SELECT value FROM json_each(:batch_ids))"
_VERSIONS = "version IN (SELECT value FROM json_each(:versions))"
_REQUIREMENTS = 'requirement_id IN (SELECT id FROM "BatchMaterials" WHERE batch_id IN ' + _BATCHES + ")"
# 非批次身份按种类范围读有效行：钉住只含有效行的唯一部分索引 (kind, entity_key) WHERE active = 1；否则优化器会顺
# (kind, active) 索引扫进全部已失效的历史身份。
_ACTIVE_REF = 'SELECT rowid FROM "WorkbenchEntityRefs" INDEXED BY idx_workbench_refs_active_key WHERE active = 1 AND kind '
# 批次身份按批次号逐个点查有效身份的唯一索引 (kind, entity_key)，不顺 (kind, active) 扫全部批次身份。
_BATCH_REFS = ('SELECT r.rowid FROM json_each(:batch_ids) j CROSS JOIN "WorkbenchEntityRefs" r'
               " WHERE r.kind = 'batch' AND r.entity_key = j.value AND r.active = 1")

#: 绑定活跃闭包后，随历史增长的表只读闭包内的行，每张都按主键或索引查找、照旧 rowid 序：正式版本按版本号；批次与它的
#: 零件、工序、物料及下属复核/分段/到货、外协冻结记录按批次号；计划来源编号按工序编号的十进制文本（``source_key``
#: 是 TEXT）。身份编号只读有效行：批次身份按批次号，其他种类整类保留（读取方只认有效身份）。
SCOPED_TABLE_PREDICATES: Dict[str, str] = {
    "ScheduleHistory": _VERSIONS,
    "Schedule": _VERSIONS,
    "Batches": "batch_id IN " + _BATCHES,
    "Parts": 'part_no IN (SELECT part_no FROM "Batches" WHERE batch_id IN ' + _BATCHES + ")",
    "BatchOperations": "batch_id IN " + _BATCHES,
    "BatchExternalContexts": 'operation_id IN (SELECT id FROM "BatchOperations" WHERE batch_id IN ' + _BATCHES + ")",
    "WorkbenchPlanSourceRefs": "active = 1 AND source_key IN"
                               ' (SELECT CAST(id AS TEXT) FROM "BatchOperations" WHERE batch_id IN ' + _BATCHES + ")",
    "BatchMaterials": "batch_id IN " + _BATCHES,
    "BatchMaterialStages": _REQUIREMENTS,
    "BatchMaterialArrivals": _REQUIREMENTS,
    "WorkbenchEntityRefs": "rowid IN (" + _ACTIVE_REF + "< 'batch' UNION ALL " + _ACTIVE_REF + "> 'batch' UNION ALL "
                           + _BATCH_REFS + ")",
}

# 编号按主键点查（种类、有效标记加一元 + 不参与选索引）。
_ACTIVE_BATCHES_SQL = (
    "SELECT entity_key FROM \"WorkbenchEntityRefs\" WHERE ref IN (SELECT value FROM json_each(:refs))"
    " AND +kind = 'batch' AND +active = 1"
    ' UNION SELECT bo.batch_id FROM "Schedule" s JOIN "BatchOperations" bo ON bo.id = s.op_id WHERE s.' + _VERSIONS
)


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _scope_params(versions: Iterable[int], batch_ids: Iterable[str]) -> Dict[str, str]:
    return {"versions": json.dumps(list(versions)), "batch_ids": json.dumps(sorted(batch_ids))}


def batch_scope(batch_ids: Iterable[str]) -> Dict[str, str]:
    """``capture_batches`` 的批次闭包参数：一次排序编码，供同一闭包的各张批次表复用（正式版本表不在其内）。"""
    return _scope_params((), batch_ids)


class WorkbenchActiveScopeRepository(BaseRepository):
    """一份捕获的活跃闭包在读快照里的点查：最新正式版本与闭包涉及的批次。"""

    def latest_version(self) -> Optional[int]:
        return self.fetchvalue('SELECT MAX(version) FROM "ScheduleHistory"')

    def batch_ids(self, *, batch_refs: Iterable[str], versions: Iterable[int]) -> FrozenSet[str]:
        """``batch_refs`` 的有效批次与 ``versions`` 各版排到的工序所在批次。"""
        params = {"refs": json.dumps(sorted(set(batch_refs))), "versions": json.dumps(list(versions))}
        return frozenset(row[0] for row in self.execute(_ACTIVE_BATCHES_SQL, params))

    def arranged_batch_operation_ids(self, version: int, operation_ids: Iterable[int]) -> FrozenSet[int]:
        """``operation_ids`` 中所在批次在正式版本 ``version`` 里有排程行的工序，按工序主键点查。"""
        params = {"operation_ids": json.dumps(sorted(operation_ids)), "version": version}
        return frozenset(row[0] for row in self.execute(
            'SELECT id FROM "BatchOperations" WHERE id IN (SELECT value FROM json_each(:operation_ids))'
            ' AND batch_id IN (SELECT batch_id FROM "Schedule" WHERE version = :version)', params))

    def selected_operation_count(self, batch_refs: Iterable[str]) -> int:
        """按所选批次永久编号直接统计它们展开后的工序总数，不读配置、正式计划版本与非批次身份。"""
        refs = sorted(set(batch_refs))
        if not refs:
            return 0
        return int(
            self.fetchvalue(
                'SELECT COUNT(*) FROM "WorkbenchEntityRefs" r '
                'JOIN "BatchOperations" bo ON bo.batch_id = r.entity_key '
                "WHERE r.ref IN (SELECT value FROM json_each(?)) "
                "AND +r.kind = 'batch' AND +r.active = 1",
                (json.dumps(refs),),
                default=0,
            )
        )


class WorkbenchPreflightFactsRepository(BaseRepository):
    def __init__(self, conn):
        super().__init__(conn)
        self.tables = declared_capture_tables()
        self._scope: Optional[Dict[str, str]] = None

    def bind_scope(self, versions: Iterable[int], batch_ids: Iterable[str]) -> None:
        """之后读 ``SCOPED_TABLE_PREDICATES`` 的表只读这些正式版本与批次的闭包；未绑定时整表读取。"""
        self._scope = _scope_params(versions, batch_ids)

    def table_converters(self, name):
        return self.tables[name].converters

    def capture_table(self, name):
        """Capture actual columns and original storage values once in rowid order, within the bound scope."""
        return self._capture(name, self._scope)

    def capture_batches(self, name, scope: Dict[str, str]):
        """``capture_table`` 之外，按 ``batch_scope`` 编码的批次闭包另读一张批次相关的表。"""
        return self._capture(name, scope)

    def operation_batch_ids(self, operation_refs: Iterable[str]) -> FrozenSet[str]:
        """有效工序编号所在的批次，按编号主键点查。"""
        return frozenset(row[0] for row in self.execute(
            'SELECT bo.batch_id FROM "WorkbenchPlanSourceRefs" psr JOIN "BatchOperations" bo'
            " ON bo.id = CAST(psr.source_key AS INTEGER)"
            " WHERE psr.ref IN (SELECT value FROM json_each(?)) AND +psr.active = 1",
            (json.dumps(sorted(operation_refs)),)))

    def _capture(self, name, scope):
        spec = self.tables[name]
        where, params = self._capture_predicate(name, scope)
        rows = [list(row) for row in self.execute(
            "SELECT " + spec.projection + " FROM " + _quote(name) + where + " ORDER BY rowid", params)]
        return spec.columns, rows

    def _capture_predicate(self, name, scope):
        if scope is not None and name in SCOPED_TABLE_PREDICATES:
            return " WHERE " + SCOPED_TABLE_PREDICATES[name], scope
        return "", ()
