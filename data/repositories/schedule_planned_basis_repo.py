"""现场实际甘特按计划基准读取正式计划 V 的任务行。

重排沿用实际的执行种子行、组实际推导行记的是实际起止和实际设备人员；对照计划时要用这道工序在 V 及以前
最新一条计划行（定义见 ``schedule_lineage_sql``）。时间窗、计划完工日和排序都按这条计划基准行算，任务身份
仍是 V 的行；列清单与现用名称联表和计划读取共用（``schedule_row_columns`` / ``live_name_joins``）。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple, cast

from core.shared.local_datetime import LocalWindow, datetime_to_us, us_to_datetime

from .base_repo import BaseRepository
from .schedule_lineage_sql import has_planned_basis_sql, planned_basis_join_sql
from .schedule_plan_query_repo import live_name_joins, range_overlap_sql, schedule_batch_in_sql, schedule_row_columns

# ``s`` 是 V 的任务行，``p`` 是它的计划基准行：计划行自己就是计划基准，按主键自连；其余行按工序反向点查 V 及以前
# 最新一条计划行。现用名称按 ``p`` 的设备人员联出。参数 (V,)。
_BASIS_COLUMNS = schedule_row_columns("p")
_BASIS_JOIN = planned_basis_join_sql() + " " + live_name_joins("p")
_DETAIL_BASIS_COLUMNS = (
    "s.op_id AS op_id, "
    "p.start_us AS start_us, p.end_us AS end_us, "
    "p.machine_id AS machine_id, p.operator_id AS operator_id, "
    "m.name AS machine_name, op.name AS operator_name"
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
        在 SQL 层即排除，不计入 ``limit``），最多返回 ``limit + 1`` 行供调用方判超限。"""
        normalized = int(version)
        start_us = datetime_to_us(start)
        end_us = datetime_to_us(end)
        return self.fetchall(
            f"SELECT {_DETAIL_BASIS_COLUMNS} FROM Schedule s {_BASIS_JOIN} "
            "WHERE s.version = ? AND s.source = 'internal' "
            "AND p.is_point_event = 0 AND p.start_us < ? AND p.end_us > ? "
            "LIMIT ?",
            (normalized, normalized, end_us, start_us, limit + 1),
        )

    def count_non_planned_basis_rows(self, version: int) -> int:
        """V 中非 ``planned`` 且存在历史计划基准行的可比较任务数（用于非执行视图的报工资格计数）。"""
        normalized = int(version)
        row = cast(
            Dict[str, Any],
            self.fetchone(
                "SELECT COUNT(*) AS cnt "
                "FROM Schedule s "
                "WHERE s.version = ? AND s.basis_kind <> 'planned' "
                f"AND EXISTS ({has_planned_basis_sql('s.operation_ref')})",
                (normalized, normalized),
            ),
        )
        return int(row["cnt"])
