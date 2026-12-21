"""Risk classification consumes the execution ledger, never another report store."""

from fractions import Fraction
from typing import Any, Dict, NamedTuple, Optional, Tuple

from core.models.duration import HOUR_US, us_to_hours
from core.models.hours import public_hours, sum_hours
from core.models.workbench_execution import ExecutionProjection
from core.models.workbench_execution_input import processing_hours_apply
from core.services.execution.ledger_reader import project_loaded_operation
from core.services.workbench.facts.execution_values import minutes
from core.shared.local_datetime import us_to_datetime
from core.shared.strict_json import clone_json

from .projection import category, observation


class ActualHoursAssessment(NamedTuple):
    """Immutable hours evaluation retained on an evaluated actual-execution risk fact."""

    effective_processing_hours: Optional[float]
    known_effective_processing_hours: Optional[float]
    unknown_hour_reports: int
    quota_processing_hours: Optional[float]
    overrun: Optional[bool]
    basis: str
    setup_or_elapsed_hours_included: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "effective_processing_hours": self.effective_processing_hours,
            "known_effective_processing_hours": self.known_effective_processing_hours,
            "unknown_hour_reports": self.unknown_hour_reports,
            "quota_processing_hours": self.quota_processing_hours,
            "overrun": self.overrun,
            "basis": self.basis,
            "setup_or_elapsed_hours_included": self.setup_or_elapsed_hours_included,
        }


class ActualRiskAssessment(NamedTuple):
    """Immutable actual-execution risk assessment facts decoupled from public observation projection."""

    operation_identity: Tuple[int, str, int, Optional[str], str]
    target_quantity: Optional[int]
    target_basis: str
    known_completed_quantity: int
    unknown_record_count: int
    execution_state: str
    completion_basis: Optional[str]
    first_actual_start: Optional[str]
    confirmed_finish: Optional[str]
    data_quality: str
    data_gaps: Tuple[Dict[str, Any], ...]
    hours: ActualHoursAssessment
    risk_codes: Tuple[str, ...]
    finish_deviation_minutes: Optional[int]
    report_revisions: Tuple[Tuple[str, str], ...]
    active: Optional[bool]

    def evaluation_gap(self, task_ref: str, subject: str) -> Optional[Dict[str, Any]]:
        if not self.report_revisions:
            return None
        if self.data_quality == "invalid":
            return {
                "source_ref": task_ref,
                "subject": subject,
                "code": "execution_data_invalid",
                "message": self.data_gaps[0]["message"],
            }
        if self.data_quality != "complete":
            return {
                "source_ref": task_ref,
                "subject": subject,
                "code": "execution_report_incomplete",
                "message": "存在未填齐的报工记录，部分偏差暂时无法完整核算。",
            }
        return None


def _hours(
    projection: ExecutionProjection,
    source: str,
    basis_unit_us: Optional[int],
    basis_quantity: Optional[int],
) -> ActualHoursAssessment:
    if not processing_hours_apply(source):
        # 外协按外协周期交付，不填有效工时、没有单件工时定额，不做超耗评估；晚完工、超期未结案、待反馈照常判断。
        return ActualHoursAssessment(
            effective_processing_hours=None,
            known_effective_processing_hours=None,
            unknown_hour_reports=0,
            quota_processing_hours=None,
            overrun=None,
            basis="not_currently_evaluated",
            setup_or_elapsed_hours_included=False,
        )
    # 正式发布计划任务经 official_persistence 冻结整数 quantity 与自制非空 unit_us：定额是整数微秒。
    assert basis_unit_us is not None and basis_quantity is not None
    quota_us = basis_unit_us * basis_quantity
    if not projection.reports:
        return ActualHoursAssessment(
            effective_processing_hours=None,
            known_effective_processing_hours=None,
            unknown_hour_reports=0,
            quota_processing_hours=us_to_hours(quota_us),
            overrun=None,
            basis="reported_processing_hours_vs_frozen_plan_quota",
            setup_or_elapsed_hours_included=False,
        )
    totals = sum_hours(row.effective_processing_hours for row in projection.reports)
    known = totals.known
    # 超过计划冻结定额 120% 即在制当场确认超耗；精确有理数比较，恰好 120% 不算。
    # 完整总工时始终保持 HourTotals.total：存在待补工时报工时绝不把部分已知小计伪装成完整总工时。
    known_exceeds = known is not None and Fraction(known) * HOUR_US * 5 > quota_us * 6
    if known_exceeds:
        overrun: Optional[bool] = True
    elif totals.unknown == 0:
        overrun = False
    else:
        overrun = None
    return ActualHoursAssessment(
        effective_processing_hours=public_hours(totals.total),
        known_effective_processing_hours=public_hours(known),
        unknown_hour_reports=totals.unknown,
        quota_processing_hours=us_to_hours(quota_us),
        overrun=overrun,
        basis="reported_processing_hours_vs_frozen_plan_quota",
        setup_or_elapsed_hours_included=False,
    )


