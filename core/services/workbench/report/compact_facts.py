"""Compact immutable report facts shared across read-cache hits.

Cached analytics reads keep only cross-page filtering, aggregation and sorting facts
(``ReportPlanRow`` with integer microsecond timestamps and ``ReportAnalyticsRecord``
without wide display text). Full ``ReportRecord`` entries with correction history are
materialized only for single-operation detail and full records export.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Mapping, NamedTuple, Optional, Sequence, Tuple, Union

from core.models.hours import Hours
from core.shared.local_datetime import datetime_to_us


class ReportPlanRow(NamedTuple):
    """One plan baseline row needed by report projection and official-review export."""

    operation_ref: str
    task_ref: str
    task_plan_ref: str
    batch_id: str
    op_code: str
    op_type_name: str
    source: str
    supplier_ref: Optional[str]
    supplier_label: Optional[str]
    start_us: int
    end_us: int
    machine_id: Optional[str]
    operator_id: Optional[str]
    machine_name: Optional[str]
    operator_name: Optional[str]


class ReportGap(NamedTuple):
    """One operation-level or report-level data gap entry."""

    code: str
    message: str
    report_ref: Optional[str] = None


class ReportAnalyticsRecord(NamedTuple):
    """Minimal immutable report facts resident in cached cross-page analytics chassis."""

    report_ref: str
    operation_ref: str
    completed_quantity: Optional[int]
    effective_processing_hours: Optional[Hours]
    actual_machine_ref: Optional[str]
    actual_operator_ref: Optional[str]
    event_time_us: Optional[int]


class ReportRevisionValues(NamedTuple):
    """The 7 report content fields captured in a correction revision's before/after."""

    actual_start: Optional[str]
    actual_end: Optional[str]
    completed_quantity: Optional[int]
    effective_processing_hours: Optional[Hours]
    actual_machine_ref: Optional[str]
    actual_operator_ref: Optional[str]
    remark: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "actual_start": self.actual_start,
            "actual_end": self.actual_end,
            "completed_quantity": self.completed_quantity,
            "effective_processing_hours": self.effective_processing_hours,
            "actual_machine_ref": self.actual_machine_ref,
            "actual_operator_ref": self.actual_operator_ref,
            "remark": self.remark,
        }


class ReportRevision(NamedTuple):
    """One revision in a report's correction history (11 public keys)."""

    revision_ref: str
    previous_revision_ref: Optional[str]
    action: str
    before: Optional[ReportRevisionValues]
    after: ReportRevisionValues
    temporary_cover: bool
    reason: str
    local_operator: str
    declared_operator: str
    recorded_at: str
    receipt_ref: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "revision_ref": self.revision_ref,
            "previous_revision_ref": self.previous_revision_ref,
            "action": self.action,
            "before": None if self.before is None else self.before.to_dict(),
            "after": self.after.to_dict(),
            "temporary_cover": self.temporary_cover,
            "reason": self.reason,
            "local_operator": self.local_operator,
            "declared_operator": self.declared_operator,
            "recorded_at": self.recorded_at,
            "receipt_ref": self.receipt_ref,
        }


class ReportRecord(NamedTuple):
    """One effective production report (all 19 ProductionReport keys + correction history)."""

    report_ref: str
    report_no: str
    operation_ref: str
    recorded_against_task_ref: str
    recorded_against_plan_ref: str
    source: str
    actual_start: Optional[str]
    actual_end: Optional[str]
    completed_quantity: Optional[int]
    effective_processing_hours: Optional[Hours]
    actual_machine_ref: Optional[str]
    actual_operator_ref: Optional[str]
    remark: str
    recorded_at: str
    revision_ref: str
    temporary_cover: bool
    local_operator: str
    declared_operator: str
    revision_count: int
    correction_history: Tuple[ReportRevision, ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "report_ref": self.report_ref,
            "report_no": self.report_no,
            "operation_ref": self.operation_ref,
            "recorded_against_task_ref": self.recorded_against_task_ref,
            "recorded_against_plan_ref": self.recorded_against_plan_ref,
            "source": self.source,
            "actual_start": self.actual_start,
            "actual_end": self.actual_end,
            "completed_quantity": self.completed_quantity,
            "effective_processing_hours": self.effective_processing_hours,
            "actual_machine_ref": self.actual_machine_ref,
            "actual_operator_ref": self.actual_operator_ref,
            "remark": self.remark,
            "recorded_at": self.recorded_at,
            "revision_ref": self.revision_ref,
            "temporary_cover": self.temporary_cover,
            "local_operator": self.local_operator,
            "declared_operator": self.declared_operator,
            "revision_count": self.revision_count,
            "correction_history": [rev.to_dict() for rev in self.correction_history],
        }


