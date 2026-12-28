"""Bounded SELECTs with original SQLite storage types and joined active entity refs."""

import hashlib
import json
from typing import Any, Dict, FrozenSet, Iterator, List, Optional, Sequence, Tuple

from core.models.exact_qty import ExactQty
from core.models.workbench_dashboard import MAX_FACT_ROWS, bounded
from core.shared.stored_dates import accumulate_arrival_day
from core.shared.strict_json import canonical_json

from .schedule_version_archive_repo import ACTIVE_CHASSIS_BATCH_IDS_SQL
from .sqlite_rows import raw_table_select_sql
from .workbench_execution_repo import in_use_schedule_row_sql

TABLES = {"SchemaVersion", "BatchMaterials", "Machines"}
# Fixed identifier expansion: caller-supplied names only select an entry, never reach SQL text.
_TABLE_SELECTS = {name: raw_table_select_sql(name) for name in TABLES}
_FULL_TABLE_SELECTS = {"SchemaVersion": _TABLE_SELECTS["SchemaVersion"] + " ORDER BY rowid LIMIT ?"}
_WHERE_COLUMNS = {col: '"' + col + '"' for col in ("batch_id", "machine_id")}
_PENDING_BATCHES_BASE_SQL = (
    'FROM "Batches" b '
    'CROSS JOIN "WorkbenchEntityRefs" r '
    "ON r.kind = 'batch' AND r.active = 1 AND r.entity_key = b.batch_id"
)
_ACTIVE_BATCH_BY_REF_SQL = (
    "SELECT b.*, r.ref, r.revision "
    'FROM "WorkbenchEntityRefs" r '
    'CROSS JOIN "Batches" b ON b.batch_id = r.entity_key '
    "WHERE r.ref = ? AND r.kind = 'batch' AND r.active = 1"
)
_MATERIALS_IN_WITH_REFS_SQL = (
    "SELECT m.*, r.ref, r.revision "
    "FROM json_each(?) j "
    'CROSS JOIN "Materials" m ON m.material_id = j.value '
    'CROSS JOIN "WorkbenchEntityRefs" r '
    "ON r.kind = 'material' AND r.active = 1 AND r.entity_key = m.material_id "
    "LIMIT ?"
)
# 已有有效报工的批次：用 CROSS JOIN 固定先读台账行、再按 ref 主键点查工序身份；
# active 前的一元 + 只作过滤，不走有效工序部分索引。
_REPORTED_BATCHES_SQL = (
    'SELECT o.batch_id FROM "OperationExecutionStates" oes'
    ' CROSS JOIN "WorkbenchPlanSourceRefs" psr ON psr.ref = oes.operation_ref AND +psr.active=1'
    ' JOIN "BatchOperations" o ON o.id = CAST(psr.source_key AS INTEGER) WHERE oes.active_report_count > 0'
)
_PENDING_BATCHES_VERSION_WHERE_SQL = (
    " WHERE b.batch_id NOT IN ("
    + ACTIVE_CHASSIS_BATCH_IDS_SQL
    + ") AND b.batch_id NOT IN ("
    + _REPORTED_BATCHES_SQL
    + ")"
)
_ACTIVE_REPORTED_OPERATION_REFS_SQL = 'SELECT DISTINCT operation_ref FROM "WorkbenchProductionReports" WHERE voided = 0'
_REVIEWED_ARRIVALS_SQL = (
    "SELECT a.requirement_id, a.arrival_date, a.qty_micro, a.qty_rem, a.qty_den "
    "FROM json_each(?) j "
    'CROSS JOIN "BatchMaterialArrivals" a ON a.requirement_id = j.value'
)
_BATCH_ARRIVALS_SQL = (
    "SELECT a.requirement_id, a.id, a.arrival_date, a.qty_micro, a.qty_rem, a.qty_den, a.origin_id "
    "FROM json_each(?) j "
    'CROSS JOIN "BatchMaterialArrivals" a ON a.requirement_id = j.value'
)
_WINDOW_DOWNTIMES_SQL = (
    "SELECT d.*, d.downtime_ref AS ref "
    "FROM json_each(?) j "
    'CROSS JOIN "MachineDowntimes" d ON d.machine_id = j.value '
    "WHERE d.status = 'active' AND d.start_us < ? AND d.end_us > ? "
    "LIMIT ?"
)
_COUNT_ACTIVE_DOWNTIMES_SQL = (
    "SELECT COUNT(*) FROM json_each(?) j "
    'CROSS JOIN "MachineDowntimes" d ON d.machine_id = j.value '
    "WHERE d.status = 'active'"
)
_PAGE_ACTIVE_DOWNTIMES_SQL = (
    "WITH paged_ids AS ("
    "SELECT d.id FROM json_each(?) j "
    'CROSS JOIN "MachineDowntimes" d ON d.machine_id = j.value '
    "WHERE d.status = 'active' ORDER BY d.id ASC LIMIT ? OFFSET ?"
    ") "
    "SELECT d.*, d.downtime_ref AS ref "
    "FROM paged_ids p "
    'CROSS JOIN "MachineDowntimes" d ON d.id = p.id'
)
# 正式计划 V 里已退出在用的任务行（工序身份已失效或所在批次已在 V 登记撤出，``in_use_schedule_row_sql`` 的反面）。参数 (V,)。
_EXITED_TASKS_SQL = (
    "SELECT s.task_ref FROM Schedule s WHERE s.version = ? AND NOT (" + in_use_schedule_row_sql("s") + ")"
)
_MACHINE_DOWNTIME_REVISIONS_SQL = (
    "SELECT d.machine_id, d.id, d.status, d.start_us, d.end_us, d.downtime_ref AS ref, d.revision "
    "FROM json_each(?) j "
    'CROSS JOIN "MachineDowntimes" d ON d.machine_id = j.value'
)


