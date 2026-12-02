"""一道工序跨正式计划版本的两条线索，按 ``Schedule(operation_ref, version)`` 读取。

- 计划基准：``version <= V`` 中最新一条 ``basis_kind = 'planned'`` 的行。重排沿用的执行种子行和组实际推导行
  记的是实际，不当原计划；批次结案退出新版本后，原计划行仍在旧版本里。
- 跳转身份：``version <= V`` 中最后一次出现的那一行（不论基准类别）。工序仍在 V 里就是 V 的任务，
  整批结案退出后是它最后排入的版本的任务。

两条线索都是按工序的反向点查（``idx_schedule_planned_op_ver`` / ``idx_schedule_operation_ref_version``）。
``operation_ref_sql`` 是工序编号的 SQL 写法：点查传 ``"?"``，整窗按外层行关联传外层别名的列（如
``"s.operation_ref"``，内层 Schedule 不起别名）；之后的参数只有 V。SQLite 不把外层条件下推进分组子查询，
所以这里不用 GROUP BY 写法。
"""


def latest_planned_row_id_sql(operation_ref_sql: str) -> str:
    return (
        "SELECT id FROM Schedule WHERE operation_ref = " + operation_ref_sql
        + " AND basis_kind = 'planned' AND version <= ? ORDER BY version DESC LIMIT 1"
    )


def has_planned_basis_sql(operation_ref_sql: str) -> str:
    """判断工序在 ``version <= ?`` 是否存在计划基准行（保留 ``LIMIT 1`` 防止全历史 ``LIST SUBQUERY``，
    不写无效 ``ORDER BY``）。参数 1 个：(version,)。"""
    return (
        "SELECT 1 FROM Schedule WHERE operation_ref = " + operation_ref_sql
        + " AND basis_kind = 'planned' AND version <= ? LIMIT 1"
    )


def planned_basis_join_sql() -> str:
    """把正式计划任务行 ``s`` 联到它的计划基准行 ``p``：计划行按主键自连，
    其余行按工序反向点查 ``version <= ?`` 最新一条 ``basis_kind = 'planned'`` 的行。参数 1 个：(version,)。"""
    return (
        "JOIN Schedule p ON p.id = CASE WHEN s.basis_kind = 'planned' "
        f"THEN s.id ELSE ({latest_planned_row_id_sql('s.operation_ref')}) END"
    )


def last_appearance_row_id_sql(operation_ref_sql: str) -> str:
    return (
        "SELECT id FROM Schedule WHERE operation_ref = " + operation_ref_sql
        + " AND version <= ? ORDER BY version DESC LIMIT 1"
    )
