"""Risk classification consumes the execution ledger, never another report store."""

from fractions import Fraction
from typing import Any, Dict, List, NamedTuple, Optional

from core.models.duration import HOUR_US, us_to_hours
from core.models.hours import public_hours, sum_hours
from core.models.workbench_execution import ExecutionProjection
from core.models.workbench_execution_input import processing_hours_apply
from core.services.execution.ledger_reader import project_loaded_operation
from core.services.workbench.facts.execution_values import minutes
from core.shared.local_datetime import us_to_datetime

from .projection import category, observation


def _hours(projection: ExecutionProjection, raw_task):
    if not processing_hours_apply(raw_task["source"]):
        # 外协按外协周期交付，不填有效工时、没有单件工时定额，不做超耗评估；晚完工、超期未结案、待反馈照常判断。
        return {
            "effective_processing_hours": None,
            "known_effective_processing_hours": None,
            "unknown_hour_reports": 0,
            "quota_processing_hours": None,
            "overrun": None,
            "basis": "not_currently_evaluated",
            "setup_or_elapsed_hours_included": False,
        }
    # 正式发布计划任务经 official_persistence 冻结整数 quantity 与自制非空 unit_us：定额是整数微秒。
    quota_us = raw_task["basis_unit_us"] * raw_task["basis_quantity"]
    if not projection.reports:
        return {
            "effective_processing_hours": None,
            "known_effective_processing_hours": None,
            "unknown_hour_reports": 0,
            "quota_processing_hours": us_to_hours(quota_us),
            "overrun": None,
            "basis": "reported_processing_hours_vs_frozen_plan_quota",
            "setup_or_elapsed_hours_included": False,
        }
    totals = sum_hours(row.effective_processing_hours for row in projection.reports)
    known = totals.known
    # 超过计划冻结定额 120% 即在制当场确认超耗；精确有理数比较，恰好 120% 不算。
    # 完整总工时始终保持 HourTotals.total：存在待补工时报工时绝不把部分已知小计伪装成完整总工时。
    known_exceeds = known is not None and Fraction(known) * HOUR_US * 5 > quota_us * 6
    if known_exceeds:
        overrun = True
    elif totals.unknown == 0:
        overrun = False
    else:
        overrun = None
    return {
        "effective_processing_hours": public_hours(totals.total),
        "known_effective_processing_hours": public_hours(known),
        "unknown_hour_reports": totals.unknown,
        "quota_processing_hours": us_to_hours(quota_us),
        "overrun": overrun,
        "basis": "reported_processing_hours_vs_frozen_plan_quota",
        "setup_or_elapsed_hours_included": False,
    }


def _risk_codes(planned_start, planned_end, projection: ExecutionProjection, hours, now):
    late = minutes(planned_end, projection.confirmed_finish)
    codes = []
    if not projection.reports:
        if planned_start <= now:
            codes.append("feedback_pending")
        return codes, late
    if planned_end < now and projection.execution_state != "complete":
        codes.append("unclosed_past_planned_end")
    if late is not None and late > 10:
        codes.append("finish_late")
    if hours["overrun"] is True:
        codes.append("processing_hours_overrun")
    return codes, late


def _source(task, p: ExecutionProjection, hours, codes, late):
    return {
        "kind": "execution_projection",
        "plan_ref": task["plan_ref"],
        "task_ref": task["task_ref"],
        "operation_ref": task["operation_ref"],
        "batch_id": task["batch_id"],
        "planned_start": task["start"],
        "planned_end": task["end"],
        "execution_state": p.execution_state,
        "completion_basis": p.completion_basis,
        "confirmed_finish": p.confirmed_finish,
        "first_actual_start": p.first_actual_start,
        "data_quality": p.data_quality,
        "data_gaps": p.data_gaps,
        "hours": hours,
        "finish_deviation_minutes": late,
        "risk_codes": codes,
        "report_refs": [row.report_ref for row in p.reports],
    }


def _evaluation_gap(task, subject, projection: ExecutionProjection):
    if not projection.reports:
        return None
    if projection.data_quality == "invalid":
        return {
            "source_ref": task["task_ref"],
            "subject": subject,
            "code": "execution_data_invalid",
            "message": projection.data_gaps[0]["message"],
        }
    if projection.data_quality != "complete":
        return {
            "source_ref": task["task_ref"],
            "subject": subject,
            "code": "execution_report_incomplete",
            "message": "存在未填齐的报工记录，部分偏差暂时无法完整核算。",
        }
    return None


def _message(codes, gap, projection: ExecutionProjection):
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
    if not projection.reports:
        return "尚未到计划开工时间，暂无报工记录。"
    if projection.execution_state != "complete":
        return "在制报工正常，目前未发现偏差。"
    return "已读取报工记录，这次检查没发现偏差。"


class ActualEvaluation(NamedTuple):
    projection: ExecutionProjection
    subject: str
    hours: Dict[str, Any]
    codes: List[str]
    late: Optional[int]
    gap: Optional[Dict[str, Any]]
    active: Optional[bool]


def evaluate_actual_operation(execution_facts, now, task, raw_task) -> ActualEvaluation:
    """Single primitive for actual-execution risk evaluation shared by board listing and full projection."""
    projection = project_loaded_operation(execution_facts, task["operation_ref"])
    subject = task["batch_id"] + " · " + task["process_label"]
    hours = _hours(projection, raw_task)
    codes, late = _risk_codes(
        us_to_datetime(raw_task["start_us"]),
        us_to_datetime(raw_task["end_us"]),
        projection,
        hours,
        now,
    )
    gap = _evaluation_gap(task, subject, projection)
    active = True if codes else None if gap is not None else False
    return ActualEvaluation(projection, subject, hours, codes, late, gap, active)


def project_actual_operation(execution_facts, now, task, raw_task):
    ev = evaluate_actual_operation(execution_facts, now, task, raw_task)
    p = ev.projection
    operation = execution_facts["operations"][task["operation_ref"]]
    source = _source(task, p, ev.hours, ev.codes, ev.late)
    source_revision = {
        "operation": [
            operation["id"],
            operation["op_code"],
            operation["seq"],
            operation["piece_id"],
            operation["source"],
        ],
        "basis_unit_us": raw_task["basis_unit_us"],
        "basis_quantity": raw_task["basis_quantity"],
        "target_quantity": p.target_quantity,
        "target_basis": p.target_basis,
        "known_completed_quantity": p.known_completed_quantity,
        "unknown_record_count": p.unknown_record_count,
        "report_revisions": [[row.report_ref, row.revision_ref] for row in p.reports],
    }
    item = observation(
        "actual",
        task["task_ref"],
        ev.subject,
        source,
        ev.active,
        ev.codes[0] if ev.codes else ev.gap["code"] if ev.gap is not None else "no_deviation",
        _message(ev.codes, ev.gap, p),
        source_revision,
        evaluation_gap=ev.gap,
    )
    return item, ev.active is None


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
