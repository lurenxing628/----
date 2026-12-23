"""The only execution aggregation, shared by reads, previews and command guards."""

from dataclasses import dataclass
from datetime import datetime
from itertools import islice
from operator import attrgetter
from typing import Any, Dict, FrozenSet, Iterable, Iterator, List, Mapping, NamedTuple, Optional, Tuple, TypeVar

from core.models.hours import stored_hours
from core.models.workbench_execution import ExecutionProjection, OperationOpenPause, ProductionReport
from core.models.workbench_execution_input import REPORT_FIELDS, reject

from .quality import classify_quality, operation_target
from .totals import quantity_consistency, report_totals

_REPORT_CONTENT_READER = attrgetter(*REPORT_FIELDS)


def projection_resource_refs(projection: ExecutionProjection) -> FrozenSet[str]:
    """Every machine and operator the projection's effective reports record."""
    machines, operators = retained_resource_refs(projection)
    return machines | operators


def _projection_cache(projection: ExecutionProjection) -> dict:
    return projection.__dict__["_cache"]


def _parsed_times(projection: ExecutionProjection) -> dict:
    cache = _projection_cache(projection)
    by_text = cache.get("parsed_times")
    if by_text is None:
        by_text = {}
        for report in projection.reports:
            for value in (report.actual_start, report.actual_end):
                if value is not None and value not in by_text:
                    by_text[value] = datetime.fromisoformat(value)
        cache["parsed_times"] = by_text
    return by_text


def actual_period(projection: ExecutionProjection) -> Tuple[Optional[datetime], Optional[datetime]]:
    cache = _projection_cache(projection)
    cached = cache.get("actual_period")
    if cached is None:
        # 解析过时间的 report_segments / actual_period_basis 已顺带写好这里，未命中时还没有解析缓存可借。
        cached = (
            None if projection.first_actual_start is None else datetime.fromisoformat(projection.first_actual_start),
            None if projection.confirmed_finish is None else datetime.fromisoformat(projection.confirmed_finish),
        )
        cache["actual_period"] = cached
    return cached


def report_segments(projection: ExecutionProjection):
    """Each report with its parsed actual start and end, ordered chronologically without merging."""
    cache = _projection_cache(projection)
    cached = cache.get("report_segments")
    if cached is None:
        by_text = _parsed_times(projection)
        cached = tuple(
            sorted(
                (
                    (
                        None if report.actual_start is None else by_text[report.actual_start],
                        None if report.actual_end is None else by_text[report.actual_end],
                        report,
                    )
                    for report in projection.reports
                ),
                key=lambda segment: (segment[0] or datetime.min, segment[1] or datetime.min),
            )
        )
        cache["report_segments"] = cached
        if "actual_period" not in cache:
            cache["actual_period"] = (
                None if projection.first_actual_start is None else by_text[projection.first_actual_start],
                None if projection.confirmed_finish is None else by_text[projection.confirmed_finish],
            )
    return cached


_Report = TypeVar("_Report")


def _positive_segments(
    segments: Iterable[Tuple[Optional[datetime], Optional[datetime], _Report]],
) -> Iterator[Tuple[datetime, datetime, _Report]]:
    """Each segment of ``segments`` that occupies time, in order: a segment with an unknown start or end, or whose
    end is not after its start, occupies nothing."""
    return (
        (start, end, report) for start, end, report in segments if start is not None and end is not None and end > start
    )


def occupied_segments(projection: ExecutionProjection) -> Tuple[Tuple[datetime, datetime, ProductionReport], ...]:
    """The projection's occupied ``(start, end, report)`` segments in ``(start, end, report order)`` order.

    ``report_segments`` is already in ``(start, end, report order)`` order, so its positive segments need no re-sort.
    """
    cache = _projection_cache(projection)
    cached = cache.get("occupied_segments")
    if cached is None:
        cached = cache["occupied_segments"] = tuple(_positive_segments(report_segments(projection)))
    return cached


