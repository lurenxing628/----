"""现场分析的计划完工范围明细与设备/人员名称映射。

分析范围是正式计划 V 的对照工序（``report_scope``）：仍在 V 自身排程里的有效工序，加上已整批结案退出 V 的
批次的有效工序。转待料、撤排而不在 V 里的工序不算：它们的旧安排已作废。每道对照工序的计划列取它在 V 及以前
最新一条计划行（重排沿用的执行种子行记的是实际，结案退出后原计划行留在旧版本里），任务身份取它在 V 及以前
最后一次出现的那一行与所属计划。两条线索的定义见 ``schedule_lineage_sql``。

结案退出与 ``plan_closeout.exited_plan_batch_ids`` 同一条规则：整批台账完工，V 里却没有这批的工序（``closed_out_batches_sql``
按这两条核）。读取都先确认 V 是当前正式计划，报工只挂在当时的正式任务上，历史排程也不删，所以这样的批次必然排入过
V 以前的正式计划。整个范围的读取先用
``closed_out_batch_ids`` 算一次这些批次，同一次读取的明细、计划资源和报工资源都按这组批次拼出范围；单道工序详情
只点查这一道和它所属的批次。
"""

from __future__ import annotations

import json
from typing import AbstractSet, Any, FrozenSet, List, Optional, Sequence, Tuple

from .base_repo import BaseRepository
from .schedule_detail_query import build_schedule_detail_sql
from .schedule_lineage_sql import last_appearance_row_id_sql, latest_planned_row_id_sql
from .workbench_execution_repo import closed_out_batches_sql

# 有未撤销报工的有效工序所属的批次：整批台账完工的批次每道工序都有报工，结案退出的批次只在这里面。
# CROSS JOIN 固定从执行状态出发按工序点查身份，不按身份表逐行扫全部工序。
_REPORTED_BATCHES_SQL = (
    "SELECT bo.batch_id FROM OperationExecutionStates e"
    " CROSS JOIN WorkbenchPlanSourceRefs r ON r.ref = e.operation_ref AND r.active = 1"
    " JOIN BatchOperations bo ON bo.id = CAST(r.source_key AS INTEGER)"
    " WHERE e.active_report_count > 0"
)


def _report_scope_cte(version: int, closed_out: AbstractSet[str], batch_id: Optional[str]) -> Tuple[str, List[Any]]:
    """``WITH report_scope(operation_ref)``：V 里的有效工序，加上 ``closed_out``（已结案退出 V 的批次）的有效工序；
    给了 ``batch_id`` 就只看这一批。"""
    if batch_id is None:
        in_plan, batch_params, exited = "", [], list(closed_out)
    else:
        in_plan, batch_params = " AND s.batch_id = ?", [batch_id]
        exited = [batch_id] if batch_id in closed_out else []
    sql = (
        "WITH report_scope(operation_ref) AS ("
        " SELECT s.operation_ref FROM Schedule s"
        " JOIN WorkbenchPlanSourceRefs r ON r.active = 1 AND r.ref = s.operation_ref"
        " WHERE s.version = ?" + in_plan
        + " UNION ALL"
        " SELECT r.ref FROM json_each(?) co"
        " JOIN BatchOperations bo ON bo.batch_id = co.value"
        " JOIN WorkbenchPlanSourceRefs r"
        " ON r.active = 1 AND r.source_key = CAST(bo.id AS TEXT))"
    )
    return sql, [version, *batch_params, json.dumps(exited)]


