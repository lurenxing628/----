"""正式版本自有归档的版本表：批次头 ``ScheduleVersionBatches``、待料工序 ``ScheduleDeferredOperations``、
冻结历史报工分段 ``ScheduleFrozenSegments``、冻结工艺前驱 ``ScheduleVersionRelations``、关键链
``ScheduleCriticalChain``，以及版本上的撤出登记 ``ScheduleBatchWithdrawals``。

五张版本归档表的写侧只有正式计划落库一处，与 ``ScheduleHistory`` 头行同事务（批次头与待料工序先于排程行写入，
冻结分段、工艺前驱与关键链紧随排程行写入以满足外键约束）；撤出登记的写侧只有“从当前计划撤出”命令一处
（``record_withdrawal``），与命令回执同事务。读侧按版本整份或窄条件直查，回看历史版本不反查活表。版本批次头冻结的
字段清单、SQL 读取侧“批次头身份仍有效”与在用底盘判定（再扣登记撤出）也只在这里写一次，供落库、回看与各仓储拼接共用。
"""

from __future__ import annotations

import json
from typing import Any, Collection, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

from .base_repo import BaseRepository

#: 版本批次头在发布时从活表 ``Batches`` 冻结的批次字段（版本号、批次永久编号与版本内批次号之外）。
VERSION_HEAD_FIELDS = ("plan_code", "part_no", "part_name", "quantity", "due_date", "priority")
_VERSION_BATCH_ROW_COLUMNS = ("batch_ref", "batch_id") + VERSION_HEAD_FIELDS
VERSION_BATCH_COLUMNS = ("version",) + _VERSION_BATCH_ROW_COLUMNS
#: 待料工序的列：身份与所在批次、发布时冻结的工序快照（与排程行同名同义，另有本道外协周期 ``ext_us``；它没有排上，
#: 没有剩余数量、设备与人员）与延后原因。
_DEFERRED_ROW_COLUMNS = (
    "operation_ref",
    "op_code",
    "batch_ref",
    "batch_id",
    "seq",
    "piece_id",
    "op_type_name",
    "op_type_ref",
    "op_type_label",
    "source",
    "setup_us",
    "unit_us",
    "ext_us",
    "quantity",
    "batch_quantity",
    "quantity_basis",
    "quantity_reason",
    "supplier_id",
    "supplier_ref",
    "supplier_label",
    "reason",
)
DEFERRED_OPERATION_COLUMNS = ("version",) + _DEFERRED_ROW_COLUMNS
_FROZEN_SEGMENT_ROW_COLUMNS = (
    "operation_ref",
    "segment_index",
    "start_us",
    "end_us",
    "machine_ref",
    "machine_label",
    "operator_ref",
    "operator_label",
    "report_ref",
)
FROZEN_SEGMENT_COLUMNS = ("version",) + _FROZEN_SEGMENT_ROW_COLUMNS

#: 版本批次头 ``v`` 里批次身份仍有效的那些批次的当前批次号：按永久编号主键点查身份（有效标记加一元 + 不参与选索引）。
#: 拼接方紧接着写自己对 ``v.version`` 的条件（``= ?`` 或 ``IN (...)``）。
LIVE_VERSION_BATCH_IDS_SQL = (
    'SELECT r.entity_key FROM "ScheduleVersionBatches" v CROSS JOIN "WorkbenchEntityRefs" r ON r.ref = v.batch_ref'
    " WHERE +r.active = 1 AND v.version "
)


def active_chassis_batch_ids_sql(version_sql: str) -> str:
    """正式计划 V（``version_sql`` 是取 V 的 SQL 表达式）在用底盘批次的当前批次号，与 Python 侧
    ``version_archive.chassis_batch_ids`` 同一条规则：V 的版本批次头里批次身份仍有效、没有在 V 登记撤出的批次。"""
    return (
        LIVE_VERSION_BATCH_IDS_SQL
        + "= "
        + version_sql
        + " AND NOT EXISTS (SELECT 1 FROM ScheduleBatchWithdrawals w WHERE w.version = v.version"
        " AND w.batch_ref = v.batch_ref)"
    )


#: ``active_chassis_batch_ids_sql`` 取参数 V 的写法。参数 1 个：V。
ACTIVE_CHASSIS_BATCH_IDS_SQL = active_chassis_batch_ids_sql("?")


