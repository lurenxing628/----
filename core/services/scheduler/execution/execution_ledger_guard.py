"""Preserve actual execution across plan versions: single disposition entry for completed, continuation, and paused."""

from datetime import datetime
from typing import AbstractSet, Any, Dict, List, Optional, Tuple

from core.errors import AppError, ErrorCode
from core.models.enums import SourceType
from core.models.schedule_arrangement import is_point_work
from core.services.execution.projection import (
    ParsedReportSegment,
    ReportTimeline,
    actual_period,
    execution_report_timeline,
)

_STATUSES = {
    "unreported": "not_started",
    "started": "processing",
    "partial": "processing",
    "complete": "completed",
}
# 已完工工序的执行不能沿用成窗口内排程种子时的说明；排产受理（``ensure_ledger_execution_schedulable``）与排产检查共用。
LEDGER_SEED_UNREPRESENTABLE_MESSAGE = (
    "已完工工序的报工起止时间相同（零工时工序除外）、零工时工序的报工时间不一致，或实际资源不可用，无法直接沿用为本次排产的已有安排。"
    "请到现场记录核对报工起止时间，或将排产开始日期调到该批次完工之后。"
)
WIP_ETA_EXPIRED_CODE = "wip_eta_expired"
WIP_ETA_EXPIRED_MESSAGE = "预计完工已过，请到现场填预计完工或登记暂停。"
PAUSED_REMAINING_UNKNOWN_CODE = "paused_remaining_quantity_unknown"
PAUSED_REMAINING_UNKNOWN_MESSAGE = "暂停的工序剩余数量未知，请先补齐报工数量。"
PAUSED_ZERO_REMAINING_REASON = "paused_zero_remaining_quantity"
PAUSED_ZERO_REMAINING_MESSAGE = (
    "暂停的工序已完成全部计划件数（剩余数量为 0），无法安排剩余加工。"
    "请到现场记录补齐完工时间或有效工时完成报工，或先更正完成数量。"
)
EXTERNAL_EXECUTION_INCOMPLETE_CODE = "external_execution_incomplete"


def paused_remaining_reason(remaining_quantity: Optional[int]) -> Optional[str]:
    """暂停工序剩余数量的受阻原因：未知、为零或可排（None）。"""
    if remaining_quantity is None:
        return PAUSED_REMAINING_UNKNOWN_CODE
    if remaining_quantity == 0:
        return PAUSED_ZERO_REMAINING_REASON
    return None


def wip_blocker(reasons: Tuple[str, ...]) -> Optional[Tuple[str, str]]:
    """受阻原因 ``reasons`` 里在制专属的 ``(公开阻断码, 阻断文案)``，没有时为 None。"""
    if WIP_ETA_EXPIRED_CODE in reasons:
        return WIP_ETA_EXPIRED_CODE, WIP_ETA_EXPIRED_MESSAGE
    if PAUSED_REMAINING_UNKNOWN_CODE in reasons:
        return PAUSED_REMAINING_UNKNOWN_CODE, PAUSED_REMAINING_UNKNOWN_MESSAGE
    if PAUSED_ZERO_REMAINING_REASON in reasons:
        return "execution_review_required", PAUSED_ZERO_REMAINING_MESSAGE
    return None


def protection_blocker_code(reasons: Tuple[str, ...], *, merged_external: bool) -> str:
    """已报工但执行不能沿用的工序的阻断码，排产检查、排产受理与候选采用同一口径：在制专属码优先
    （``wip_blocker``）；其余按 ``merged_external``（这道工序在合并外协组里）报合并外协组报工待核对，只阻断本工序，
    同组已证成员照常推出周期；不在组里的报报工待核对。"""
    blocker = wip_blocker(reasons)
    if blocker is not None:
        return blocker[0]
    if merged_external:
        return "execution_ledger_requires_reconciliation"
    return "execution_review_required"


def protection_blocker_message(state: Optional[str], reasons: Tuple[str, ...]) -> str:
    """排产检查与受理守卫共用的阻断文案，单一事实源。"""
    blocker = wip_blocker(reasons)
    if blocker is not None:
        return blocker[1]
    if state == "complete":
        return LEDGER_SEED_UNREPRESENTABLE_MESSAGE
    if EXTERNAL_EXECUTION_INCOMPLETE_CODE in reasons:
        return "外协工序已有报工但尚未报齐完工，暂不能重排。请先到现场记录补齐完工报工。"
    return "工序的报工记录不完整、存在冲突或实际资源不可用，暂不能重排。请先到现场记录补齐或核对报工。"


def _resource_id(ref, resources, kind, reasons):
    if ref is None:
        reasons.append("execution_ledger_actual_resource_missing_or_multiple")
        return None
    resource = resources.get(ref)
    if not resource or resource["kind"] != kind or not resource["available"]:
        reasons.append("execution_ledger_actual_resource_unavailable")
        return None
    return resource["business_code"]