@dataclass(frozen=True)
class ParsedReportSegment:
    """单条有效报工解析后的起止时刻、原记录及点事件标记，供上层各自准入。"""

    start: Optional[datetime]
    end: Optional[datetime]
    report: ProductionReport
    is_point: bool


class PositiveReportSegment(NamedTuple):
    """已结束正时长报工段（``start < end``，起止非空定型）。"""

    start: datetime
    end: datetime
    report: ProductionReport


class OpenReportSegment(NamedTuple):
    """唯一合法开放段（无 ``actual_end``、有 ``actual_start`` 与实际人机、且不早于所有已结束段结束）。"""

    start: datetime
    report: ProductionReport


class TimelineOccupiedSegment(NamedTuple):
    """按未关闭暂停截断后的单段有序正时长历史实占段。"""

    start: datetime
    end: datetime
    actual_machine_ref: Optional[str]
    actual_operator_ref: Optional[str]
    report_ref: str


@dataclass(frozen=True)
class ReportTimeline:
    """一道工序有效报工时间线的唯一事实源。

    ``actual_resources`` 是这道工序当前实际所在的 ``(设备, 人员)`` 永久编号，取自唯一一条主报工：整道完工取首个
    正时长段（没有正时长段取首条报工），未完工依次取最新一条开放报工（已开工、未填完工，缺一侧资源时那一侧照实为
    None）、末个正时长段、末条报工；没有报工时为 ``(None, None)``。台账守卫与试调都只读它。"""

    segments: Tuple[ParsedReportSegment, ...]
    positive_segments: Tuple[PositiveReportSegment, ...]
    open_segment: Optional[OpenReportSegment]
    history_segments: Tuple[TimelineOccupiedSegment, ...]
    first_actual_start: Optional[datetime]
    paused_at: Optional[datetime]
    open_pause_ref: Optional[str]
    actual_resources: Tuple[Optional[str], Optional[str]]


def _primary_report(
    complete: bool,
    parsed: Tuple[ParsedReportSegment, ...],
    positive: Tuple[PositiveReportSegment, ...],
    open_candidates: List[OpenReportSegment],
) -> ProductionReport:
    if complete:
        return positive[0].report if positive else parsed[0].report
    if open_candidates:
        return open_candidates[-1].report
    return positive[-1].report if positive else parsed[-1].report


def execution_report_timeline(projection: ExecutionProjection) -> ReportTimeline:
    """统一解析报工时间线并按投影缓存一次：全部起止记录、唯一合法开放段、暂停截断历史实占段与首段开工时刻。"""
    cache = _projection_cache(projection)
    cached = cache.get("report_timeline")
    if cached is not None:
        return cached

    raw = report_segments(projection)
    parsed = tuple(
        ParsedReportSegment(
            start=start,
            end=end,
            report=report,
            is_point=start is not None and end is not None and end == start,
        )
        for start, end, report in raw
    )
    positive = tuple(
        PositiveReportSegment(start, end, report)
        for start, end, report in raw
        if start is not None and end is not None and end > start
    )

    open_candidates = [
        OpenReportSegment(start, report) for start, end, report in raw if start is not None and end is None
    ]
    open_segment: Optional[OpenReportSegment] = None
    if len(open_candidates) == 1:
        candidate = open_candidates[0]
        if (
            candidate.report.actual_machine_ref is not None
            and candidate.report.actual_operator_ref is not None
            and not any(end is not None and candidate.start < end for _, end, _ in raw)
        ):
            open_segment = candidate

    open_pause = projection.open_pause
    paused_at = None if open_pause is None else datetime.fromisoformat(open_pause.paused_at)
    open_pause_ref = None if open_pause is None else open_pause.pause_ref
    history: List[TimelineOccupiedSegment] = [
        TimelineOccupiedSegment(
            seg.start, seg.end, seg.report.actual_machine_ref, seg.report.actual_operator_ref, seg.report.report_ref
        )
        for seg in positive
    ]
    if paused_at is not None and open_segment is not None and paused_at > open_segment.start:
        history.append(
            TimelineOccupiedSegment(
                open_segment.start,
                paused_at,
                open_segment.report.actual_machine_ref,
                open_segment.report.actual_operator_ref,
                open_segment.report.report_ref,
            )
        )

    first_closed_start = next((start for start, end, _ in raw if start is not None and end is not None), None)
    first_actual_start = (
        first_closed_start if first_closed_start is not None else (None if open_segment is None else open_segment.start)
    )
    actual_resources: Tuple[Optional[str], Optional[str]] = (None, None)
    if parsed:
        primary = _primary_report(projection.execution_state == "complete", parsed, positive, open_candidates)
        actual_resources = (primary.actual_machine_ref, primary.actual_operator_ref)
    timeline = ReportTimeline(
        segments=parsed,
        positive_segments=positive,
        open_segment=open_segment,
        history_segments=tuple(history),
        first_actual_start=first_actual_start,
        paused_at=paused_at,
        open_pause_ref=open_pause_ref,
        actual_resources=actual_resources,
    )
    cache["report_timeline"] = timeline
    return timeline


