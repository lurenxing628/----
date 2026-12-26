"""Verify directory claims and expose only admission-time public summaries and failure reasons."""

import re
from typing import Dict, Optional, Union

from core.errors import AppError
from core.models.enums import RunState
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_preflight import AdmittedRunInput, check_stored_input
from core.models.workbench_run_adoption import adoption_business_rejection
from core.models.workbench_run_compute import CandidateRunInputError
from core.models.workbench_run_history import inconsistent, local_datetime

from .candidate_values import corrupt

COMPUTATION_FAILED = "本次候选计算失败。请联系维护人员，再重新做排产检查。"
_HOLD_FAILURES = {
    "execution_completed_downstream_before_actual_finish": "后续工序的开工早于同批已完工前道的实际完工时间，这次排产没有完成。"
    "请重新做排产检查，按检查结果调整不重排时段或到现场记录核对前后道报工时间。",
    "execution_continuation_downstream_before_eta": "后续工序的开工早于同批在加工前道的预计完工时间，这次排产没有完成。"
    "请重新做排产检查，到现场记录核对前道预计完工时间或报工后再排产。",
}
_CHINESE = re.compile(r"[\u4e00-\u9fff]")


def business_failure(exc: Union[CandidateRunInputError, AppError]) -> Optional[Dict[str, str]]:
    """确定性业务拒绝给用户看的失败说明 ``{"code", "message"}``；不属于业务拒绝的 ``AppError`` 返回 None。

    排产输入拒绝按它的原因码；业务拒绝（排产冲突、校验或业务规则拒绝）的原因在 ``details["reason"]``（无原因码时记为
    ``candidate_input_invalid``）：两种现场执行冲突换成工作台的说法并保留原原因码，其余照它的中文原话（没有中文原话时
    是计算失败的通用说明）。"""
    if isinstance(exc, CandidateRunInputError):
        return {"code": exc.reason, "message": _failure_message(str(exc))}
    if not adoption_business_rejection(exc):
        return None
    reason = (exc.details or {}).get("reason")
    if reason in _HOLD_FAILURES:
        return {"code": reason, "message": _HOLD_FAILURES[reason]}
    return {"code": reason or "candidate_input_invalid", "message": _failure_message(exc.message)}


def _failure_message(message):
    """写给用户的中文原因照原话；内部校验的英文原文只留在诊断里。"""
    if type(message) is str and _CHINESE.search(message):
        return message
    return COMPUTATION_FAILED


def validate_job_clocks(row) -> None:
    try:
        accepted = local_datetime(row["accepted_at"])
        started = local_datetime(row["started_at"]) if row["started_at"] is not None else None
        finished = local_datetime(row["finished_at"]) if row["finished_at"] is not None else None
    except ValueError:
        inconsistent()
    if (started is not None and started < accepted) or (finished is not None and finished < (started or accepted)):
        inconsistent()


def _stored_error(row, result):
    error = (
        result.get("error")
        if result is not None and row["state"] in (RunState.FAILED.value, RunState.INTERRUPTED.value)
        else None
    )
    if type(error) is dict and all(type(error.get(key)) is str and error[key] for key in ("code", "message")):
        return error
    return None


def failure_reason(row, result):
    """失败或中断的排产给出原因；读不出原因时不编造，留空。"""
    error = _stored_error(row, result)
    return None if error is None else {"code": error["code"], "message": error["message"]}


def admitted_run_input(value) -> AdmittedRunInput:
    """A run's stored normalized input, admitted once wherever it is read: the writer's key set and value
    domains (``check_stored_input``), with no default filled in; anything else is a corrupt archive."""
    try:
        return check_stored_input(value)
    except WorkbenchCommandRejected:
        corrupt()


_SCOPE_FIELDS = (
    "start_date",
    "end_date",
    "ready_check",
    "missing_resource_policy",
    "completed_policy",
    "material_strategy",
)


def scope_input_values(settings):
    """The admitted input's public scope settings; ``hold_window`` only when the run set one."""
    return {
        **{key: settings[key] for key in _SCOPE_FIELDS},
        **({"hold_window": settings["hold_window"]} if "hold_window" in settings else {}),
    }


def scope_summary(settings):
    """受理时有效排产范围摘要（含自动带入的在用计划底盘批次与手选增补批次），供排产记录列表与详情共用。"""
    return {
        **scope_input_values(settings),
        "batch_count": len(settings["batch_refs"]),
        "selection": "explicit_batches",
        "basis": "captured_at_run_admission",
    }
