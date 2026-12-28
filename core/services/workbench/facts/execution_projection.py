"""Workbench execution action policies; execution aggregation has one neutral owner."""

from typing import Any, Dict, Mapping

from core.models.workbench_execution import ExecutionProjection
from core.models.workbench_execution_input import closed_action_policy, closed_out_reason, required_report_fields
from core.services.execution.projection import history_view

# 报工状态与资料完整性的用户显示值只有这一份，导出和下载都从这里取。
# 词表决策：.codestable/compound/2026-09-13-decision-ui-copy-glossary.md。
EXECUTION_STATE_TEXT = {"unreported": "待报工", "started": "已开工", "partial": "部分完成", "complete": "已完工"}
DATA_QUALITY_TEXT = {"complete": "完整", "incomplete": "不完整", "invalid": "需复核"}


def _old_plan_task_policy() -> Dict[str, Any]:
    return {
        "capabilities": {"create": False},
        "blocked_reasons": [{"code": "plan_not_writable", "message": "这条安排属于旧计划，不能在旧任务上新增报工。"}],
    }


def _closed_out_task_policy() -> Dict[str, Any]:
    return {
        "capabilities": {"create": False},
        "blocked_reasons": [closed_out_reason("create")],
    }


def _completed_task_policy() -> Dict[str, Any]:
    return {
        "capabilities": {"create": False},
        "blocked_reasons": [dict(_OPERATION_COMPLETE)],
    }


_OPERATION_COMPLETE = {
    "code": "operation_complete",
    "action": "create",
    "message": "工序已完工，请补齐原记录或做更正。",
}

_NOTHING_TO_SUPPLEMENT = {
    "code": "nothing_to_supplement",
    "action": "supplement",
    "message": "这条已结案报工没有可补齐的空项；如需修改请点「更正」",
}

_REPORT_NOTHING_TO_SUPPLEMENT = {
    "code": "nothing_to_supplement",
    "action": "supplement",
    "message": "这条报工已无空项可补齐；如需修改请点「更正」",
}


def can_create_report(projection: ExecutionProjection) -> bool:
    """工序尚未按完整报工完工时才允许新增报工，与写入闸门同口径。"""
    return projection.completion_basis != "complete_reports"


def has_supplementable_gap(report: Mapping[str, Any], *, source: str) -> bool:
    """常规报工存在空备注或未填必填项时才可补齐。"""
    return report["remark"] == "" or any(report[key] is None for key in required_report_fields(source))


def attach_context(
    projection: ExecutionProjection,
    *,
    task_ref,
    histories,
    voids,
    closed_out: bool,
    writable: bool,
    source: str,
) -> Dict[str, Any]:
    """The public execution of ``task_ref``'s detail, one of the tasks of ``projection``'s operation: its
    ``history_view`` over the operation's ``histories`` and ``voids``, with pure top-level ``capabilities`` and
    ``blocked_reasons`` (plus ``can_create_report`` on the task execution).

    ``writable`` is whether recording may act on the operation now, judged by the caller on the live operation
    whichever version ``projection`` measures: a current version's projection by its own ``data_quality``, an older
    one's by ``quality.recordable``. Its reports can be supplemented, corrected or withdrawn whenever it is writable.
    Only the operation's current official task records a new report: a task of an older plan gets a blocked create
    policy.

    ``closed_out`` is True when the operation's batch has been closed out of the current official plan
    (``ExecutionLedgerReader.closed_out_operation_refs``)."""
    public = history_view(projection, histories, voids)
    if closed_out:
        for report in public["reports"]:
            if report["remark"] == "":
                report["capabilities"] = {"supplement": True, "correct": True, "report_void": False}
                report["blocked_reasons"] = [closed_out_reason("report_void")]
            else:
                report["capabilities"] = {"supplement": False, "correct": True, "report_void": False}
                report["blocked_reasons"] = [closed_out_reason("report_void"), dict(_NOTHING_TO_SUPPLEMENT)]
        policy = _closed_out_task_policy()
        public["capabilities"] = policy["capabilities"]
        public["blocked_reasons"] = policy["blocked_reasons"]
        public["can_create_report"] = False
        public["closed_out_maintenance"] = True
        return public
    current = projection.current_task_ref == task_ref
    if not writable:
        closed_report = {
            "capabilities": {"supplement": False, "correct": False, "report_void": False},
            "blocked_reasons": closed_action_policy()["blocked_reasons"],
        }
        for report in public["reports"]:
            report["capabilities"] = dict(closed_report["capabilities"])
            report["blocked_reasons"] = list(closed_report["blocked_reasons"])
        task_policy = (
            {"capabilities": {"create": False}, "blocked_reasons": closed_action_policy()["blocked_reasons"]}
            if current
            else _old_plan_task_policy()
        )
        public["capabilities"] = task_policy["capabilities"]
        public["blocked_reasons"] = task_policy["blocked_reasons"]
        public["can_create_report"] = False
        return public
    for report in public["reports"]:
        if has_supplementable_gap(report, source=source):
            report["capabilities"] = {"supplement": True, "correct": True, "report_void": True}
            report["blocked_reasons"] = []
        else:
            report["capabilities"] = {"supplement": False, "correct": True, "report_void": True}
            report["blocked_reasons"] = [dict(_REPORT_NOTHING_TO_SUPPLEMENT)]
    if not current:
        task_policy = _old_plan_task_policy()
    elif not can_create_report(projection):
        task_policy = _completed_task_policy()
    else:
        task_policy = {"capabilities": {"create": True}, "blocked_reasons": []}
    public["capabilities"] = task_policy["capabilities"]
    public["blocked_reasons"] = task_policy["blocked_reasons"]
    public["can_create_report"] = bool(task_policy["capabilities"]["create"])
    return public