def overlapping_segments(
    segments: Tuple[Tuple[datetime, datetime, _Report], ...],
) -> Optional[Tuple[Tuple[datetime, datetime, _Report], Tuple[datetime, datetime, _Report]]]:
    """The first adjacent pair ``(left, right)`` of ``segments`` that overlaps (``left`` ends after ``right`` starts),
    or None. Segments that only touch end to start do not overlap; equal spans do.

    ``segments`` is in ``occupied_segments`` order (by start). Comparing neighbours is enough: when segments ``i``
    and ``j > i`` overlap, segment ``i + 1`` starts no later than ``j`` and therefore before ``i`` ends, so ``i`` and
    ``i + 1`` overlap too. Report writing rejects overlap here, so the replan guard can rely on stored reports not
    overlapping.
    """
    return next(((left, right) for left, right in zip(segments, islice(segments, 1, None)) if left[1] > right[0]), None)


def retained_resource_refs(projection: ExecutionProjection) -> Tuple[FrozenSet[str], FrozenSet[str]]:
    cache = _projection_cache(projection)
    cached = cache.get("retained_resource_refs")
    if cached is None:
        machines, operators = set(), set()
        for report in projection.reports:
            if report.actual_machine_ref is not None:
                machines.add(report.actual_machine_ref)
            if report.actual_operator_ref is not None:
                operators.add(report.actual_operator_ref)
        cached = (frozenset(machines), frozenset(operators))
        cache["retained_resource_refs"] = cached
    return cached


def report_resource_segments(
    projection: ExecutionProjection,
) -> Tuple[Tuple[Optional[str], Optional[str], Optional[str], Optional[str]], ...]:
    """各条报工的实际起止与设备人员，按 ``report_segments`` 的实际时间顺序逐条列出，不合并；按投影缓存一次。"""
    cache = _projection_cache(projection)
    cached = cache.get("report_resource_segments")
    if cached is None:
        cached = tuple(
            (report.actual_start, report.actual_end, report.actual_machine_ref, report.actual_operator_ref)
            for _, _, report in report_segments(projection)
        )
        cache["report_resource_segments"] = cached
    return cached


def actual_period_basis(projection: ExecutionProjection):
    """Deduplicate and join adjacent periods; keep overlaps and unknowns visible.

    ``report_segments`` is already in ``(start, end)`` order, so equal periods are adjacent and need no re-sort."""
    cache = _projection_cache(projection)
    cached = cache.get("actual_period_basis")
    if cached is None:
        coverage, unresolved, previous = [], set(), None
        for start, end, _ in report_segments(projection):
            if start is None or end is None or end <= start:
                unresolved.add((start, end))
            elif (start, end) != previous:
                previous = (start, end)
                if coverage and start == coverage[-1][1]:
                    coverage[-1] = (coverage[-1][0], end)
                else:
                    coverage.append((start, end))
        cached = cache["actual_period_basis"] = (tuple(coverage), frozenset(unresolved))
    return cached


