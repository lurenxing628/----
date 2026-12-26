from __future__ import annotations

from typing import Any, Mapping, Tuple, cast

from .base_repo import BaseRepository

#: 一版正式计划头行除自增版本号外的列；版本号由 ``ScheduleHistory.version``（``INTEGER PRIMARY KEY AUTOINCREMENT``）分配并随写入返回。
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
)

_INSERT_SQL = (
    "INSERT INTO ScheduleHistory ("
    + ", ".join(_HEAD_COLUMNS)
    + ") VALUES ("
    + ", ".join("?" for _ in _HEAD_COLUMNS)
    + ") RETURNING version, schedule_time"
)


class ScheduleHistoryRepository(BaseRepository):
    """排产历史仓库（ScheduleHistory）。"""

    def create(self, payload: Mapping[str, Any]) -> Tuple[int, str]:
        """Insert the plan head; returns the allocated ``(version, schedule_time)``."""
        rows = self.execute(
            _INSERT_SQL,
            tuple(payload[col] for col in _HEAD_COLUMNS),
        ).fetchall()
        row = rows[0]
        return cast(int, row[0]), cast(str, row[1])
