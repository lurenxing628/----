"""The official version's planned-basis rows the dashboard evaluates reports against, read under its snapshot."""

from typing import Any, Dict, List, Optional, Tuple

from core.services.workbench.plan.projection import project_tasks
from data.repositories.schedule_lineage_sql import is_planned_basis_row
from data.repositories.schedule_planned_basis_repo import SchedulePlannedBasisRepository


def resolve_planned_basis(
    conn,
    version: int,
    plan_ref: str,
    task_rows: List[Dict[str, Any]],
    tasks: List[Dict[str, Any]],
    *,
    task_ref: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """解析物理任务行对应的计划基准行与独立投影：全是计划基准行时复用物理行，否则按当前版本读原计划。"""
    if all(is_planned_basis_row(row) for row in task_rows):
        return task_rows, tasks
    planned_rows = SchedulePlannedBasisRepository(conn).list_rows(
        version,
        window=None,
        finish_bounds_us=None,
        batch_ids=(),
        task_ref=task_ref,
    )
    # A planned-basis row is arranged as the original plan, so it occupies its own row, no report segments.
    return planned_rows, project_tasks(plan_ref, planned_rows, None)


def count_planned_basis(conn, version: int, task_rows: List[Dict[str, Any]]) -> int:
    """非执行视图产出具备计划基准的任务条数：已读计划基准行直接计数，其余行按 SQL COUNT(*) 补齐。"""
    planned_count = sum(is_planned_basis_row(row) for row in task_rows)
    if planned_count == len(task_rows):
        return planned_count
    return planned_count + SchedulePlannedBasisRepository(conn).count_non_planned_basis_rows(version)
