"""现场实际甘特按计划基准读取正式计划 V 的任务行。

重排沿用实际的执行种子行、组实际推导行记的是实际起止和实际设备人员，在制续占行记的是在制工序的续占；对照计划时要
用这道工序在 V 及以前最新一条计划基准行（定义见 ``schedule_lineage_sql``）。时间窗、计划完工日和排序都按这条
计划基准行算，任务身份仍是 V 的行；列清单与计划读取共用（``schedule_row_columns``），资源名称严格读冻结标签。
"""

from __future__ import annotations

import json
from typing import Any, Collection, Dict, List, Optional, Sequence, Tuple

from core.shared.local_datetime import LocalWindow

from .base_repo import BaseRepository
from .schedule_lineage_sql import latest_planned_row_id_sql, planned_basis_join_sql
from .schedule_plan_query_repo import range_overlap_sql, schedule_batch_in_sql, schedule_row_columns
from .workbench_execution_repo import in_use_schedule_row_sql

# ``s`` 是 V 的任务行，``p`` 是它的计划基准行：计划基准行按主键自连；其余行按工序反向点查 V 及以前
# 最新一条计划基准行。资源标签取自 ``p`` 冻结列，不联活表。参数 (V,)。
_BASIS_COLUMNS = schedule_row_columns("p")
_BASIS_JOIN = planned_basis_join_sql()


class SchedulePlannedBasisRepository(BaseRepository):
    def list_rows(
        self,
        version: int,
        *,
        window: Optional[LocalWindow],
        finish_bounds_us: Optional[Tuple[int, int]],
        batch_ids: Sequence[str],
        task_ref: Optional[str],
        in_use_only: bool,
    ) -> List[Dict[str, Any]]:
        """V 的任务行按计划基准：与半开请求时间窗 ``window`` 相交（None 不限）、计划完工落在闭区间
        ``finish_bounds_us`` 内，非空 ``batch_ids`` 时只要这些批次（整串精确匹配），指定 ``task_ref`` 时
        只取该任务行；``in_use_only`` 为真时仅保留仍在用的任务行（排除已删工序与已登记撤出批次）；
        按计划开工、任务行号排序。原始行与 ``list_schedule_rows`` 同形，计划安排列来自计划基准行。"""
        where: List[str] = ["s.version = ?"]
        params: List[Any] = [version, version]
        if in_use_only:
            where.append(in_use_schedule_row_sql("s"))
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

    def list_rows_for_task_refs(
        self,
        version: int,
        task_refs: Sequence[str],
    ) -> List[Dict[str, Any]]:
        """按 ``Schedule(task_ref)`` 唯一索引批量点查版本 ``version`` 中指定非计划基准行的历史计划基准行
        （无历史计划基准行的按 INNER JOIN 自然丢弃），列清单与 ``list_rows`` 完全同形（含 ``s.id``）。"""
        normalized = int(version)
        return self.fetchall(
            f"SELECT {_BASIS_COLUMNS} "
            "FROM json_each(?) AS req "
            "CROSS JOIN Schedule s ON s.task_ref = req.value AND s.version = ? "
            f"JOIN Schedule p ON p.id = ({latest_planned_row_id_sql('s.operation_ref')})",
            (json.dumps(list(task_refs)), normalized, normalized),
        )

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
