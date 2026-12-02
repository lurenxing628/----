"""Risk classification consumes the execution ledger, never another report store."""

from fractions import Fraction

from core.models.hours import hours_product, public_hours, sum_hours
from core.models.workbench_execution import ExecutionProjection
from core.services.execution.ledger_reader import project_loaded_operation_with_task_refs
from core.services.workbench.facts.execution_values import minutes
from core.shared.local_datetime import us_to_datetime

from .projection import category, observation


def _reported_hours(projection: ExecutionProjection):
    """The operation's reported hours, evaluated only once its reports are complete."""
    if (
        projection.completion_basis == "complete_reports"
        and projection.records_complete
        and projection.data_quality == "complete"
    ):
        return sum_hours(row.effective_processing_hours for row in projection.reports).total
    return None


def _hours(projection: ExecutionProjection, operation):
    target = projection.target_quantity
    total = _reported_hours(projection)
    if operation["source"] == "external":
        # 外协按外协周期交付，没有单件工时定额，不做超耗评估；晚完工、待反馈照常判断。
        return {
            "effective_processing_hours": public_hours(total),
            "quota_processing_hours": None,
            "overrun": None,
            "basis": "not_currently_evaluated",
            "setup_or_elapsed_hours_included": False,
        }
    quota = (
        hours_product(operation["unit_hours"], target)
        if operation["unit_hours"] is not None and target is not None
        else None
    )
    return {
        "effective_processing_hours": public_hours(total),
        "quota_processing_hours": public_hours(quota),
        # 超过定额 120% 算超耗；精确有理数比较，恰好 120% 不算。
        "overrun": Fraction(total) * 5 > Fraction(quota) * 6 if total is not None and quota is not None else None,
        "basis": "complete_report_processing_hours_vs_operation_unit_hours_times_target",
        "setup_or_elapsed_hours_included": False,
    }


def _risk_codes(task, planned_end, projection: ExecutionProjection, hours, now_iso):
    late = minutes(planned_end, projection.confirmed_finish)
    missing = (
        task["start"] <= now_iso
        and projection.first_actual_start is None
        and projection.execution_state != "complete"
    )
    codes = []
    if missing:
        codes.append("feedback_pending")
    if late is not None and late > 10:
        codes.append("finish_late")
    if hours["overrun"]:
        codes.append("processing_hours_overrun")
    return codes, missing, late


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


def _uncertain(projection: ExecutionProjection, operation, hours):
    if projection.data_quality == "invalid":
        return True
    if not projection.reports:
        return False
    if operation["source"] == "external":
        # 外协不按工时评估：确认完工才算评估过；未完工和自制一样算还评估不全（超期未回厂由外协风险跟进）。
        return projection.execution_state != "complete"
    return hours["overrun"] is None


def _operation(facts, task, raw_task, p: ExecutionProjection, now_iso):
    operation = facts.execution_facts["operations"][task["operation_ref"]]
    hours = _hours(p, operation)
    codes, missing, late = _risk_codes(task, us_to_datetime(raw_task["end_us"]), p, hours, now_iso)
    uncertain = _uncertain(p, operation, hours)
    active = True if codes else None if uncertain else False
    source = _source(task, p, hours, codes, late)
    source_revision = {
        "operation": [
            operation["id"],
            operation["op_code"],
            operation["seq"],
            operation["piece_id"],
            operation["source"],
            operation["setup_hours"],
            operation["unit_hours"],
        ],
        "target_quantity": p.target_quantity,
        "target_basis": p.target_basis,
        "known_completed_quantity": p.known_completed_quantity,
        "unknown_record_count": p.unknown_record_count,
        "report_revisions": [[row.report_ref, row.revision_ref] for row in p.reports],
    }
    item = observation(
        "actual",
        task["task_ref"],
        task["batch_id"] + " · " + task["process_label"],
        source,
        active,
        codes[0] if codes else "execution_unknown" if uncertain else "no_deviation",
        (
            "暂无报工记录。"
            if missing
            else "报工记录显示有偏差或异常。"
            if codes
            else "报工或有效工时的数据不够，还评估不全。"
            if uncertain
            else "已读取报工记录，这次检查没发现偏差。"
        ),
        source_revision,
    )
    return item, uncertain


def assessed_count(facts):
    """``actual()`` 的行数：执行视图按已装配的计划基准任务计数，非执行视图按同快照窄查基准计数。"""
    if facts.execution_facts is not None:
        return len(facts.planned_tasks)
    if facts.plan_state != "loaded":
        return 0
    return facts.planned_basis_count


def actual(facts):
    items, unknown = [], 0
    if facts.execution_facts is not None:
        now_iso = facts.now.isoformat(timespec="seconds")
        for task, raw_task in zip(facts.planned_tasks, facts.planned_task_rows):
            projection = project_loaded_operation_with_task_refs(
                facts.execution_facts, task["operation_ref"], task["task_ref"], task["task_ref"]
            )
            item, uncertain = _operation(facts, task, raw_task, projection, now_iso)
            items.append(item)
            unknown += uncertain
    if facts.plan_state != "loaded":
        return items, category(facts.plan_state, issues=facts.plan_issues)
    return items, category("loaded" if items else "no_data", assessed=len(items) - unknown, unknown=unknown)
