from __future__ import annotations

from typing import Sequence, Tuple

_COMMON_DETAIL_COLUMNS = (
    "s.op_id AS op_id",
    "s.operation_ref AS operation_ref",
    "s.start_time AS start_time",
    "s.end_time AS end_time",
    "s.start_us AS start_us",
    "s.end_us AS end_us",
    "s.is_point_event AS is_point_event",
    "s.op_code AS op_code",
    "s.batch_id AS batch_id",
    "s.op_type_name AS op_type_name",
    "s.source AS source",
    "s.machine_id AS machine_id",
    "s.operator_id AS operator_id",
    "s.supplier_ref AS supplier_ref",
    "s.supplier_label AS supplier_label",
    "m.name AS machine_name",
    "o.name AS operator_name",
)

_COMMON_JOINS = (
    "LEFT JOIN Machines m ON m.machine_id = s.machine_id",
    "LEFT JOIN Operators o ON o.operator_id = s.operator_id",
)


def build_schedule_detail_sql(
    *,
    where_clauses: Sequence[str],
    sources: Tuple[str, ...],
    task_columns: Tuple[str, ...],
) -> str:
    """明细行 ``s`` 的计划列与名称，按开工排序。``sources`` 是 FROM 起头的表与关联（须含别名 ``s``），
    ``task_columns`` 给出行的任务身份列。没有条件就不筛。"""
    columns_sql = ",\n            ".join(task_columns + _COMMON_DETAIL_COLUMNS)
    joins_sql = "\n        ".join(sources + _COMMON_JOINS)
    where_sql = ("WHERE " + "\n          AND ".join(where_clauses)) if where_clauses else ""
    return f"""
        SELECT
            {columns_sql}
        FROM {joins_sql}
        {where_sql}
        ORDER BY s.start_us ASC, s.id ASC
        """