def withdrawn_schedule_row_sql(alias: str) -> str:
    """排程行 ``alias`` 所在批次已在这一行的版本登记撤出（``ScheduleBatchWithdrawals``）：按版本批次头
    ``(version, batch_id)`` 唯一索引取批次永久编号，再按撤出登记主键点查。在用任务（现场待报、报工安排、底盘执行
    事实）都不含这些行；工序身份失效的行由调用方按工序身份排除。"""
    return (
        "EXISTS (SELECT 1 FROM ScheduleVersionBatches wvb CROSS JOIN ScheduleBatchWithdrawals wbw"
        " ON wbw.version = wvb.version AND wbw.batch_ref = wvb.batch_ref"
        f" WHERE wvb.version = {alias}.version AND wvb.batch_id = {alias}.batch_id)"
    )


_INSERT_VERSION_BATCH_SQL = (
    "INSERT INTO ScheduleVersionBatches ("
    + ", ".join(VERSION_BATCH_COLUMNS)
    + ") VALUES ("
    + ", ".join("?" for _ in VERSION_BATCH_COLUMNS)
    + ")"
)
_INSERT_DEFERRED_SQL = (
    "INSERT INTO ScheduleDeferredOperations ("
    + ", ".join(DEFERRED_OPERATION_COLUMNS)
    + ") VALUES ("
    + ", ".join("?" for _ in DEFERRED_OPERATION_COLUMNS)
    + ")"
)
_INSERT_FROZEN_SEGMENT_SQL = (
    "INSERT INTO ScheduleFrozenSegments ("
    + ", ".join(FROZEN_SEGMENT_COLUMNS)
    + ") VALUES ("
    + ", ".join("?" for _ in FROZEN_SEGMENT_COLUMNS)
    + ")"
)
_INSERT_VERSION_RELATIONS_SQL = "INSERT INTO ScheduleVersionRelations (version, predecessor_refs_json) VALUES (?, ?)"
_INSERT_CRITICAL_CHAIN_SQL = (
    "INSERT INTO ScheduleCriticalChain (version, critical_task_refs_json, critical_edges_json) VALUES (?, ?, ?)"
)
_VERSION_BATCH_SELECT = "SELECT " + ", ".join(VERSION_BATCH_COLUMNS) + " FROM ScheduleVersionBatches WHERE version = ?"
_FROZEN_SEGMENT_SELECT_COLS = ", ".join(FROZEN_SEGMENT_COLUMNS)
_FROZEN_SEGMENT_ALIASED_COLS = ", ".join("s." + col for col in FROZEN_SEGMENT_COLUMNS)


def encode_version_batches(batches: Sequence[Mapping[str, Any]]) -> Tuple[Tuple[Any, ...], ...]:
    """批次头除版本号外的插入参数（``VERSION_BATCH_COLUMNS`` 去掉版本号），在写锁之外编码。"""
    return tuple(tuple(row[c] for c in _VERSION_BATCH_ROW_COLUMNS) for row in batches)


def encode_deferred_operations(deferred: Sequence[Mapping[str, Any]]) -> Tuple[Tuple[Any, ...], ...]:
    """待料工序除版本号外的插入参数（``DEFERRED_OPERATION_COLUMNS`` 去掉版本号），在写锁之外编码。"""
    return tuple(tuple(row[c] for c in _DEFERRED_ROW_COLUMNS) for row in deferred)


def encode_frozen_segments(segments: Sequence[Mapping[str, Any]]) -> Tuple[Tuple[Any, ...], ...]:
    """冻结历史报工分段除版本号外的插入参数（``FROZEN_SEGMENT_COLUMNS`` 去掉版本号），在写锁之外编码。"""
    return tuple(tuple(row[c] for c in _FROZEN_SEGMENT_ROW_COLUMNS) for row in segments)


