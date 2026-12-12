"""现场实际甘特按计划基准读取正式计划 V 的任务行。

重排沿用实际的执行种子行、组实际推导行记的是实际起止和实际设备人员，在制续占行记的是在制工序的续占；对照计划时要
用这道工序在 V 及以前最新一条计划基准行（定义见 ``schedule_lineage_sql``）。时间窗、计划完工日和排序都按这条
计划基准行算，任务身份仍是 V 的行；列清单与计划读取共用（``schedule_row_columns``），资源名称严格读冻结标签。
"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any, Collection, Dict, List, Optional, Sequence, Tuple, cast

from core.infrastructure.single_pass_indexes_schema import planned_basis_row_predicate
from core.shared.local_datetime import LocalWindow, datetime_to_us, us_to_datetime

from .base_repo import BaseRepository
from .schedule_lineage_sql import has_planned_basis_sql, planned_basis_join_sql
from .schedule_plan_query_repo import range_overlap_sql, schedule_batch_in_sql, schedule_row_columns

# ``s`` 是 V 的任务行，``p`` 是它的计划基准行：计划基准行按主键自连；其余行按工序反向点查 V 及以前
# 最新一条计划基准行。资源标签取自 ``p`` 冻结列，不联活表。参数 (V,)。
_BASIS_COLUMNS = schedule_row_columns("p")
_BASIS_JOIN = planned_basis_join_sql()
_DETAIL_BASIS_COLUMNS = (
    "s.op_id AS op_id, "
    "p.start_us AS start_us, p.end_us AS end_us, "
    "p.machine_id AS machine_id, p.operator_id AS operator_id, "
    "p.machine_label AS machine_name, p.operator_label AS operator_name"
)


class SchedulePlannedBasisRepository(BaseRepository):
    def list_rows(
        self,
        version: int,
        *,
        window: Optional[LocalWindow],
        finish_bounds_us: Optional[Tuple[int, int]],
        batch_ids: Sequence[str],
        task_ref: Optional[str],
    ) -> List[Dict[str, Any]]:
        """V 的任务行按计划基准：与半开请求时间窗 ``window`` 相交（None 不限）、计划完工落在闭区间
        ``finish_bounds_us`` 内，非空 ``batch_ids`` 时只要这些批次（整串精确匹配），指定 ``task_ref`` 时
        只取该任务行；按计划开工、任务行号排序。原始行与 ``list_schedule_rows`` 同形，计划安排列来自计划基准行。"""
        where: List[str] = ["s.version = ?"]
        params: List[Any] = [version, version]
        if task_ref is not None:
            where.append("s.task_ref = ?")
            params.append(task_ref)
        if batch_ids:
            batch_sql, batch_params = schedule_batch_in_sql(batch_ids)
            where.append(batch_sql)
            params.extend(batch_params)
        if window is not None:
            start_us, end_us = window.bounds_us
            where.append(range_overlap_sql("p"))
            params.extend((end_us, start_us, start_us, end_us))
        if finish_bounds_us is not None:
            where.append("p.end_us >= ? AND p.end_us <= ?")
            params.extend(finish_bounds_us)
        return self.fetchall(
            f"SELECT {_BASIS_COLUMNS} FROM Schedule s {_BASIS_JOIN} WHERE {' AND '.join(where)} "
            "ORDER BY p.start_us ASC, s.id ASC",
            tuple(params),
        )

    def get_date_span(self, version: int) -> Optional[Tuple[date, date]]:
        """V 的全部任务行按计划基准覆盖的最早与最晚日期（正区间按 ``end_us - 1`` 归属前一日，点事件归属自身日期）。"""
        normalized = int(version)
        row = cast(
            Dict[str, Any],
            self.fetchone(
                "SELECT MIN(p.start_us) AS min_start_us, "
                "MAX(CASE WHEN p.start_us < p.end_us THEN p.end_us - 1 ELSE p.start_us END) AS max_occupied_us "
                f"FROM Schedule s {planned_basis_join_sql()} "
                "WHERE s.version = ?",
                (normalized, normalized),
            ),
        )
        if row["min_start_us"] is None:
            return None
        return (
            us_to_datetime(row["min_start_us"]).date(),
            us_to_datetime(row["max_occupied_us"]).date(),
        )

    def list_detail_rows_between(
        self,
        *,
        version: int,
        start: datetime,
        end: datetime,
        limit: int,
    ) -> List[Dict[str, Any]]:
        """V 的本厂任务行按计划基准与半开时间窗 ``[start, end)`` 两端严格交叠的正时长行（外协与零时长点事件不占资源时长，
        在 SQL 层即排除，不计入 ``limit``），按任务行开始时刻与行号排序，最多返回 ``limit + 1`` 行供调用方判超限。"""
        normalized = int(version)
        start_us = datetime_to_us(start)
        end_us = datetime_to_us(end)
        return self.fetchall(
            f"SELECT {_DETAIL_BASIS_COLUMNS} FROM Schedule s {_BASIS_JOIN} "
            "WHERE s.version = ? AND s.source = 'internal' "
            "AND p.is_point_event = 0 AND p.start_us < ? AND p.end_us > ? "
            "ORDER BY s.start_us, s.id LIMIT ?",
            (normalized, normalized, end_us, start_us, limit + 1),
        )

    def count_non_planned_basis_rows(self, version: int) -> int:
        """V 中自身不是计划基准行、且存在历史计划基准行的可比较任务数（用于非执行视图的报工资格计数）。"""
        normalized = int(version)
        row = cast(
            Dict[str, Any],
            self.fetchone(
                "SELECT COUNT(*) AS cnt "
                "FROM Schedule s "
                f"WHERE s.version = ? AND NOT ({planned_basis_row_predicate('s.')}) "
                f"AND EXISTS ({has_planned_basis_sql('s.operation_ref')})",
                (normalized, normalized),
            ),
        )
        return int(row["cnt"])

    def frozen_resource_labels(
        self,
        version: int,
        *,
        machine_refs: Collection[str],
        operator_refs: Collection[str],
    ) -> Dict[str, str]:
        """按版本 ``version`` 的稳定行序（``start_us ASC, id ASC``）查询本版 ``Schedule`` 行中已冻结的永久设备与人员名称，
        不受当前批次、操作员或日期窗口筛选限制。"""
        machines = tuple(dict.fromkeys(machine_refs))
        operators = tuple(dict.fromkeys(operator_refs))
        if not machines and not operators:
            return {}
        conditions: List[str] = []
        params: List[Any] = [int(version)]
        if machines:
            conditions.append("machine_ref IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(machines))
        if operators:
            conditions.append("operator_ref IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(operators))
        rows = self.conn.execute(
            "SELECT machine_ref, machine_label, operator_ref, operator_label "
            f"FROM Schedule WHERE version = ? AND ({' OR '.join(conditions)}) "
            "ORDER BY start_us ASC, id ASC",
            tuple(params),
        ).fetchall()
        machine_set = set(machines)
        operator_set = set(operators)
        target_count = len(machine_set | operator_set)
        labels: Dict[str, str] = {}
        for machine_ref, machine_label, operator_ref, operator_label in rows:
            if machine_ref in machine_set and machine_label is not None and machine_ref not in labels:
                labels[machine_ref] = machine_label
            if operator_ref in operator_set and operator_label is not None and operator_ref not in labels:
                labels[operator_ref] = operator_label
            if len(labels) == target_count:
                break
        return labels

    def list_task_reservations(
        self,
        version: int,
        task_refs: Sequence[str],
    ) -> Dict[str, Dict[str, Any]]:
        """按 ``Schedule(task_ref)`` 唯一索引批量点查版本 ``version`` 自身排程行的正时长计划预约（排除执行种子、
        合并外协派生与零时长点事件），向现场实际甘特图交付本版尾段起止、永久人机与保留依据。"""
        unique = tuple(dict.fromkeys(task_refs))
        if not unique:
            return {}
        rows = self.conn.execute(
            "SELECT Schedule.task_ref, Schedule.start_time, Schedule.end_time, "
            "Schedule.machine_ref, Schedule.operator_ref, Schedule.retention_reason "
            "FROM json_each(?) AS req "
            "CROSS JOIN Schedule ON Schedule.task_ref = req.value AND Schedule.version = ? "
            "WHERE Schedule.basis_kind = 'planned' AND Schedule.is_point_event = 0",
            (json.dumps(unique), int(version)),
        ).fetchall()
        return {
            row[0]: {
                "start": row[1],
                "end": row[2],
                "machine_ref": row[3],
                "operator_ref": row[4],
                "retention_reason": row[5],
            }
            for row in rows
        }