def _validate_history_row(sequence, row, previous_ref):
    if (
        row["sequence"] != sequence
        or row["previous_revision_ref"] != previous_ref
        or row["action"] not in (("create",) if sequence == 1 else ("supplement", "correct"))
    ):
        reject("报工来源或更正记录损坏，请核对报工数据；仍不行请联系维护人员。", "storage_failure", 500)
    return row["revision_ref"]


def validate_history_chain(history):
    previous_ref = None
    for sequence, row in enumerate(history, 1):
        previous_ref = _validate_history_row(sequence, row, previous_ref)


def validated_correction_history(history):
    """Each revision in order, with the values before and after it and its own temporary-cover flag."""
    corrections = []
    previous = None
    for row in history:
        corrections.append(
            {
                "revision_ref": row["revision_ref"],
                "previous_revision_ref": row["previous_revision_ref"],
                "action": row["action"],
                "before": previous,
                "after": row["values"],
                "temporary_cover": row["temporary_cover"],
                "reason": row["reason"],
                "local_operator": row["local_operator"],
                "declared_operator": row["declared_operator"],
                "recorded_at": row["revision_at"],
                "receipt_ref": row["receipt_ref"],
            }
        )
        previous = row["values"]
    return corrections


def _validated_report_dto(history):
    latest = history[-1]
    return ProductionReport(
        **{
            key: latest[key]
            for key in (
                "report_ref",
                "report_no",
                "operation_ref",
                "recorded_against_task_ref",
                "recorded_against_plan_ref",
                "source",
                "recorded_at",
                "revision_ref",
                "temporary_cover",
                "local_operator",
                "declared_operator",
            )
        },
        **latest["values"],
        revision_count=len(history),
    )


def active_report_dto(row) -> ProductionReport:
    hours = row["effective_processing_hours"]
    return ProductionReport(
        report_ref=row["report_ref"],
        report_no=row["report_no"],
        operation_ref=row["operation_ref"],
        recorded_against_task_ref=row["recorded_against_task_ref"],
        recorded_against_plan_ref=row["recorded_against_plan_ref"],
        source=row["source"],
        actual_start=row["actual_start"],
        actual_end=row["actual_end"],
        completed_quantity=row["completed_quantity"],
        effective_processing_hours=None if hours is None else stored_hours(hours),
        actual_machine_ref=row["actual_machine_ref"],
        actual_operator_ref=row["actual_operator_ref"],
        remark=row["remark"],
        recorded_at=row["recorded_at"],
        revision_ref=row["current_revision_ref"],
        temporary_cover=bool(row["temporary_cover"]),
        local_operator=row["current_local_operator"],
        declared_operator=row["current_declared_operator"],
        revision_count=row["revision_count"],
    )


def report_content_key(report: ProductionReport) -> Tuple[Any, ...]:
    """一条已投影报工的 7 项业务内容元组，按 ``REPORT_FIELDS`` 顺序复用已解析的 ``effective_processing_hours``。"""
    return _REPORT_CONTENT_READER(report)


def generated_report_content_index(
    facts: Mapping[str, Any], operation_ref: str
) -> Tuple[Dict[Tuple[Any, ...], List[str]], Dict[str, Dict[str, Any]]]:
    """一道工序当前有效报工中、由空单号通道生成的单号内容索引与表头引用（复用已投影报工，不再二次解析工时）。"""
    by_content: Dict[Tuple[Any, ...], List[str]] = {}
    headers: Dict[str, Dict[str, Any]] = {}
    active_rows = facts["active_reports"].get(operation_ref, ())
    reports = facts["projections"][operation_ref].reports
    for row, report in zip(active_rows, reports):
        if row["report_no_generated"]:
            report_no = report.report_no
            by_content.setdefault(report_content_key(report), []).append(report_no)
            headers[report_no] = {
                "report_ref": report.report_ref,
                "operation_ref": report.operation_ref,
                "voided": 0,
            }
    return by_content, headers


def report_dto(history):
    validate_history_chain(history)
    return _validated_report_dto(history)


