from __future__ import annotations

from typing import Any, Mapping

from core.models.schedule_plan_resolution import SchedulePlanResolution
from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository, plan_time_span


class SchedulePlanQueryService:
    """统一解析正式排产方案，并按同一字段形状读取明细。"""

    def __init__(self, repo: SchedulePlanQueryRepository):
        self.repo: SchedulePlanQueryRepository = repo

    def resolve_existing_plan(self, history_row: Mapping[str, Any]) -> SchedulePlanResolution:
        version = history_row["version"]
        return SchedulePlanResolution(
            version=version,
            is_current_official=version == self.repo.latest_version(),
            time_span=plan_time_span(history_row),
        )
