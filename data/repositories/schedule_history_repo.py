from __future__ import annotations

from typing import Any, Mapping, cast

from .base_repo import BaseRepository

#: 一版正式计划头行除版本号外的列；版本号在写锁里分配（``allocate_next_version``）后随写入单独给出。
_HEAD_COLUMNS = (
    "plan_ref",
    "adopted_at",
    "batch_count",
    "op_count",
    "request_key",
    "declared_operator",
    "application_operator",
    "reason",
    "source_kind",
    "source_ref",
    "source_label",
    "run_ref",
    "draft_ref",
    "accepted_at",
    "finished_at",
    "algorithm_json",
    "baseline_version",
    "baseline_ref",
    "baseline_kind",
    "baseline_captured_at",
    "baseline_captured_task_count",
    "material_policy_json",
    "operation_effort_json",
    "plan_start_time",
    "plan_end_time",
    "end_includes_point",
    "gantt_node_count",
    "gantt_graph_json",
)
_INSERT_COLUMNS = ("version",) + _HEAD_COLUMNS

_INSERT_SQL = (
    "INSERT INTO ScheduleHistory ("
    + ", ".join(_INSERT_COLUMNS)
    + ") VALUES ("
    + ", ".join("?" for _ in _INSERT_COLUMNS)
    + ")"
)


class ScheduleHistoryRepository(BaseRepository):
    """排产历史仓库（ScheduleHistory）。"""

    def allocate_next_version(self) -> int:
        """
        在正式采用写事务内串行分配排产版本号（避免并发下 MAX(version)+1 复用）。

        版本号只由这里从 `ScheduleVersionSeq` 自增表分配（version=PRIMARY KEY AUTOINCREMENT），
        保证已提交的正式计划版本号永不复用（即使历史行缺失亦不回退）；未提交事务回滚会随事务一起回滚该次序号插入。
        """
        cur = self.execute("INSERT INTO ScheduleVersionSeq DEFAULT VALUES")
        return cast(int, cur.lastrowid)

    def create(self, version: int, payload: Mapping[str, Any]) -> str:
        """Insert the plan head of ``version``; returns the ``schedule_time`` the database stamped on it."""
        rows = self.execute(
            _INSERT_SQL + " RETURNING schedule_time",
            (version, *(payload[col] for col in _HEAD_COLUMNS)),
        ).fetchall()
        return rows[0][0]