class ScheduleVersionArchiveRepository(BaseRepository):
    def create(self, version: int, batches: Sequence[Tuple[Any, ...]], deferred: Sequence[Tuple[Any, ...]]) -> None:
        """写入正式版 ``version`` 的批次头与待料工序（``encode_version_batches`` / ``encode_deferred_operations`` 编好的
        参数，这里只补版本号）；批次头先写，排程行与待料工序都按版本引用它。"""
        self.executemany(_INSERT_VERSION_BATCH_SQL, ((version, *row) for row in batches))
        self.executemany(_INSERT_DEFERRED_SQL, ((version, *row) for row in deferred))

    def create_post_schedule(
        self,
        version: int,
        *,
        frozen_segments: Sequence[Tuple[Any, ...]],
        relations_json: str,
        critical_task_refs_json: str,
        critical_edges_json: str,
    ) -> None:
        """在 ``Schedule`` 行写入之后，写入正式版 ``version`` 的冻结历史报工分段、冻结工艺前驱与关键链。"""
        if frozen_segments:
            self.executemany(_INSERT_FROZEN_SEGMENT_SQL, ((version, *row) for row in frozen_segments))
        self.execute(_INSERT_VERSION_RELATIONS_SQL, (version, relations_json))
        self.execute(_INSERT_CRITICAL_CHAIN_SQL, (version, critical_task_refs_json, critical_edges_json))

    def record_withdrawal(
        self,
        *,
        version: int,
        batch_ref: str,
        batch_id: str,
        withdrawn_at: str,
        local_operator: str,
        declared_operator: str,
        reason: str,
        request_key: str,
    ) -> None:
        """在正式版 ``version`` 登记撤出它批次头里的 ``batch_ref``；登记永久保留，``request_key`` 是同事务命令回执的请求键。"""
        self.execute(
            "INSERT INTO ScheduleBatchWithdrawals (version, batch_ref, batch_id, withdrawn_at, local_operator,"
            " declared_operator, reason, request_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (version, batch_ref, batch_id, withdrawn_at, local_operator, declared_operator, reason, request_key),
        )

    def list_batches(self, version: int) -> Dict[str, Dict[str, Any]]:
        """这一版的批次头，按版本内批次号（顺 ``(version, batch_id)`` 唯一索引）。"""
        rows = self.fetchall(_VERSION_BATCH_SELECT + " ORDER BY batch_id", (version,))
        return {row["batch_id"]: row for row in rows}

    def get_batch(self, version: int, batch_ref: str) -> Optional[Dict[str, Any]]:
        """这一版里永久编号为 ``batch_ref`` 的批次头（按主键点查），版本里没有这一批时为 None。"""
        return self.fetchone(_VERSION_BATCH_SELECT + " AND batch_ref = ?", (version, batch_ref))

    def list_batches_by_id(self, version: int, batch_ids: Collection[str]) -> List[Dict[str, Any]]:
        """这一版里批次号在 ``batch_ids`` 中的批次头，按版本内批次号（逐个点查 ``(version, batch_id)`` 唯一索引）。"""
        return self.fetchall(
            _VERSION_BATCH_SELECT + " AND batch_id IN (SELECT value FROM json_each(?)) ORDER BY batch_id",
            (version, json.dumps(list(batch_ids))),
        )

    def batch_deferred_refs(self, version: int, batch_refs: Sequence[str]) -> Dict[str, FrozenSet[str]]:
        """这一版里 ``batch_refs`` 每个批次的待料工序永久编号，按批次永久编号（逐个点查 ``(version, batch_ref)`` 索引；
        没有待料工序的批次是空集）。"""
        grouped: Dict[str, Set[str]] = {batch_ref: set() for batch_ref in batch_refs}
        rows = self.execute(
            "SELECT batch_ref, operation_ref FROM ScheduleDeferredOperations WHERE version = ?"
            " AND batch_ref IN (SELECT value FROM json_each(?))",
            (version, json.dumps(list(batch_refs))),
        )
        for batch_ref, operation_ref in rows:
            grouped[batch_ref].add(operation_ref)
        return {batch_ref: frozenset(refs) for batch_ref, refs in grouped.items()}

    def list_frozen_segments(
        self,
        version: int,
        *,
        operation_refs: Optional[Collection[str]] = None,
    ) -> List[Dict[str, Any]]:
        """读取正式版 ``version`` 的冻结历史报工分段（按工序与 ``segment_index`` 升序）；指定 ``operation_refs`` 时仅点查目标工序。"""
        ver = int(version)
        if operation_refs is None:
            return self.fetchall(
                f"SELECT {_FROZEN_SEGMENT_SELECT_COLS} FROM ScheduleFrozenSegments "
                "WHERE version = ? ORDER BY operation_ref ASC, segment_index ASC",
                (ver,),
            )
        refs = list(dict.fromkeys(operation_refs))
        if not refs:
            return []
        return self.fetchall(
            f"SELECT {_FROZEN_SEGMENT_ALIASED_COLS} "
            "FROM json_each(?) AS op "
            "CROSS JOIN ScheduleFrozenSegments s ON s.version = ? AND s.operation_ref = op.value "
            "ORDER BY s.operation_ref ASC, s.segment_index ASC",
            (json.dumps(refs), ver),
        )

    def list_frozen_segments_for_operation(self, version: int, operation_ref: str) -> List[Dict[str, Any]]:
        """按 ``(version, operation_ref)`` 主键前缀点查单道工序的冻结历史报工分段（按 ``segment_index`` 升序）。"""
        return self.fetchall(
            f"SELECT {_FROZEN_SEGMENT_SELECT_COLS} FROM ScheduleFrozenSegments "
            "WHERE version = ? AND operation_ref = ? ORDER BY segment_index ASC",
            (int(version), operation_ref),
        )

    def frozen_segment_window_ops(self, version: int, start_us: int, end_us: int) -> FrozenSet[str]:
        """沿 ``idx_schedule_frozen_segments_version_span(version, end_us, start_us)`` 直查与半开窗 ``[start_us, end_us)`` 相交的工序永久编号。"""
        rows = self.execute(
            "SELECT DISTINCT operation_ref FROM ScheduleFrozenSegments "
            "WHERE version = ? AND end_us > ? AND start_us < ?",
            (int(version), int(start_us), int(end_us)),
        )
        return frozenset(row[0] for row in rows)

    def frozen_segment_resource_labels(
        self,
        version: int,
        *,
        machine_refs: Collection[str],
        operator_refs: Collection[str],
    ) -> Dict[str, str]:
        """窄查正式版 ``version`` 的冻结历史报工分段中指定永久设备与人员在发布时冻结的名称（按 ``Schedule.id, segment_index`` 序）。"""
        machines = tuple(dict.fromkeys(machine_refs))
        operators = tuple(dict.fromkeys(operator_refs))
        if not machines and not operators:
            return {}
        conditions: List[str] = []
        params: List[Any] = [int(version)]
        if machines:
            conditions.append("f.machine_ref IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(machines))
        if operators:
            conditions.append("f.operator_ref IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(operators))
        rows = self.conn.execute(
            "SELECT f.machine_ref, f.machine_label, f.operator_ref, f.operator_label "
            "FROM ScheduleFrozenSegments f "
            "JOIN Schedule s ON s.version = f.version AND s.operation_ref = f.operation_ref "
            f"WHERE f.version = ? AND ({' OR '.join(conditions)}) "
            "ORDER BY s.id ASC, f.segment_index ASC",
            tuple(params),
        ).fetchall()
        machine_set = set(machines)
        operator_set = set(operators)
        target_count = len(machine_set | operator_set)
        labels: Dict[str, str] = {}
        for machine_ref, machine_label, operator_ref, operator_label in rows:
            if machine_ref in machine_set and machine_ref not in labels:
                labels[machine_ref] = machine_label
            if operator_ref in operator_set and operator_ref not in labels:
                labels[operator_ref] = operator_label
            if len(labels) == target_count:
                break
        return labels

    def get_version_relations_json(self, version: int) -> Optional[str]:
        """读取正式版 ``version`` 冻结工艺前驱关系 JSON 原文。"""
        return self.fetchvalue(
            "SELECT predecessor_refs_json FROM ScheduleVersionRelations WHERE version = ?",
            (int(version),),
            default=None,
        )

    def get_critical_chain_json(self, version: int) -> Optional[Tuple[str, str]]:
        """读取正式版 ``version`` 关键链任务号与关键边 JSON 原文。"""
        row = self.conn.execute(
            "SELECT critical_task_refs_json, critical_edges_json FROM ScheduleCriticalChain WHERE version = ?",
            (int(version),),
        ).fetchone()
        return None if row is None else (row[0], row[1])
