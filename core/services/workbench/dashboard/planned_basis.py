"""The official version's planned-basis rows the dashboard evaluates reports against, read under its snapshot."""

from typing import Any, Dict, List, Tuple

from core.services.workbench.plan.projection import project_tasks
from data.repositories.schedule_lineage_sql import is_planned_basis_row
from data.repositories.schedule_planned_basis_repo import SchedulePlannedBasisRepository


def resolve_planned_basis(
    conn,
    version: int,
    plan_ref: str,
    task_rows: List[Dict[str, Any]],
    tasks: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """解析物理任务行对应的计划基准行与独立投影：全是计划基准行时复用物理行，存在非基准行时仅增量点查并合并排序。"""
    reused: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    missing_refs: List[str] = []
    for row, task in zip(task_rows, tasks):
        if is_planned_basis_row(row):
            reused.append((row, task))
        else:
            missing_refs.append(row["task_ref"])
    if not missing_refs:
        if any(task["occupied_segments"] for task in tasks):
            return task_rows, [
                {**task, "occupied_segments": []} if task["occupied_segments"] else task
                for task in tasks
            ]
        return task_rows, tasks
    fetched_rows = SchedulePlannedBasisRepository(conn).list_rows_for_task_refs(version, missing_refs)
    # A planned-basis row is arranged as the original plan, so it occupies its own row, no report segments.
    fetched_tasks = project_tasks(plan_ref, fetched_rows, None) if fetched_rows else []
    merged: List[Tuple[Dict[str, Any], Dict[str, Any]]] = [
        (row, {**task, "occupied_segments": []} if task["occupied_segments"] else task)
        for row, task in reused
    ]
    merged.extend(zip(fetched_rows, fetched_tasks))
    merged.sort(key=lambda pair: (pair[0]["start_us"], pair[0]["id"]))
    return [row for row, _ in merged], [task for _, task in merged]


def count_planned_basis(conn, version: int, task_rows: List[Dict[str, Any]]) -> int:
    """非执行视图产出具备计划基准的任务条数：已读计划基准行直接计数，其余行按 SQL COUNT(*) 补齐。"""
    planned_count = sum(is_planned_basis_row(row) for row in task_rows)
    if planned_count == len(task_rows):
        return planned_count
    return planned_count + SchedulePlannedBasisRepository(conn).count_non_planned_basis_rows(version)
