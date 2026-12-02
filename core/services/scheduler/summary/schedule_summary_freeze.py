from __future__ import annotations

from core.algorithm_contracts.types import ScheduleSummary
from core.services.scheduler.contracts.schedule_summary_types import ScheduleResultStatus


def compute_completion_status(summary: ScheduleSummary) -> str:
    if summary.success:
        result_status = ScheduleResultStatus.SUCCESS
    elif summary.scheduled_ops > 0:
        result_status = ScheduleResultStatus.PARTIAL
    else:
        result_status = ScheduleResultStatus.FAILED
    return result_status.value
