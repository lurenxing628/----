"""Preserve actual execution across plan versions."""

from core.algorithm_contracts.schedule_point_evidence import is_point_work
from core.errors import AppError, ErrorCode
from core.models.enums import SourceType
from core.services.execution.projection import (
    actual_period,
    occupied_segments,
    report_segments,
)

_STATUSES = {"unreported": "not_started", "started": "processing", "partial": "processing",
             "complete": "completed"}


def _resource_id(ref, resources, kind, reasons):
    if ref is None:
        reasons.append("execution_ledger_actual_resource_missing_or_multiple")
        return None
    resource = resources.get(ref)
    if not resource or resource["kind"] != kind or not resource["available"]:
        reasons.append("execution_ledger_actual_resource_unavailable")
        return None
    return resource["business_code"]


def _actual_intervals(reasons, segments, *, is_point):
    intervals = []
    for start, end, report in segments:
        valid_point = is_point and end == start and report.effective_processing_hours == 0
        if start is None or end is None or (end <= start and not valid_point):
            reasons.append("execution_ledger_actual_interval_missing")
        else:
            intervals.append((start, end))
    return tuple(intervals)


def _protected_status(projection, reasons, gap_codes):
    status = _STATUSES[projection.execution_state]
    if projection.data_quality == "invalid" or not projection.records_complete:
        reasons.extend(gap_codes)
    if status != "completed":
        # Only a completed operation's actual execution is carried into a replan; never derive the
        # unfinished part from a plan tail, a quantity ratio, or a zero duration.
        reasons.append("execution_ledger_execution_incomplete")
    return status


def _check_protected_intervals(status, reasons, report_segments, positive, *, is_point) -> None:
    intervals = _actual_intervals(reasons, report_segments, is_point=is_point)
    if status == "completed":
        span = tuple((start, end) for start, end, _ in positive) or intervals
        if not span or any(left[1] != right[0] for left, right in zip(span, span[1:])) or any(
            start < span[0][0] or end > span[-1][1] for start, end in intervals
        ):
            reasons.append("execution_ledger_intervals_not_representable")


def _actual_resources(projection, resources, *, source, reasons, report_segments, positive, include_segments):
    machine, operator, frozen_segments = None, None, ()
    if source == SourceType.INTERNAL.value:
        primary = positive[0][2] if positive else report_segments[0][2]
        machine_codes = {
            ref: _resource_id(ref, resources, "machine", reasons)
            for ref in {report.actual_machine_ref for report in projection.reports}
        }
        operator_codes = {
            ref: _resource_id(ref, resources, "operator", reasons)
            for ref in {report.actual_operator_ref for report in projection.reports}
        }
        machine = machine_codes[primary.actual_machine_ref]
        operator = operator_codes[primary.actual_operator_ref]
        if include_segments and positive:
            resolved = tuple(
                (
                    start,
                    end,
                    machine_codes[report.actual_machine_ref],
                    operator_codes[report.actual_operator_ref],
                    report.report_ref,
                )
                for start, end, report in positive
            )
            if all(
                machine_id is not None and operator_id is not None
                for _, _, machine_id, operator_id, _ in resolved
            ):
                frozen_segments = resolved
    return machine, operator, frozen_segments


def ledger_fact_changes(projection, resources, *, source, setup_hours, unit_hours):
    if not projection.reports:
        return None
    gap_codes = [gap["code"] for gap in projection.data_gaps]
    is_point = is_point_work(source, setup_hours, unit_hours, projection.target_quantity)
    reasons = []
    status = _protected_status(projection, reasons, gap_codes)
    segments = report_segments(projection)
    positive = occupied_segments(projection)
    first_start, confirmed_finish = actual_period(projection)
    _check_protected_intervals(status, reasons, segments, positive, is_point=is_point)
    include_segments = status == "completed"
    machine, operator, frozen_segments = _actual_resources(
        projection,
        resources,
        source=source,
        reasons=reasons,
        report_segments=segments,
        positive=positive,
        include_segments=include_segments,
    )
    anchor_segments = (positive or segments) if include_segments else ()
    entry_report_ref = anchor_segments[0][2].report_ref if anchor_segments else None
    exit_report_ref = anchor_segments[-1][2].report_ref if anchor_segments else None
    return {"actual_status": status, "actual_start_time": first_start,
            "actual_end_time": confirmed_finish, "actual_machine_id": machine,
            "actual_operator_id": operator, "ledger_operation_ref": projection.operation_ref,
            "ledger_execution_state": projection.execution_state, "remaining_quantity": projection.remaining_quantity,
            "execution_protection_reasons": tuple(dict.fromkeys(reasons)),
            "entry_report_ref": entry_report_ref,
            "exit_report_ref": exit_report_ref,
            "execution_frozen_segments": frozen_segments}


def cached_ledger_fact_changes(ledger_scope, projection, resources, *, source, setup_hours, unit_hours):
    """同一只读台账快照内按 (operation_ref, source, setup_hours, unit_hours) 归约一次执行事实变更。"""
    key = (projection.operation_ref, source, setup_hours, unit_hours)
    cache = ledger_scope.fact_changes
    if key in cache:
        return cache[key]
    result = ledger_fact_changes(
        projection,
        resources,
        source=source,
        setup_hours=setup_hours,
        unit_hours=unit_hours,
    )
    cache[key] = result
    return result


def _raise_reconciliation(op_id, state, remaining_quantity, reasons):
    message = (
        "已完工工序的报工起止时间相同、时段不连续或实际资源不可用，无法作为本次窗口内的排程种子，暂不能重排。"
        "请到现场记录核对报工起止时间，或将排产开始日期调到该批次完工之后；本次没有写入排程。"
        if state == "complete"
        else "工序已有真实报工，但工序尚未完工或执行资料不完整，暂不能重排。请先补齐或核对报工；本次没有写入排程。"
    )
    raise AppError(ErrorCode.SCHEDULE_CONFLICT, message,
                   details={"reason": "execution_ledger_requires_reconciliation", "op_id": op_id,
                            "execution_state": state, "data_gaps": list(reasons),
                            "remaining_quantity": remaining_quantity})


def ensure_ledger_execution_schedulable(facts):
    for op_id, fact in sorted(facts.items()):
        if fact.ledger_operation_ref is None:
            continue
        if fact.execution_protection_reasons:
            _raise_reconciliation(
                op_id,
                fact.ledger_execution_state,
                fact.remaining_quantity,
                fact.execution_protection_reasons,
            )