def rows(conn, sql, params=(), *, limit=None):
    cursor = conn.execute(sql, params)
    names = [column[0] for column in cursor.description]
    result = []
    for row in cursor:
        result.append(dict(zip(names, row)))
        if limit is not None and len(result) >= limit:
            break
    return bounded(result, MAX_FACT_ROWS) if limit is None else result


class DashboardSourceRepository:
    def __init__(self, conn):
        self.conn = conn

    def table(self, name):
        return rows(self.conn, _FULL_TABLE_SELECTS[name], (MAX_FACT_ROWS + 1,))

    def count_pending_batches(self, version: Optional[int]) -> int:
        """待排批次总数：无正式计划时为全部有效批次，有正式计划时扣除在用底盘批次与已有有效报工批次。"""
        if version is None:
            return int(self.conn.execute("SELECT COUNT(*) " + _PENDING_BATCHES_BASE_SQL).fetchone()[0])
        return int(
            self.conn.execute(
                "SELECT COUNT(*) " + _PENDING_BATCHES_BASE_SQL + _PENDING_BATCHES_VERSION_WHERE_SQL,
                (version,),
            ).fetchone()[0]
        )

    def page_pending_batches(
        self,
        version: Optional[int],
        *,
        limit: int,
        offset: int,
    ) -> List[Dict[str, Any]]:
        """按 b.rowid 升序分页读取待排批次（带 ref/revision）；limit=-1 时返回全部。"""
        sql = "SELECT b.*, r.ref, r.revision " + _PENDING_BATCHES_BASE_SQL
        params: Tuple[Any, ...]
        if version is None:
            sql += " ORDER BY b.rowid ASC LIMIT ? OFFSET ?"
            params = (limit, offset)
        else:
            sql += _PENDING_BATCHES_VERSION_WHERE_SQL + " ORDER BY b.rowid ASC LIMIT ? OFFSET ?"
            params = (version, limit, offset)
        cursor = self.conn.execute(sql, params)
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, raw)) for raw in cursor]

    def iter_active_batch_chunks(self, *, chunk_size: int = 100) -> Iterator[List[Dict[str, Any]]]:
        """按 b.rowid 游标分块流式遍历全部有效活跃批次（带 ref/revision），无全库行数上限。"""
        last_rowid = 0
        sql = (
            "SELECT b.rowid AS _batch_rowid, b.*, r.ref, r.revision "
            + _PENDING_BATCHES_BASE_SQL
            + " WHERE b.rowid > ? ORDER BY b.rowid ASC LIMIT ?"
        )
        while True:
            cursor = self.conn.execute(sql, (last_rowid, chunk_size))
            names = [column[0] for column in cursor.description]
            chunk: List[Dict[str, Any]] = []
            for raw in cursor:
                row = dict(zip(names, raw))
                last_rowid = row.pop("_batch_rowid")
                chunk.append(row)
            if not chunk:
                break
            yield chunk

    def active_batch_by_ref(self, batch_ref):
        """Single joined lookup of an active batch row with its (ref, revision); None when absent or retired."""
        matched = rows(self.conn, _ACTIVE_BATCH_BY_REF_SQL, (batch_ref,), limit=1)
        return matched[0] if matched else None

    def point_rows(self, name, column, value):
        """The row a unique key names, as a list of at most one."""
        sql = _TABLE_SELECTS[name] + " WHERE " + _WHERE_COLUMNS[column] + "=?"
        return rows(self.conn, sql, (value,), limit=1)

    def child_rows(self, name, column, value):
        """Every row referencing value, in rowid order, under the capture bound."""
        sql = _TABLE_SELECTS[name] + " WHERE " + _WHERE_COLUMNS[column] + "=? ORDER BY rowid LIMIT ?"
        return rows(self.conn, sql, (value, MAX_FACT_ROWS + 1))

    def rows_in(self, name, column, keys):
        unique_keys = list(dict.fromkeys(keys))
        if not unique_keys:
            return []
        if name == "Materials" and column == "material_id":
            return rows(self.conn, _MATERIALS_IN_WITH_REFS_SQL, (json.dumps(unique_keys), MAX_FACT_ROWS + 1))
        sql = (
            _TABLE_SELECTS[name]
            + " WHERE "
            + _WHERE_COLUMNS[column]
            + " IN (SELECT value FROM json_each(?)) ORDER BY rowid LIMIT ?"
        )
        return rows(self.conn, sql, (json.dumps(unique_keys), MAX_FACT_ROWS + 1))

    def window_downtimes(
        self,
        machine_ids: Sequence[str],
        *,
        start_us: int,
        end_us: int,
    ) -> List[Dict[str, Any]]:
        unique_keys = list(dict.fromkeys(machine_ids))
        if not unique_keys or start_us >= end_us:
            return []
        return rows(
            self.conn,
            _WINDOW_DOWNTIMES_SQL,
            (json.dumps(unique_keys), end_us, start_us, MAX_FACT_ROWS + 1),
        )

    def count_active_downtimes(self, machine_ids: Sequence[str]) -> int:
        if not machine_ids:
            return 0
        return self.conn.execute(_COUNT_ACTIVE_DOWNTIMES_SQL, (json.dumps(machine_ids),)).fetchone()[0]

    def page_active_downtimes(
        self,
        machine_ids: Sequence[str],
        *,
        limit: int,
        offset: int,
    ) -> List[Dict[str, Any]]:
        return rows(
            self.conn,
            _PAGE_ACTIVE_DOWNTIMES_SQL,
            (json.dumps(machine_ids), limit, offset),
            limit=limit,
        )

    def machine_downtime_revisions(self, machine_ids: Sequence[str]) -> Dict[str, str]:
        unique_keys = list(dict.fromkeys(machine_ids))
        if not unique_keys:
            return {}
        hashers = {machine_id: hashlib.blake2b(digest_size=16) for machine_id in unique_keys}
        for machine_id, d_id, status, start_us, end_us, ref, revision in self.conn.execute(
            _MACHINE_DOWNTIME_REVISIONS_SQL,
            (json.dumps(unique_keys),),
        ):
            hashers[machine_id].update(
                canonical_json([d_id, status, start_us, end_us, ref, revision]).encode("utf-8") + b"\n"
            )
        return {machine_id: hasher.hexdigest() for machine_id, hasher in hashers.items()}

    def active_reported_operation_refs(self) -> FrozenSet[str]:
        """当前存在未撤销报工（``voided = 0``）的工序永久编号集合（走 ``idx_wb_exec_reports_active_op`` 部分覆盖索引）。"""
        return frozenset(row[0] for row in self.conn.execute(_ACTIVE_REPORTED_OPERATION_REFS_SQL))

    def exited_tasks(self, version: int, *, task_ref: Optional[str] = None) -> FrozenSet[str]:
        """正式计划 ``version`` 里已退出在用的任务编号集合（给了 ``task_ref`` 就只点查这一条）。
        值班台的现场催报、报工与停机评估及人员机台资格告警都不评估这些任务。"""
        if task_ref is None:
            cursor = self.conn.execute(_EXITED_TASKS_SQL, (version,))
        else:
            cursor = self.conn.execute(_EXITED_TASKS_SQL + " AND s.task_ref = ?", (version, task_ref))
        return frozenset(row[0] for row in cursor)

    def reviewed_arrival_totals(self, requirement_ids: Sequence[int], day: str) -> Dict[int, Optional[ExactQty]]:
        """按已复核需求主键集合流式归约 ``<= day`` 的精确到料累计量；任一到料行日期非法则记 ``None``，空集合零 SQL。"""
        if not requirement_ids:
            return {}
        totals: Dict[int, Optional[ExactQty]] = {req_id: ExactQty.ZERO for req_id in requirement_ids}
        for req_id, raw_date, qty_micro, qty_rem, qty_den in self.conn.execute(
            _REVIEWED_ARRIVALS_SQL, (json.dumps(requirement_ids),)
        ):
            totals[req_id] = accumulate_arrival_day(
                totals[req_id], raw_date, ExactQty(qty_micro, qty_rem, qty_den), day
            )
        return totals

    def iter_arrivals(
        self, requirement_ids: Sequence[int]
    ) -> Iterator[Tuple[int, int, object, int, int, int, Optional[int]]]:
        """按已唯一需求主键集合与 ``idx_material_arrival_requirement``（每需求内按 ``id`` 升序）流式遍历到料行，空集合零 SQL。"""
        if not requirement_ids:
            return iter(())
        return (
            (row[0], row[1], row[2], row[3], row[4], row[5], row[6])
            for row in self.conn.execute(_BATCH_ARRIVALS_SQL, (json.dumps(requirement_ids),))
        )
