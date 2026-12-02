"""The only execution aggregation, shared by reads, previews and command guards."""

from datetime import datetime
from operator import attrgetter
from typing import Any, Dict, FrozenSet, Iterable, Iterator, List, Mapping, Optional, Tuple, TypeVar

from core.models.hours import stored_hours
from core.models.workbench_execution import ExecutionProjection, ProductionReport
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
        cached = tuple(sorted(
            (
                (
                    None if report.actual_start is None else by_text[report.actual_start],
                    None if report.actual_end is None else by_text[report.actual_end],
                    report,
                )
                for report in projection.reports
            ),
            key=lambda segment: (segment[0] or datetime.min, segment[1] or datetime.min),
        ))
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
    return ((start, end, report) for start, end, report in segments
            if start is not None and end is not None and end > start)


def ordered_positive_segments(
    segments: Iterable[Tuple[Optional[datetime], Optional[datetime], _Report]],
) -> Tuple[Tuple[datetime, datetime, _Report], ...]:
    """The segments a report sequence occupies: each positive-duration ``(start, end, report)`` of ``segments``,
    ordered by ``(start, end, report order)``.

    ``segments`` keep report order among equal spans and the sort is stable, so equal spans stay in it. Every
    occupied-segment reading (execution projections and archived execution records alike) keeps the same segments
    in this order; callers project the report's own fields.
    """
    return tuple(sorted(_positive_segments(segments), key=lambda segment: (segment[0], segment[1])))


def occupied_segments(projection: ExecutionProjection) -> Tuple[Tuple[datetime, datetime, ProductionReport], ...]:
    """The projection's occupied ``(start, end, report)`` segments (``ordered_positive_segments``).

    ``report_segments`` is already in ``(start, end, report order)`` order, so its positive segments need no re-sort.
    """
    cache = _projection_cache(projection)
    cached = cache.get("occupied_segments")
    if cached is None:
        cached = cache["occupied_segments"] = tuple(_positive_segments(report_segments(projection)))
    return cached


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
    if (row["sequence"] != sequence or row["previous_revision_ref"] != previous_ref
            or row["action"] not in (("create",) if sequence == 1 else ("supplement", "correct"))):
        reject("报工来源或更正记录损坏，请核对报工数据；仍不行请联系维护人员。", "storage_failure", 500)
    return row["revision_ref"]


def validate_history_chain(history):
    previous_ref = None
    for sequence, row in enumerate(history, 1):
        previous_ref = _validate_history_row(sequence, row, previous_ref)


def validated_correction_history(history):
    corrections = []
    previous = None
    for row in history:
        corrections.append({"revision_ref": row["revision_ref"], "previous_revision_ref": row["previous_revision_ref"],
                            "action": row["action"], "before": previous, "after": row["values"], "reason": row["reason"],
                            "local_operator": row["local_operator"], "declared_operator": row["declared_operator"],
                            "recorded_at": row["revision_at"], "receipt_ref": row["receipt_ref"]})
        previous = row["values"]
    return corrections


def _validated_report_dto(history):
    latest = history[-1]
    return ProductionReport(
        **{key: latest[key] for key in ("report_ref", "report_no", "operation_ref", "recorded_against_task_ref",
                                        "recorded_against_plan_ref", "source", "recorded_at",
                                        "revision_ref", "local_operator", "declared_operator")},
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
        voided.append({"report": report,
                       "void_fact": {key: value for key, value in voids[report_ref].items() if key != "request_key"}})
    public["voided_reports"] = voided
    return public


def classify_execution_state(*, has_reports: bool, target_quantity: Optional[int], known_completed_quantity: int,
                             unknown_record_count: int, records_complete: bool, any_actual_end: bool) -> str:
    """一道工序的台账四态，唯一规则；SQL 侧 ``sql_execution_state_expr`` 与它逐条件同构。"""
    if (has_reports and target_quantity is not None and known_completed_quantity == target_quantity
            and unknown_record_count == 0 and records_complete):
        return "complete"
    if known_completed_quantity > 0 or any_actual_end:
        return "partial"
    return "started" if has_reports else "unreported"


def _completion(reports, complete):
    if not complete:
        return None, None
    return max(report.actual_end for report in reports), "complete_reports"


def project_execution(operation, reports, *, current_task_ref, comparison_task_ref, plan_identity):
    """No writes, synthesized reports, time-derived hours or scheduler invocations."""
    target, basis, gaps = operation_target(operation)
    totals = report_totals(reports, operation["source"])
    gaps.extend(totals.gaps + quantity_consistency(totals, target))
    quantity_complete = target is not None and totals.known == target and totals.unknown == 0
    state = classify_execution_state(
        has_reports=bool(reports), target_quantity=target, known_completed_quantity=totals.known,
        unknown_record_count=totals.unknown, records_complete=totals.records_complete,
        any_actual_end=any(report.actual_end for report in reports))
    quality = classify_quality(gaps, has_records=bool(reports))
    finish, completion_basis = _completion(reports, state == "complete")
    remaining = None if target is None or totals.unknown or quality == "invalid" else target - totals.known
    return ExecutionProjection(
        operation_ref=operation["operation_ref"], current_task_ref=current_task_ref,
        comparison_task_ref=comparison_task_ref, plan_identity=plan_identity,
        target_quantity=target, target_basis=basis, known_completed_quantity=totals.known, quantity_complete=quantity_complete,
        unknown_record_count=totals.unknown, records_complete=totals.records_complete,
        first_actual_start=min(totals.starts) if totals.starts else None,
        confirmed_finish=finish, execution_state=state, completion_basis=completion_basis,
        data_quality=quality, reports=reports,
        remaining_quantity=remaining, data_gaps=gaps)