ReportFactRecord = Union[ReportAnalyticsRecord, ReportRecord]


class ReportProjection(NamedTuple):
    """One operation's compact execution projection (13 fields)."""

    operation_ref: str
    target_quantity: Optional[int]
    target_basis: str
    known_completed_quantity: int
    remaining_quantity: Optional[int]
    quantity_complete: bool
    unknown_record_count: int
    first_actual_start_us: Optional[int]
    confirmed_finish_us: Optional[int]
    execution_state: str
    completion_basis: Optional[str]
    reports: Tuple[ReportFactRecord, ...]
    data_gaps: Tuple[ReportGap, ...]


def _intern_str(pool: Dict[str, str], value: str) -> str:
    return pool.setdefault(value, value)


def _intern_opt(pool: Dict[str, str], value: Optional[str]) -> Optional[str]:
    return None if value is None else pool.setdefault(value, value)


def _intern_hours(pool: Dict[Tuple[type, Hours], Hours], value: Optional[Hours]) -> Optional[Hours]:
    if value is None:
        return None
    return pool.setdefault((type(value), value), value)


def _iso_to_opt_us(value: Optional[str]) -> Optional[int]:
    return None if value is None else datetime_to_us(datetime.fromisoformat(value))


def _compact_plan_row(pool: Dict[str, str], row: Mapping[str, Any]) -> ReportPlanRow:
    return ReportPlanRow(
        operation_ref=_intern_str(pool, row["operation_ref"]),
        task_ref=_intern_str(pool, row["task_ref"]),
        task_plan_ref=_intern_str(pool, row["task_plan_ref"]),
        batch_id=_intern_str(pool, row["batch_id"]),
        op_code=_intern_str(pool, row["op_code"]),
        op_type_name=_intern_str(pool, row["op_type_name"]),
        source=_intern_str(pool, row["source"]),
        supplier_ref=_intern_opt(pool, row["supplier_ref"]),
        supplier_label=_intern_opt(pool, row["supplier_label"]),
        start_us=row["start_us"],
        end_us=row["end_us"],
        machine_id=_intern_opt(pool, row["machine_id"]),
        operator_id=_intern_opt(pool, row["operator_id"]),
        machine_name=_intern_opt(pool, row["machine_name"]),
        operator_name=_intern_opt(pool, row["operator_name"]),
    )


def _compact_revision_values(
    pool: Dict[str, str], hours_pool: Dict[Tuple[type, Hours], Hours], values: Mapping[str, Any]
) -> ReportRevisionValues:
    return ReportRevisionValues(
        actual_start=_intern_opt(pool, values["actual_start"]),
        actual_end=_intern_opt(pool, values["actual_end"]),
        completed_quantity=values["completed_quantity"],
        effective_processing_hours=_intern_hours(hours_pool, values["effective_processing_hours"]),
        actual_machine_ref=_intern_opt(pool, values["actual_machine_ref"]),
        actual_operator_ref=_intern_opt(pool, values["actual_operator_ref"]),
        remark=_intern_str(pool, values["remark"]),
    )


def _compact_revision(
    pool: Dict[str, str], hours_pool: Dict[Tuple[type, Hours], Hours], rev: Mapping[str, Any]
) -> ReportRevision:
    before = rev["before"]
    return ReportRevision(
        revision_ref=_intern_str(pool, rev["revision_ref"]),
        previous_revision_ref=_intern_opt(pool, rev["previous_revision_ref"]),
        action=_intern_str(pool, rev["action"]),
        before=None if before is None else _compact_revision_values(pool, hours_pool, before),
        after=_compact_revision_values(pool, hours_pool, rev["after"]),
        temporary_cover=rev["temporary_cover"],
        reason=_intern_str(pool, rev["reason"]),
        local_operator=_intern_str(pool, rev["local_operator"]),
        declared_operator=_intern_str(pool, rev["declared_operator"]),
        recorded_at=_intern_str(pool, rev["recorded_at"]),
        receipt_ref=_intern_str(pool, rev["receipt_ref"]),
    )