def _risk_codes(
    planned_start, planned_end, projection: ExecutionProjection, hours: ActualHoursAssessment, now
) -> Tuple[Tuple[str, ...], Optional[int]]:
    late = minutes(planned_end, projection.confirmed_finish)
    codes = []
    if not projection.reports:
        if planned_start <= now:
            codes.append("feedback_pending")
        return tuple(codes), late
    if planned_end < now and projection.execution_state != "complete":
        codes.append("unclosed_past_planned_end")
    if late is not None and late > 10:
        codes.append("finish_late")
    if hours.overrun is True:
        codes.append("processing_hours_overrun")
    return tuple(codes), late


def _message(codes: Tuple[str, ...], gap: Optional[Dict[str, Any]], *, has_reports: bool, execution_state: str) -> str:
    if "feedback_pending" in codes:
        return "暂无报工记录。"
    if "unclosed_past_planned_end" in codes and "processing_hours_overrun" in codes:
        return "已超过计划完工时间且尚未确认完工，同时有效加工工时超耗。"
    if "unclosed_past_planned_end" in codes:
        return "已超过计划完工时间，尚未确认整道完工。"
    if "processing_hours_overrun" in codes and "finish_late" in codes:
        return "已确认超期完工，且有效加工工时超耗。"
    if "processing_hours_overrun" in codes:
        return "有效加工工时已超过计划定额的 120%。"
    if "finish_late" in codes:
        return "已确认完工，晚于计划完工时间超过 10 分钟。"
    if gap is not None:
        return gap["message"]
    if not has_reports:
        return "尚未到计划开工时间，暂无报工记录。"
    if execution_state != "complete":
        return "在制报工正常，目前未发现偏差。"
    return "已读取报工记录，这次检查没发现偏差。"


def evaluate_actual_operation(
    execution_facts,
    now,
    *,
    operation_ref: str,
    source: str,
    start_us: int,
    end_us: int,
    basis_unit_us: Optional[int],
    basis_quantity: Optional[int],
) -> ActualRiskAssessment:
    """Single primitive for actual-execution risk evaluation shared by board listing and full projection."""
    projection = project_loaded_operation(execution_facts, operation_ref)
    operation = execution_facts["operations"][operation_ref]
    hours = _hours(projection, source, basis_unit_us, basis_quantity)
    codes, late = _risk_codes(
        us_to_datetime(start_us),
        us_to_datetime(end_us),
        projection,
        hours,
        now,
    )
    has_reports = bool(projection.reports)
    has_gap = has_reports and projection.data_quality != "complete"
    active: Optional[bool] = True if codes else None if has_gap else False
    return ActualRiskAssessment(
        operation_identity=(
            operation["id"],
            operation["op_code"],
            operation["seq"],
            operation["piece_id"],
            operation["source"],
        ),
        target_quantity=projection.target_quantity,
        target_basis=projection.target_basis,
        known_completed_quantity=projection.known_completed_quantity,
        unknown_record_count=projection.unknown_record_count,
        execution_state=projection.execution_state,
        completion_basis=projection.completion_basis,
        first_actual_start=projection.first_actual_start,
        confirmed_finish=projection.confirmed_finish,
        data_quality=projection.data_quality,
        data_gaps=tuple(projection.data_gaps),
        hours=hours,
        risk_codes=codes,
        finish_deviation_minutes=late,
        report_revisions=tuple((row.report_ref, row.revision_ref) for row in projection.reports),
        active=active,
    )