def _operation_scope_cte(version: int, operation_ref: str, batch_id: Optional[str]) -> Tuple[str, List[Any]]:
    """只含这一道工序的 ``report_scope``：它仍在 V 里，不在时它所属的批次已结案退出 V；给了 ``batch_id`` 就只在
    这道工序属于这一批时才算。按工序点查它在 V 里的排程行，再只核它所属的这一批，不读别的批次和历史排程。"""
    member, member_params = ("", []) if batch_id is None else (" AND bo.batch_id = ?", [batch_id])
    sql = (
        "WITH target(operation_ref, batch_id) AS ("
        " SELECT r.ref, bo.batch_id FROM WorkbenchPlanSourceRefs r"
        " JOIN BatchOperations bo ON bo.id = CAST(r.source_key AS INTEGER)"
        " WHERE r.ref = ? AND r.active = 1" + member + "),"
        " report_scope(operation_ref) AS (SELECT operation_ref FROM target"
        " WHERE EXISTS (SELECT 1 FROM Schedule WHERE operation_ref = target.operation_ref AND version = ?)"
        " OR batch_id IN (" + closed_out_batches_sql("o.batch_id IN (SELECT batch_id FROM target)") + "))"
    )
    return sql, [operation_ref, *member_params, version, version]


# ``s`` 是对照工序 ``c`` 在 V 及以前最新一条计划行；跳转身份 ``t`` 是它在 V 及以前最后一次出现的行，``h`` 是 ``t``
# 的计划头。参数 (V, V)。
_SCOPE_ROW_SOURCES = (
    "report_scope c",
    "JOIN Schedule s ON s.id = (" + latest_planned_row_id_sql("c.operation_ref") + ")",
    "JOIN Schedule t ON t.id = (" + last_appearance_row_id_sql("c.operation_ref") + ")",
    "JOIN ScheduleHistory h ON h.version = t.version",
)
_SELECTED_PLAN_SOURCES = (
    "selected_plan c",
    "JOIN Schedule s ON s.id = c.schedule_id",
    "JOIN Schedule t ON t.id = (" + last_appearance_row_id_sql("c.operation_ref") + ")",
    "JOIN ScheduleHistory h ON h.version = t.version",
)
_TASK_COLUMNS = ("t.task_ref AS task_ref", "h.plan_ref AS task_plan_ref")


def _scope_rows_sql(scope_cte: str, scope_params: List[Any], version: int, finish_bounds_us) -> Tuple[str, List[Any]]:
    """范围里每道工序一行：计划列来自计划基准行，``task_ref`` / ``task_plan_ref`` 是跳转身份。
    ``finish_bounds_us`` 是准入后的计划完工闭区间（微秒），或 None。"""
    params = [*scope_params, version, version]
    where = []
    if finish_bounds_us is not None:
        # 和报表投影一致：按工厂当地的计划完工日（含起止日期），不是工序时间重叠。
        where.append("s.end_us >= ? AND s.end_us <= ?")
        params.extend(finish_bounds_us)
    sql = build_schedule_detail_sql(where_clauses=where, sources=_SCOPE_ROW_SOURCES, task_columns=_TASK_COLUMNS)
    return scope_cte + sql, params