def _compact_analytics_record(
    pool: Dict[str, str], hours_pool: Dict[Tuple[type, Hours], Hours], report: Mapping[str, Any]
) -> ReportAnalyticsRecord:
    event_time = report["actual_end"] or report["actual_start"]
    return ReportAnalyticsRecord(
        report_ref=_intern_str(pool, report["report_ref"]),
        operation_ref=_intern_str(pool, report["operation_ref"]),
        completed_quantity=report["completed_quantity"],
        effective_processing_hours=_intern_hours(hours_pool, report["effective_processing_hours"]),
        actual_machine_ref=_intern_opt(pool, report["actual_machine_ref"]),
        actual_operator_ref=_intern_opt(pool, report["actual_operator_ref"]),
        event_time_us=_iso_to_opt_us(event_time),
    )


def _compact_record(
    pool: Dict[str, str], hours_pool: Dict[Tuple[type, Hours], Hours], report: Mapping[str, Any]
) -> ReportRecord:
    history = tuple(_compact_revision(pool, hours_pool, rev) for rev in report["correction_history"])
    return ReportRecord(
        report_ref=_intern_str(pool, report["report_ref"]),
        report_no=_intern_str(pool, report["report_no"]),
        operation_ref=_intern_str(pool, report["operation_ref"]),
        recorded_against_task_ref=_intern_str(pool, report["recorded_against_task_ref"]),
        recorded_against_plan_ref=_intern_str(pool, report["recorded_against_plan_ref"]),
        source=_intern_str(pool, report["source"]),
        actual_start=_intern_opt(pool, report["actual_start"]),
        actual_end=_intern_opt(pool, report["actual_end"]),
        completed_quantity=report["completed_quantity"],
        effective_processing_hours=_intern_hours(hours_pool, report["effective_processing_hours"]),
        actual_machine_ref=_intern_opt(pool, report["actual_machine_ref"]),
        actual_operator_ref=_intern_opt(pool, report["actual_operator_ref"]),
        remark=_intern_str(pool, report["remark"]),
        recorded_at=_intern_str(pool, report["recorded_at"]),
        revision_ref=_intern_str(pool, report["revision_ref"]),
        temporary_cover=report["temporary_cover"],
        local_operator=_intern_str(pool, report["local_operator"]),
        declared_operator=_intern_str(pool, report["declared_operator"]),
        revision_count=report["revision_count"],
        correction_history=history,
    )


def _compact_gap(pool: Dict[str, str], gap: Mapping[str, Any]) -> ReportGap:
    return ReportGap(
        code=_intern_str(pool, gap["code"]),
        message=_intern_str(pool, gap["message"]),
        report_ref=_intern_opt(pool, gap.get("report_ref")),
    )


def _compact_projection(
    pool: Dict[str, str],
    hours_pool: Dict[Tuple[type, Hours], Hours],
    projection: Mapping[str, Any],
    *,
    include_full_records: bool,
) -> ReportProjection:
    record_builder = _compact_record if include_full_records else _compact_analytics_record
    raw_reports = projection["reports"]
    raw_gaps = projection["data_gaps"]
    return ReportProjection(
        operation_ref=_intern_str(pool, projection["operation_ref"]),
        target_quantity=projection["target_quantity"],
        target_basis=_intern_str(pool, projection["target_basis"]),
        known_completed_quantity=projection["known_completed_quantity"],
        remaining_quantity=projection["remaining_quantity"],
        quantity_complete=projection["quantity_complete"],
        unknown_record_count=projection["unknown_record_count"],
        first_actual_start_us=_iso_to_opt_us(projection["first_actual_start"]),
        confirmed_finish_us=_iso_to_opt_us(projection["confirmed_finish"]),
        execution_state=_intern_str(pool, projection["execution_state"]),
        completion_basis=_intern_opt(pool, projection["completion_basis"]),
        reports=() if not raw_reports else tuple(record_builder(pool, hours_pool, report) for report in raw_reports),
        data_gaps=() if not raw_gaps else tuple(_compact_gap(pool, gap) for gap in raw_gaps),
    )


def compact_report_chassis(
    raw_rows: Sequence[Mapping[str, Any]],
    raw_projections: Mapping[str, Mapping[str, Any]],
    *,
    include_full_records: bool = False,
) -> Tuple[Tuple[ReportPlanRow, ...], Tuple[ReportProjection, ...]]:
    """Build aligned immutable compact plan rows and projections using transient local pools."""
    pool: Dict[str, str] = {}
    hours_pool: Dict[Tuple[type, Hours], Hours] = {}
    rows = tuple(_compact_plan_row(pool, row) for row in raw_rows)
    projections = tuple(
        _compact_projection(
            pool,
            hours_pool,
            raw_projections[row.operation_ref],
            include_full_records=include_full_records,
        )
        for row in rows
    )
    return rows, projections