def _actual_intervals(
    reasons: List[str],
    segments: Tuple[ParsedReportSegment, ...],
    *,
    is_point: bool,
    valid_open_ref: Optional[str],
):
    intervals = []
    for seg in segments:
        if valid_open_ref is not None and seg.report.report_ref == valid_open_ref:
            continue
        valid_point = is_point and seg.is_point and seg.report.effective_processing_hours == 0
        if seg.start is None or seg.end is None or (seg.end <= seg.start and not valid_point):
            reasons.append("execution_ledger_actual_interval_missing")
        else:
            intervals.append((seg.start, seg.end))
    return tuple(intervals)


def _protection_gaps(projection, reasons, *, status: str, source: str, valid_open_ref: Optional[str]) -> None:
    """台账数据缺口与外协未报齐记入 ``reasons``；唯一合法开放段（``valid_open_ref``）缺完工项不算缺口。"""
    if projection.data_quality == "invalid" or not projection.records_complete:
        for item in projection.data_gaps:
            # 每条 ``report_fields_missing`` 缺口都带它所属报工的 ``report_ref``（``totals.report_totals``）。
            if item["code"] == "report_fields_missing" and item["report_ref"] == valid_open_ref:
                continue
            reasons.append(item["code"])
    if status != "completed" and source == SourceType.EXTERNAL.value:
        reasons.append(EXTERNAL_EXECUTION_INCOMPLETE_CODE)


def _check_protected_intervals(
    status: str,
    reasons: List[str],
    timeline: ReportTimeline,
    *,
    is_point: bool,
    valid_open_ref: Optional[str],
) -> None:
    """已完工工序的实际时段能否作为排程种子：正时长段之间可以留空，互不重叠由报工写入保证（``overlapping_segments``）；
    零工时工序的点报工须落在首段开始到末段结束之间，只有点报工时须全在同一瞬间。"""
    intervals = _actual_intervals(reasons, timeline.segments, is_point=is_point, valid_open_ref=valid_open_ref)
    if status != "completed":
        return
    positive = timeline.positive_segments
    if positive:
        # 正时长段按开始排序且互不重叠，首段开始到末段结束就是全部实际时段的跨度。
        start_bound, end_bound = positive[0].start, positive[-1].end
        unrepresentable = any(start < start_bound or end > end_bound for start, end in intervals)
    else:
        unrepresentable = not intervals or len(set(intervals)) > 1
    if unrepresentable:
        reasons.append("execution_ledger_intervals_not_representable")


def _actual_resources(
    projection,
    resources,
    *,
    source: str,
    reasons: List[str],
    timeline: ReportTimeline,
):
    machine, operator, frozen_segments = None, None, ()
    if source != SourceType.INTERNAL.value:
        return machine, operator, frozen_segments
    machine_codes = {
        ref: _resource_id(ref, resources, "machine", reasons)
        for ref in {report.actual_machine_ref for report in projection.reports}
    }
    operator_codes = {
        ref: _resource_id(ref, resources, "operator", reasons)
        for ref in {report.actual_operator_ref for report in projection.reports}
    }
    machine_ref, operator_ref = timeline.actual_resources
    machine = machine_codes[machine_ref]
    operator = operator_codes[operator_ref]
    raw_segments = [
        (
            seg.start,
            seg.end,
            machine_codes[seg.actual_machine_ref],
            operator_codes[seg.actual_operator_ref],
            seg.report_ref,
        )
        for seg in timeline.history_segments
    ]
    if raw_segments and all(
        machine_id is not None and operator_id is not None for _, _, machine_id, operator_id, _ in raw_segments
    ):
        frozen_segments = tuple(raw_segments)
    return machine, operator, frozen_segments