class WorkbenchReportFactsRepository(BaseRepository):
    def closed_out_batch_ids(self, version, *, batch_id: Optional[str] = None) -> FrozenSet[str]:
        """已结案退出 V 的批次。给了 ``batch_id`` 时只点查这一批；否则从有报工的工序所属批次出发核对，不扫没有报工的历史排程。"""
        if batch_id is not None:
            rows = self.fetchall(closed_out_batches_sql("o.batch_id = ?"), (batch_id, version))
        else:
            rows = self.fetchall(closed_out_batches_sql("o.batch_id IN (" + _REPORTED_BATCHES_SQL + ")"), (version,))
        return frozenset(row["batch_id"] for row in rows)

    def plan_rows(self, version, closed_out, *, finish_bounds_us, batch_id, limit):
        """整个分析范围（``closed_out`` 是 ``closed_out_batch_ids`` 的结果）的对照工序，至多 ``limit`` 行；
        批次筛选先收窄范围，再按计划基准行筛计划完工日。"""
        cte, params = _report_scope_cte(version, closed_out, batch_id)
        sql, params = _scope_rows_sql(cte, params, version, finish_bounds_us)
        return self.fetchall(sql + " LIMIT ?", params + [limit])

    def scope_plan_refs(
        self, version, closed_out, *, finish_bounds_us, batch_id, limit
    ) -> List[Tuple[str, int]]:
        """整个分析范围的无序对照工序编号及已选定计划基准行主键（至多 ``limit`` 条），供记录导出前置核对行数并直接复用计划基准行。"""
        cte, params = _report_scope_cte(version, closed_out, batch_id)
        params = [*params, version]
        where = ""
        if finish_bounds_us is not None:
            where = " WHERE s.end_us >= ? AND s.end_us <= ?"
            params.extend(finish_bounds_us)
        rows = self.fetchall(
            cte
            + " SELECT c.operation_ref, s.id AS schedule_id FROM report_scope c"
            + f" JOIN Schedule s ON s.id = ({latest_planned_row_id_sql('c.operation_ref')})"
            + where
            + " LIMIT ?",
            [*params, limit],
        )
        return [(row["operation_ref"], row["schedule_id"]) for row in rows]

    def plan_rows_for_refs(self, version, plan_refs: Sequence[Tuple[str, int]]):
        """按已核对范围的 ``(operation_ref, schedule_id)`` 直接连接计划基准行主键（保留明细连接与排序，不重复执行计划基准子查询）。"""
        if not plan_refs:
            return []
        cte = (
            "WITH selected_plan(operation_ref, schedule_id) AS ("
            " SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') FROM json_each(?))"
        )
        sql = cte + build_schedule_detail_sql(
            where_clauses=(),
            sources=_SELECTED_PLAN_SOURCES,
            task_columns=_TASK_COLUMNS,
        )
        return self.fetchall(sql, [json.dumps(list(plan_refs)), version])

    def report_counts(self, operation_refs: Sequence[str]) -> Tuple[int, int]:
        """按工序索引一次性聚合台账事件数（修订+撤销）与有效报工条数（零扫描执行状态表、零连接修订与撤销明细）。"""
        if not operation_refs:
            return 0, 0
        rows = self.fetchall(
            "SELECT COALESCE(SUM(p.revision_count + p.voided), 0) AS event_count,"
            " COALESCE(SUM(1 - p.voided), 0) AS active_count"
            " FROM json_each(?) j"
            " CROSS JOIN WorkbenchProductionReports p ON p.operation_ref = j.value",
            (json.dumps(list(operation_refs)),),
        )
        row = rows[0]
        return row["event_count"], row["active_count"]

    def operation_plan_rows(self, version, operation_ref, *, finish_bounds_us, batch_id):
        """单道工序详情：这道工序在分析范围里（仍受日期、批次筛选）时是一行，否则没有。和整窗同一条线索。"""
        cte, params = _operation_scope_cte(version, operation_ref, batch_id)
        sql, params = _scope_rows_sql(cte, params, version, finish_bounds_us)
        return self.fetchall(sql, params)

    def plan_resource_keys(self, version, closed_out):
        """整个分析范围的计划批次与计划设备人员（含名称），去重。"""
        cte, params = _report_scope_cte(version, closed_out, None)
        return self.fetchall(
            cte + f"""
            SELECT DISTINCT s.batch_id, s.machine_id, m.name AS machine_name, s.operator_id, o.name AS operator_name
            FROM report_scope c
            JOIN Schedule s ON s.id = ({latest_planned_row_id_sql("c.operation_ref")})
            LEFT JOIN Machines AS m ON m.machine_id = s.machine_id
            LEFT JOIN Operators AS o ON o.operator_id = s.operator_id""",
            (*params, version),
        )

    def actual_resource_refs(self, version, closed_out):
        """Only resource identities used by the analysis scope's operations, distinct; no ledger projections."""
        cte, params = _report_scope_cte(version, closed_out, None)
        rows = self.fetchall(
            cte + """
            SELECT DISTINCT p.actual_machine_ref, p.actual_operator_ref
            FROM report_scope c JOIN WorkbenchProductionReports p ON p.operation_ref = c.operation_ref
            WHERE p.voided = 0""",
            params,
        )
        return {ref for row in rows for ref in (row["actual_machine_ref"], row["actual_operator_ref"]) if ref is not None}
