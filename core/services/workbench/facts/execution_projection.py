"""Workbench write contexts; execution aggregation has one neutral owner."""

from typing import Any, Callable, Dict, Iterable, Protocol

from core.models.workbench_execution import ExecutionProjection
from core.models.workbench_execution_input import closed_out_reason, closed_write_context
from core.services.execution.projection import history_view

# 报工状态、完成依据与资料完整性的用户显示值只有这一份，导出和下载都从这里取。
# 词表决策：.codestable/compound/2026-09-13-decision-ui-copy-glossary.md。
EXECUTION_STATE_TEXT = {"unreported": "待报工", "started": "已开工", "partial": "部分完成", "complete": "已完工"}
COMPLETION_BASIS_TEXT = {"complete_reports": "逐次报工记录"}
DATA_QUALITY_TEXT = {"complete": "完整", "incomplete": "不完整", "invalid": "需复核"}


class ExecutionContextFactory(Protocol):
    def __call__(self, subject_ref: str, actions: Iterable[str], snapshot: Any) -> Dict[str, Any]: ...

    def for_snapshot(self, snapshot: Any) -> Callable[[str, Iterable[str]], Dict[str, Any]]: ...


def _old_plan_task_context():
    return {
        "write_token": None,
        "expires_at": None,
        "capabilities": {"create": False},
        "blocked_reasons": [{"code": "plan_not_writable", "message": "这条安排属于旧计划，不能在旧任务上新增报工。"}],
    }


def _closed_out_task_context():
    return {
        "write_token": None,
        "expires_at": None,
        "capabilities": {"create": False},
        "blocked_reasons": [closed_out_reason("create")],
    }


_NOTHING_TO_SUPPLEMENT = {
    "code": "nothing_to_supplement",
    "action": "supplement",
    "message": "这条已结案报工没有可补齐的空项；如需修改请点「更正」",
}


def attach_context(
    projection: ExecutionProjection,
    factory: ExecutionContextFactory,
    snapshot,
    *,
    task_ref,
    histories,
    voids,
    closed_out: bool,
    writable: bool,
) -> Dict[str, Any]:
    """The public execution of ``task_ref``'s detail, one of the tasks of ``projection``'s operation: its
    ``history_view`` over the operation's ``histories`` and ``voids``, with the write contexts recording uses.

    ``writable`` is whether recording may act on the operation now, judged by the caller on the live operation
    whichever version ``projection`` measures: a current version's projection by its own ``data_quality``, an older
    one's by ``quality.recordable``. Its reports can be supplemented, corrected or withdrawn whenever it is writable. Only the operation's current official task records a new report: a task of an older plan gets a
    blocked create context and no create token is issued for it.

    ``closed_out`` is True when the operation's batch has been closed out of the current official plan
    (``ExecutionLedgerReader.closed_out_operation_refs``). A closed-out operation is always complete with
    complete reports, so every required item is already filled (an external operation's reports carry no
    effective hours at all): only an empty remark can be supplemented, and other changes go through correction;
    nothing new is recorded and nothing is withdrawn."""
    public = history_view(projection, histories, voids)
    if closed_out:
        issue_context = factory.for_snapshot(snapshot)
        for report in public["reports"]:
            if report["remark"] == "":
                context = issue_context(report["report_ref"], ["supplement", "correct"])
                context.update(
                    capabilities={**context["capabilities"], "report_void": False},
                    blocked_reasons=[closed_out_reason("report_void")],
                )
            else:
                context = issue_context(report["report_ref"], ["correct"])
                context.update(
                    capabilities={**context["capabilities"], "supplement": False, "report_void": False},
                    blocked_reasons=[closed_out_reason("report_void"), dict(_NOTHING_TO_SUPPLEMENT)],
                )
            report["write_context"] = context
        public["write_context"] = _closed_out_task_context()
        public["closed_out_maintenance"] = True
        return public
    current = projection.current_task_ref == task_ref
    if not writable:
        for report in public["reports"]:
            report["write_context"] = closed_write_context()
        public["write_context"] = closed_write_context() if current else _old_plan_task_context()
        return public
    issue_context = factory.for_snapshot(snapshot)
    for report in public["reports"]:
        report["write_context"] = issue_context(report["report_ref"], ["supplement", "correct", "report_void"])
    public["write_context"] = issue_context(task_ref, ["create"]) if current else _old_plan_task_context()
    return public