def ledger_fact_changes(
    projection,
    resources,
    *,
    source: str,
    setup_us,
    unit_us,
    planned_end: Optional[datetime],
    evaluated_at: datetime,
) -> Optional[Dict[str, Any]]:
    """唯一执行处置入口：把一道已报工工序归约为 completed / continuation / paused 或受阻原因。

    ``evaluated_at`` 是调用方传入的受理或预检墙钟（本地无时区 ``datetime``），绝不取排产起日。
    """
    if not projection.reports:
        return None
    is_point = is_point_work(source, setup_us, unit_us, projection.target_quantity)
    reasons: List[str] = []
    timeline = execution_report_timeline(projection)
    positive = timeline.positive_segments
    first_start, confirmed_finish = actual_period(projection)
    status = _STATUSES[projection.execution_state]
    valid_open = timeline.open_segment if status == "processing" and source == SourceType.INTERNAL.value else None
    valid_open_ref = None if valid_open is None else valid_open.report.report_ref
    _protection_gaps(projection, reasons, status=status, source=source, valid_open_ref=valid_open_ref)
    _check_protected_intervals(status, reasons, timeline, is_point=is_point, valid_open_ref=valid_open_ref)
    machine, operator, frozen_segments = _actual_resources(
        projection,
        resources,
        source=source,
        reasons=reasons,
        timeline=timeline,
    )

    disposition_kind: Optional[str] = None
    continuation_tail_start: Optional[datetime] = None
    continuation_eta: Optional[datetime] = None
    pause_release_at: Optional[datetime] = None
    slot_quantity: Optional[int] = None
    entry_report_ref: Optional[str] = None
    exit_report_ref: Optional[str] = None

    if status == "completed":
        anchor_segments = positive or timeline.segments
        entry_report_ref = anchor_segments[0].report.report_ref
        exit_report_ref = anchor_segments[-1].report.report_ref
        if not reasons:
            disposition_kind = "completed"
    elif source == SourceType.INTERNAL.value and timeline.paused_at is not None:
        paused_at = timeline.paused_at
        last_history_end = max((seg[1] for seg in frozen_segments), default=None)
        pause_release_at = paused_at if last_history_end is None else max(paused_at, last_history_end)
        paused_reason = paused_remaining_reason(projection.remaining_quantity)
        if paused_reason is not None:
            reasons.append(paused_reason)
        if not reasons:
            disposition_kind = "paused"
            slot_quantity = projection.remaining_quantity
    elif source == SourceType.INTERNAL.value:
        if not reasons:
            tail_start: Optional[datetime] = (
                valid_open.start if valid_open is not None else (positive[-1].end if positive else None)
            )
            eta: Optional[datetime] = (
                datetime.fromisoformat(projection.finish_estimate)
                if projection.finish_estimate is not None
                else planned_end
            )
            if eta is None or eta <= evaluated_at or (tail_start is not None and eta <= tail_start):
                reasons.append(WIP_ETA_EXPIRED_CODE)
            elif tail_start is None:
                reasons.append("execution_ledger_actual_interval_missing")
            if not reasons:
                disposition_kind = "continuation"
                continuation_tail_start = tail_start
                continuation_eta = eta

    return {
        "actual_start_time": first_start,
        "actual_end_time": confirmed_finish,
        "actual_machine_id": machine,
        "actual_operator_id": operator,
        "ledger_operation_ref": projection.operation_ref,
        "ledger_execution_state": projection.execution_state,
        "remaining_quantity": projection.remaining_quantity,
        "execution_protection_reasons": tuple(dict.fromkeys(reasons)),
        "entry_report_ref": entry_report_ref,
        "exit_report_ref": exit_report_ref,
        "execution_frozen_segments": frozen_segments,
        "disposition_kind": disposition_kind,
        "continuation_tail_start": continuation_tail_start,
        "continuation_eta": continuation_eta,
        "pause_release_at": pause_release_at,
        "slot_quantity": slot_quantity,
        "first_actual_start": timeline.first_actual_start,
        "open_pause_ref": timeline.open_pause_ref,
        "continuation_report_ref": valid_open_ref if disposition_kind == "continuation" else None,
    }


def cached_ledger_fact_changes(
    ledger_scope,
    projection,
    resources,
    *,
    source: str,
    setup_us,
    unit_us,
    planned_end: Optional[datetime],
    evaluated_at: datetime,
):
    """同一只读台账快照内按 (operation_ref, source, setup_us, unit_us, planned_end, evaluated_at) 归约一次。"""
    key = (projection.operation_ref, source, setup_us, unit_us, planned_end, evaluated_at)
    cache = ledger_scope.fact_changes
    if key in cache:
        return cache[key]
    result = ledger_fact_changes(
        projection,
        resources,
        source=source,
        setup_us=setup_us,
        unit_us=unit_us,
        planned_end=planned_end,
        evaluated_at=evaluated_at,
    )
    cache[key] = result
    return result


def _raise_reconciliation(blocked_items: List[Dict[str, Any]]):
    first = blocked_items[0]
    raise AppError(
        ErrorCode.SCHEDULE_CONFLICT,
        first["message"],
        details={
            "reason": "execution_ledger_requires_reconciliation",
            "op_id": first["op_id"],
            "execution_state": first["execution_state"],
            "data_gaps": first["data_gaps"],
            "remaining_quantity": first["remaining_quantity"],
            "blocked_items": blocked_items,
        },
    )


def ledger_execution_blocked(fact) -> bool:
    """这道工序已有台账报工，但它的执行不能沿用成重排处置（``ledger_fact_changes`` 交出的
    ``execution_protection_reasons``）。没有报工的工序没有保护原因。"""
    return bool(fact.execution_protection_reasons)


def ensure_ledger_execution_schedulable(facts, *, merged_external_op_ids: AbstractSet[int]) -> None:
    """按工序主键顺序收集全部 ``ledger_execution_blocked`` 工序；任一受阻即拒绝重排并交付全部明细。
    ``merged_external_op_ids`` 是本次工序里合并外协组成员的工序主键，它们的明细与排产检查同码。"""
    blocked_items = [
        {
            "op_id": op_id,
            "code": protection_blocker_code(
                fact.execution_protection_reasons, merged_external=op_id in merged_external_op_ids
            ),
            "message": protection_blocker_message(fact.ledger_execution_state, fact.execution_protection_reasons),
            "execution_state": fact.ledger_execution_state,
            "data_gaps": list(fact.execution_protection_reasons),
            "remaining_quantity": fact.remaining_quantity,
        }
        for op_id, fact in sorted(facts.items())
        if ledger_execution_blocked(fact)
    ]
    if blocked_items:
        _raise_reconciliation(blocked_items)