def correction_view(projection: ExecutionProjection, histories) -> Dict[str, Any]:
    """``projection``'s public form, each effective report with its full correction history.

    ``histories`` are the operation's report chains from a load with history; projecting that load already
    checked every chain."""
    public = projection.to_dict()
    for report in public["reports"]:
        report["correction_history"] = validated_correction_history(histories[report["report_ref"]])
    return public


def history_view(projection: ExecutionProjection, histories, voids) -> Dict[str, Any]:
    """``correction_view`` plus the operation's voided reports in recorded order, each with its full correction
    history and void fact. Only a task's detail and a void preview show these."""
    public = correction_view(projection, histories)
    voided_refs = sorted(
        (report_ref for report_ref in histories if report_ref in voids),
        key=lambda ref: (histories[ref][-1]["recorded_at"], histories[ref][-1]["report_no"]),
    )
    voided = []
    for report_ref in voided_refs:
        report = _validated_report_dto(histories[report_ref]).to_dict()
        report["correction_history"] = validated_correction_history(histories[report_ref])
        voided.append(
            {
                "report": report,
                "void_fact": {key: value for key, value in voids[report_ref].items() if key != "request_key"},
            }
        )
    public["voided_reports"] = voided
    return public


def classify_execution_state(
    *,
    has_reports: bool,
    target_quantity: Optional[int],
    known_completed_quantity: int,
    unknown_record_count: int,
    records_complete: bool,
    any_actual_end: bool,
) -> str:
    """一道工序的台账四态，唯一规则；SQL 侧 ``sql_execution_state_expr`` 与它逐条件同构。"""
    if (
        has_reports
        and target_quantity is not None
        and known_completed_quantity == target_quantity
        and unknown_record_count == 0
        and records_complete
    ):
        return "complete"
    if known_completed_quantity > 0 or any_actual_end:
        return "partial"
    return "started" if has_reports else "unreported"


def _completion(reports, complete):
    if not complete:
        return None, None
    return max(report.actual_end for report in reports), "complete_reports"


def project_execution(
    operation,
    reports,
    *,
    current_task_ref,
    comparison_task_ref,
    plan_identity,
    open_pause: Optional[OperationOpenPause],
    finish_estimate: Optional[str],
    has_effective_pause: bool,
):
    """No writes, synthesized reports, time-derived hours or scheduler invocations.

    ``operation`` is the work ``reports`` are measured against: its ``operation_ref``, ``identity_active``, ``source``,
    ``piece_id`` and ``batch_quantity``, such as a live operation row or the work a version's task row froze
    (``ledger_reader.project_archived_operation``)."""
    target, basis, gaps = operation_target(operation)
    totals = report_totals(reports, operation["source"])
    gaps.extend(totals.gaps + quantity_consistency(totals, target))
    quantity_complete = target is not None and totals.known == target and totals.unknown == 0
    state = classify_execution_state(
        has_reports=bool(reports),
        target_quantity=target,
        known_completed_quantity=totals.known,
        unknown_record_count=totals.unknown,
        records_complete=totals.records_complete,
        any_actual_end=any(report.actual_end for report in reports),
    )
    quality = classify_quality(gaps, has_records=bool(reports))
    finish, completion_basis = _completion(reports, state == "complete")
    remaining = None if target is None or totals.unknown or quality == "invalid" else target - totals.known
    return ExecutionProjection(
        operation_ref=operation["operation_ref"],
        current_task_ref=current_task_ref,
        comparison_task_ref=comparison_task_ref,
        plan_identity=plan_identity,
        target_quantity=target,
        target_basis=basis,
        known_completed_quantity=totals.known,
        quantity_complete=quantity_complete,
        unknown_record_count=totals.unknown,
        records_complete=totals.records_complete,
        first_actual_start=min(totals.starts) if totals.starts else None,
        confirmed_finish=finish,
        execution_state=state,
        completion_basis=completion_basis,
        data_quality=quality,
        reports=reports,
        remaining_quantity=remaining,
        data_gaps=gaps,
        open_pause=open_pause,
        finish_estimate=finish_estimate,
        has_effective_pause=has_effective_pause,
    )