def project_actual_assessment(assessment: ActualRiskAssessment, task, raw_task):
    """Project an immutable ``ActualRiskAssessment`` into the public observation DTO and exact write guard."""
    subject = task["batch_id"] + " · " + task["process_label"]
    gap = assessment.evaluation_gap(task["task_ref"], subject)
    source = {
        "kind": "execution_projection",
        "plan_ref": task["plan_ref"],
        "task_ref": task["task_ref"],
        "operation_ref": task["operation_ref"],
        "batch_id": task["batch_id"],
        "planned_start": task["start"],
        "planned_end": task["end"],
        "execution_state": assessment.execution_state,
        "completion_basis": assessment.completion_basis,
        "confirmed_finish": assessment.confirmed_finish,
        "first_actual_start": assessment.first_actual_start,
        "data_quality": assessment.data_quality,
        "data_gaps": clone_json(list(assessment.data_gaps)),
        "hours": assessment.hours.to_dict(),
        "finish_deviation_minutes": assessment.finish_deviation_minutes,
        "risk_codes": list(assessment.risk_codes),
        "report_refs": [ref for ref, _rev in assessment.report_revisions],
    }
    source_revision = {
        "operation": list(assessment.operation_identity),
        "basis_unit_us": raw_task["basis_unit_us"],
        "basis_quantity": raw_task["basis_quantity"],
        "target_quantity": assessment.target_quantity,
        "target_basis": assessment.target_basis,
        "known_completed_quantity": assessment.known_completed_quantity,
        "unknown_record_count": assessment.unknown_record_count,
        "report_revisions": [[ref, rev] for ref, rev in assessment.report_revisions],
    }
    item = observation(
        "actual",
        task["task_ref"],
        subject,
        source,
        assessment.active,
        assessment.risk_codes[0] if assessment.risk_codes else gap["code"] if gap is not None else "no_deviation",
        _message(
            assessment.risk_codes,
            gap,
            has_reports=bool(assessment.report_revisions),
            execution_state=assessment.execution_state,
        ),
        source_revision,
        evaluation_gap=gap,
    )
    return item, assessment.active is None


def project_actual_operation(execution_facts, now, task, raw_task):
    assessment = evaluate_actual_operation(
        execution_facts,
        now,
        operation_ref=task["operation_ref"],
        source=raw_task["source"],
        start_us=raw_task["start_us"],
        end_us=raw_task["end_us"],
        basis_unit_us=raw_task["basis_unit_us"],
        basis_quantity=raw_task["basis_quantity"],
    )
    return project_actual_assessment(assessment, task, raw_task)


def assessed_count(facts):
    """``actual()`` 的行数：执行视图按已装配的在用计划基准任务计数，非执行视图按同快照窄查基准计数。"""
    if facts.execution_facts is not None:
        return len(facts.planned_tasks)
    if facts.plan_state != "loaded":
        return 0
    return facts.planned_basis_count


def actual(facts):
    """当前正式计划在用任务的报工评估（``DashboardFacts.planned_tasks`` 只含在用任务），每道一行。"""
    items, unknown = [], 0
    if facts.execution_facts is not None:
        for task, raw_task in zip(facts.planned_tasks, facts.planned_task_rows):
            item, undetermined = project_actual_operation(facts.execution_facts, facts.now, task, raw_task)
            items.append(item)
            unknown += undetermined
    if facts.plan_state != "loaded":
        return items, category(facts.plan_state, issues=facts.plan_issues)
    return items, category("loaded" if items else "no_data", assessed=len(items) - unknown, unknown=unknown)
