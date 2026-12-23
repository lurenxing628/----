"""Whole-batch delivery DTOs; the whole-batch rule, the exclusive-deadline verdict, the summaries, the pair
comparison and the overdue report all live in the kernel (``BIT_DELIVERY_VERDICT``, ``solver_go/internal/project/
delivery.go``).

Every delivery view (official plan, dashboard, candidate, decision, trial, overdue report) admits its own source into
one ``DeliveryRequest`` — a batch to cover by its operations (``batch``), a batch with no admission baseline
(``unbased``), an already saved delivery row (``saved``) or an overdue report row (``overdue_report``) — registers the
summaries and before/after pairs it needs, and projects the request once, outside any SQLite transaction: in a frame of
its own (``project``), or as one contributor of a frame the view shares with other projections (``contribute``, then
``decode`` of that frame's response). This module
only turns host identities, ISO texts and due records into integer rows and the kernel's integer results back into the
public DTOs; durations leave through ``core.models.duration`` once. Missing evidence is never a zero delay.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import AbstractSet, Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from core.infrastructure.wire_codec import (
    BIT_DELIVERY_VERDICT,
    DLV_BATCH_COVERAGE,
    DLV_BATCH_SETTLED,
    DLV_CHANGE_COMPLETION_IMPROVED,
    DLV_CHANGE_COMPLETION_WORSENED,
    DLV_CHANGE_EARLIER,
    DLV_CHANGE_LATER,
    DLV_CHANGE_NEW_OVERDUE,
    DLV_CHANGE_RELIEVED_OVERDUE,
    DLV_CHANGE_UNCHANGED,
    DLV_CHANGE_UNKNOWN,
    DLV_COMPLETION_COMPLETE,
    DLV_COMPLETION_DEFERRED,
    DLV_COMPLETION_INCOMPLETE,
    DLV_COMPLETION_UNKNOWN,
    DLV_DUE_INVALID,
    DLV_DUE_SPECIFIED,
    DLV_DUE_UNSPECIFIED,
    DLV_OVERDUE_ACTUAL,
    DLV_OVERDUE_INVALID_DUE,
    DLV_OVERDUE_PLANNED,
    DLV_OVERDUE_UNSCHEDULED,
    DLV_REASON_MATERIAL_DEFERRED,
    DLV_REASON_OPERATIONS_UNSCHEDULED,
    DLV_REASON_SAVED_PLAN_INCOMPLETE,
    DLV_RISK_NOT_APPLICABLE,
    DLV_RISK_ON_TIME,
    DLV_RISK_OVERDUE,
    DLV_RISK_UNKNOWN,
    DLV_SOURCE_CLOSED_OUT_ACTUAL,
    DLV_SOURCE_COMPLETED_ACTUAL,
    DLV_SOURCE_PLANNED,
    DLV_SUMMARY_COMPLETE,
    DLV_SUMMARY_NOT_APPLICABLE,
    DLV_SUMMARY_PARTIAL,
    DLV_SUMMARY_UNAVAILABLE,
    DlvBatchInputRow,
    DlvBatchRefRow,
    DlvOperationInputRow,
    DlvOverdueItemRow,
    DlvPairDeltaRow,
    DlvPairRow,
    DlvSummaryGroupRow,
    DlvSummaryRow,
    DlvVerdictRow,
    ProjectResponse,
)
from core.models.batch import DueDateRecord, parse_stored_due_date
from core.models.duration import rounded_days, rounded_hours, us_to_days, us_to_hours
from core.models.enums import DeliveryCompletionState, DeliveryRisk, DueState
from core.shared.local_datetime import datetime_to_us, format_local_datetime, us_to_datetime, us_to_iso

from .project_frame import ProjectFrame

DELIVERY_SOURCES = frozenset(("planned", "completed_actual", "closed_out_actual"))

# 交期、完成状态、交付来源、判定、汇总状态的线上码与公开值一一对应。
_DUE_KINDS = {
    DueState.SPECIFIED.value: DLV_DUE_SPECIFIED,
    DueState.UNSPECIFIED.value: DLV_DUE_UNSPECIFIED,
    DueState.INVALID.value: DLV_DUE_INVALID,
}
_COMPLETIONS = {
    DLV_COMPLETION_COMPLETE: DeliveryCompletionState.COMPLETE.value,
    DLV_COMPLETION_DEFERRED: DeliveryCompletionState.DEFERRED.value,
    DLV_COMPLETION_INCOMPLETE: DeliveryCompletionState.INCOMPLETE.value,
    DLV_COMPLETION_UNKNOWN: DeliveryCompletionState.UNKNOWN.value,
}
_COMPLETION_CODES = {value: code for code, value in _COMPLETIONS.items()}
_SOURCES = {
    DLV_SOURCE_PLANNED: "planned",
    DLV_SOURCE_COMPLETED_ACTUAL: "completed_actual",
    DLV_SOURCE_CLOSED_OUT_ACTUAL: "closed_out_actual",
}
_SOURCE_CODES = {value: code for code, value in _SOURCES.items()}
_RISKS = {
    DLV_RISK_ON_TIME: DeliveryRisk.ON_TIME.value,
    DLV_RISK_OVERDUE: DeliveryRisk.OVERDUE.value,
    DLV_RISK_UNKNOWN: DeliveryRisk.UNKNOWN.value,
    DLV_RISK_NOT_APPLICABLE: DeliveryRisk.NOT_APPLICABLE.value,
}
_KNOWN_RISKS = frozenset((DeliveryRisk.ON_TIME.value, DeliveryRisk.OVERDUE.value))
_SUMMARY_STATES = {
    DLV_SUMMARY_NOT_APPLICABLE: "not_applicable",
    DLV_SUMMARY_COMPLETE: "complete",
    DLV_SUMMARY_PARTIAL: "partial",
    DLV_SUMMARY_UNAVAILABLE: "unavailable",
}
# 原因位与变化种类位按位从低到高解码，变化种类的次序就是公开列表的次序。
_REASONS = (
    (DLV_REASON_OPERATIONS_UNSCHEDULED, "operations_unscheduled"),
    (DLV_REASON_MATERIAL_DEFERRED, "material_deferred"),
    (DLV_REASON_SAVED_PLAN_INCOMPLETE, "saved_plan_incomplete"),
)
_CHANGES = (
    (DLV_CHANGE_EARLIER, "earlier"),
    (DLV_CHANGE_LATER, "later"),
    (DLV_CHANGE_NEW_OVERDUE, "new_overdue"),
    (DLV_CHANGE_RELIEVED_OVERDUE, "relieved_overdue"),
    (DLV_CHANGE_COMPLETION_IMPROVED, "completion_improved"),
    (DLV_CHANGE_COMPLETION_WORSENED, "completion_worsened"),
    (DLV_CHANGE_UNCHANGED, "unchanged"),
    (DLV_CHANGE_UNKNOWN, "unknown"),
)
_OVERDUE_LABELS = {
    DLV_OVERDUE_ACTUAL: "实际超期",
    DLV_OVERDUE_PLANNED: "预计超期",
    DLV_OVERDUE_INVALID_DUE: "交期写法异常",
    DLV_OVERDUE_UNSCHEDULED: "未排程超期",
}
_FINISHED_BUCKETS = frozenset((DLV_OVERDUE_ACTUAL, DLV_OVERDUE_PLANNED))
# 一个空汇总组的内核结果：没有可评估的批次，各计数为 0（``test_delivery_kernel_contract`` 核对它与内核一致）。
_EMPTY_SUMMARY = DlvSummaryRow(DLV_SUMMARY_NOT_APPLICABLE, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)


@dataclass(frozen=True)
class DeliveryTask:
    """One arranged task of a batch: its operation's permanent ref and its finish in factory-local microseconds (a
    planned end, or the confirmed finish of a completed or closed-out operation)."""

    operation_ref: str
    finish_us: int


@dataclass(frozen=True)
class DeliveryBatch:
    """One batch's admitted delivery input, every operation named by its permanent ref.

    ``batch`` is the batch head the side reads (``batch_id``, ``part_no``, ``part_name``, ``quantity``, ``priority``,
    ``due_date``): a published version's own head (``ScheduleVersionBatches``), or a run or trial source's stored
    batch row; ``due`` is that head's stored ``due_date`` parsed once by its admitter (``parse_stored_due_date``);
    ``operation_refs`` are the operations in the side's scope and ``tasks`` its arranged ones in the full plan, at most
    one per operation and every one in scope. ``batch_issues`` hold the reasons that keep this batch from claiming
    completion.
    """

    batch: Mapping[str, Any]
    due: DueDateRecord
    batch_ref: str
    operation_refs: AbstractSet[str]
    tasks: Tuple[DeliveryTask, ...]
    incomplete: bool
    batch_issues: Tuple[str, ...]
    closed_out_operation_refs: AbstractSet[str] = frozenset()
    actual_operation_refs: AbstractSet[str] = frozenset()


@dataclass(frozen=True)
class _Head:
    """What a projected batch row shows beside the kernel's verdict: the batch head and parsed due, its operation
    count, the reasons it carries in (``batch_issues``, or ``no_admission_baseline``) and whether it was arranged
    against a baseline (an unbased batch's arrangement counts are unknown, not zero)."""

    batch: Mapping[str, Any]
    due: DueDateRecord
    batch_ref: str
    operation_count: int
    issues: Tuple[str, ...]
    based: bool


def _text(value):
    return value if isinstance(value, str) and value.strip() else None


def _deadline_us(due: DueDateRecord) -> int:
    deadline = due[1]
    return 0 if deadline is None else datetime_to_us(deadline)


def _instant_us(text: Optional[str]) -> Optional[int]:
    return None if text is None else datetime_to_us(datetime.fromisoformat(text))


class DeliveryRequest:
    """One frame's delivery contribution: each source admits its batches as rows and registers the summaries and
    before/after pairs it needs; ``contribute`` sets them in a frame and ``decode`` reads that frame's response, or
    ``project`` does both in a frame of its own. Every admit returns the batch's row index."""

    def __init__(self) -> None:
        self._batches: List[DlvBatchInputRow] = []
        self._operations: List[DlvOperationInputRow] = []
        self._heads: Dict[int, _Head] = {}
        self._groups: List[Tuple[int, ...]] = []
        self._pairs: List[DlvPairRow] = []
        self._overdue: List[int] = []
        self._report_rows: Dict[int, Mapping[str, Any]] = {}
        self._as_of_us = 0
        self._as_of_text = ""

    def _add(self, row: DlvBatchInputRow, head: Optional[_Head] = None) -> int:
        index = len(self._batches)
        self._batches.append(row)
        if head is not None:
            self._heads[index] = head
        return index

    def batch(self, item: DeliveryBatch, *, deferred_operation_refs: AbstractSet[str]) -> int:
        """A batch the kernel covers operation by operation under the whole-batch rule."""
        refs = sorted(item.operation_refs)
        position = {ref: offset for offset, ref in enumerate(refs)}
        finishes: List[Optional[int]] = [None] * len(refs)
        for task in item.tasks:
            finishes[position[task.operation_ref]] = task.finish_us
        for ref, finish in zip(refs, finishes):
            self._operations.append(
                DlvOperationInputRow(
                    finish is not None,
                    ref in item.closed_out_operation_refs,
                    ref in deferred_operation_refs,
                    ref in item.actual_operation_refs,
                    0 if finish is None else finish,
                )
            )
        return self._add(
            DlvBatchInputRow(
                DLV_BATCH_COVERAGE,
                _DUE_KINDS[item.due[2]],
                bool(item.batch_issues),
                item.incomplete,
                0,
                0,
                False,
                _deadline_us(item.due),
                0,
                len(refs),
            ),
            _Head(item.batch, item.due, item.batch_ref, len(refs), item.batch_issues, True),
        )

    def unbased(
        self, batch: Mapping[str, Any], due: DueDateRecord, batch_ref: str, operation_refs: AbstractSet[str]
    ) -> int:
        """A batch with no admission baseline: nothing is arranged against it, so its completion and finish are
        unknown; ``due`` is the batch head's due date as its admitter parsed it once."""
        return self._add(
            DlvBatchInputRow(
                DLV_BATCH_SETTLED,
                _DUE_KINDS[due[2]],
                False,
                False,
                DLV_COMPLETION_UNKNOWN,
                DLV_SOURCE_PLANNED,
                False,
                _deadline_us(due),
                0,
                0,
            ),
            _Head(batch, due, batch_ref, len(operation_refs), ("no_admission_baseline",), False),
        )

    def saved(self, row: Mapping[str, Any]) -> int:
        """A delivery row a source saved earlier (an archive, a persisted impact): its whole-batch facts are read back
        from its stored texts once here and judged again under the same rule."""
        finish = row["planned_finish"] if row["planned_finish"] is not None else row["partial_planned_finish"]
        finish_us, deadline_us = _instant_us(finish), _instant_us(row["delivery_deadline_exclusive"])
        return self._add(
            DlvBatchInputRow(
                DLV_BATCH_SETTLED,
                _DUE_KINDS[row["due_state"]],
                False,
                False,
                _COMPLETION_CODES[row["completion_state"]],
                _SOURCE_CODES[row["delivery_source"]],
                finish_us is not None,
                0 if deadline_us is None else deadline_us,
                0 if finish_us is None else finish_us,
                0,
            )
        )

    def overdue_report(self, rows: Sequence[Mapping[str, Any]], *, as_of: datetime) -> None:
        """The overdue report's base rows (``list_overdue_base_rows``) in report order, judged at ``as_of``: a row with
        a finish (``finish_us``) is a whole batch finished there (by the ledger's actual completion or the version's
        plan), one without is a batch not wholly arranged."""
        self._as_of_us, self._as_of_text = datetime_to_us(as_of), as_of.strftime("%Y-%m-%d %H:%M:%S")
        for row in rows:
            due = parse_stored_due_date(row["due_date"])
            finish_us = row["finish_us"]
            index = self._add(
                DlvBatchInputRow(
                    DLV_BATCH_SETTLED,
                    _DUE_KINDS[due[2]],
                    False,
                    False,
                    DLV_COMPLETION_COMPLETE if finish_us is not None else DLV_COMPLETION_INCOMPLETE,
                    DLV_SOURCE_COMPLETED_ACTUAL if row["finish_basis"] == "actual" else DLV_SOURCE_PLANNED,
                    finish_us is not None,
                    _deadline_us(due),
                    0 if finish_us is None else finish_us,
                    0,
                )
            )
            self._overdue.append(index)
            self._report_rows[index] = row

    def summary(self, indices: Iterable[int]) -> int:
        """A summary over the admitted batches ``indices``; returns the summary's index."""
        self._groups.append(tuple(indices))
        return len(self._groups) - 1

    def pair(self, before: int, after: int) -> int:
        """A before/after comparison of one batch's two admitted rows; returns the pair's index."""
        self._pairs.append(DlvPairRow(before, after))
        return len(self._pairs) - 1

    def contribute(self, frame: ProjectFrame) -> None:
        """Set the delivery bit in ``frame`` with every admitted row, summary, pair and overdue member; a request
        without a batch sets nothing, its summaries being empty without the kernel."""
        if not self._batches:
            return
        frame.add(
            BIT_DELIVERY_VERDICT,
            dlv_as_of_us=self._as_of_us,
            dlv_batches=self._batches,
            dlv_operations=self._operations,
            dlv_summary_groups=[DlvSummaryGroupRow(len(group)) for group in self._groups],
            dlv_summary_members=[DlvBatchRefRow(index) for group in self._groups for index in group],
            dlv_pairs=self._pairs,
            dlv_overdue_members=[DlvBatchRefRow(index) for index in self._overdue],
        )

    def decode(self, response: ProjectResponse) -> DeliveryProjection:
        """Every admitted row's verdict, every summary, pair and the overdue report from the response of the frame
        this request contributed to; a request without a batch reads nothing of it."""
        if not self._batches:
            return self._unsent()
        return self._projected(
            response.dlv_verdicts, response.dlv_summaries, response.dlv_pair_deltas, response.dlv_overdue_items
        )

    def project(self) -> DeliveryProjection:
        """``contribute`` and ``decode`` in a kernel frame of this request's own, outside any SQLite transaction; a
        request without a batch sends no frame."""
        if not self._batches:
            return self._unsent()
        frame = ProjectFrame((), ())
        self.contribute(frame)
        return self.decode(frame.run())

    def _unsent(self) -> DeliveryProjection:
        return self._projected([], [_EMPTY_SUMMARY] * len(self._groups), [], [])

    def _projected(self, verdicts, summaries, pair_deltas, overdue_items) -> DeliveryProjection:
        return DeliveryProjection(
            heads=self._heads,
            group_sizes=[len(group) for group in self._groups],
            report_rows=self._report_rows,
            as_of_text=self._as_of_text,
            verdicts=verdicts,
            summaries=summaries,
            pair_deltas=pair_deltas,
            overdue_items=overdue_items,
        )


@dataclass(frozen=True)
class DeliveryProjection:
    """The kernel's results for one ``DeliveryRequest``, projected to public DTOs on demand."""

    heads: Mapping[int, _Head]
    group_sizes: Sequence[int]
    report_rows: Mapping[int, Mapping[str, Any]]
    as_of_text: str
    verdicts: Sequence[DlvVerdictRow]
    summaries: Sequence[DlvSummaryRow]
    pair_deltas: Sequence[DlvPairDeltaRow]
    overdue_items: Sequence[DlvOverdueItemRow]

    def row(self, index: int) -> Dict[str, Any]:
        """The delivery row of a batch admitted by ``batch`` or ``unbased``."""
        return _delivery_row(self.heads[index], self.verdicts[index])

    def rows(self, indices: Iterable[int]) -> List[Dict[str, Any]]:
        return [self.row(index) for index in indices]

    def summary(self, group: int) -> Dict[str, Any]:
        return _summary(self.summaries[group], self.group_sizes[group])

    def impact(self, after: int, pair: Optional[int] = None) -> Dict[str, Any]:
        """One batch's delivery facts for its plan impact. ``comparison`` is the pair's ``(comparable, delta)``, None
        without a pair; ``target_delay_us`` is ``after``'s exact delay and ``slack_us`` its ``deadline - finish``
        (negative when overdue), both None while ``after`` has no whole-batch finish against a specified due date."""
        verdict = self.verdicts[after]
        known = _RISKS[verdict.risk] in _KNOWN_RISKS
        return {
            "comparison": None if pair is None else _comparison(self.pair_deltas[pair]),
            "target_delay_us": verdict.delay_us if known else None,
            "slack_us": verdict.slack_us if known else None,
        }

    def overdue_report_entries(self) -> List[Tuple[Dict[str, Any], int, int]]:
        """Each overdue report row paired with its exact kernel ``(bucket, delay_us)``."""
        entries: List[Tuple[Dict[str, Any], int, int]] = []
        for item in self.overdue_items:
            row = self.report_rows[item.batch_idx]
            finish_us = row["finish_us"]
            finish_text = format_local_datetime(us_to_datetime(finish_us)) if finish_us is not None else None
            delayed = item.bucket != DLV_OVERDUE_INVALID_DUE
            entries.append(
                (
                    {
                        "bucket_label": _OVERDUE_LABELS[item.bucket],
                        "as_of_time": finish_text if item.bucket in _FINISHED_BUCKETS else self.as_of_text,
                        "batch_id": row["batch_id"],
                        "part_no": row["part_no"],
                        "part_name": row["part_name"],
                        "quantity": row["quantity"],
                        "due_date": row["due_date"],
                        "finish_time": finish_text,
                        "delay_hours": rounded_hours(item.delay_us, ndigits=2) if delayed else None,
                        "delay_days": rounded_days(item.delay_us, ndigits=2) if delayed else None,
                    },
                    item.bucket,
                    item.delay_us if delayed else 0,
                )
            )
        return entries


def _delivery_row(head: _Head, verdict: DlvVerdictRow) -> Dict[str, Any]:
    due_date, deadline, due_state, due_issue = head.due
    reasons = [*head.issues, *(name for bit, name in _REASONS if verdict.reasons & bit)]
    if due_issue:
        reasons.append(due_issue)
    part_label = _text(head.batch["part_name"])
    # The batch head's part_name (a published version's own head, or a run or trial source's stored batch row) is a
    # stored business label, not an invitation to guess a historical label from today's Parts master when it is absent.
    if part_label is None:
        reasons.append("part_label_missing")
    state = _COMPLETIONS[verdict.completion]
    complete = state == DeliveryCompletionState.COMPLETE.value
    risk = _RISKS[verdict.risk]
    known = risk in _KNOWN_RISKS
    finish = us_to_iso(verdict.finish_us) if verdict.has_finish else None
    based = head.based
    return {
        "batch_ref": head.batch_ref,
        "batch_id": head.batch["batch_id"],
        "part_no": head.batch["part_no"],
        "part_label": part_label,
        "priority": head.batch["priority"],
        "quantity": head.batch["quantity"],
        "schedule_complete": complete,
        "operation_count": head.operation_count,
        "scheduled_operation_count": verdict.scheduled_count if based else None,
        "unscheduled_operation_count": verdict.unscheduled_count if based else None,
        "completion_state": state,
        "deferred_operation_count": verdict.deferred_count if based else None,
        "ordinary_unscheduled_operation_count": verdict.ordinary_unscheduled_count if based else None,
        "planned_finish": finish if complete else None,
        "partial_planned_finish": None if complete else finish,
        "risk": risk,
        "is_overdue": risk == DeliveryRisk.OVERDUE.value if known else None,
        "delay_hours": us_to_hours(verdict.delay_us) if known else None,
        "delay_days": us_to_days(verdict.delay_us) if known else None,
        "due_date": due_date,
        "due_state": due_state,
        "due_issue": due_issue,
        "delivery_deadline_exclusive": deadline.isoformat(timespec="seconds") if deadline else None,
        "completeness": ("incomplete" if state == DeliveryCompletionState.DEFERRED.value else state),
        "delivery_source": _SOURCES[verdict.source],
        "issues": sorted(set(reasons)),
    }


def _summary(row: DlvSummaryRow, batch_count: int) -> Dict[str, Any]:
    """Whole-chain and due coverage. Eligible means a specified due date; evaluation also counts invalid due evidence,
    so invalid-only ranges never become not applicable; unspecified dates have no tardiness value."""
    state = _SUMMARY_STATES[row.state]
    complete = state == "complete"
    tardiness = us_to_hours(row.tardiness_us)
    return {
        "state": state,
        "batch_count": batch_count,
        "due_eligible_count": row.eligible_count,
        "excluded_due_count": row.excluded_count,
        "invalid_due_count": row.invalid_count,
        "due_evaluation_count": row.evaluation_count,
        "known_due_count": row.known_count,
        "unknown_due_count": row.unknown_count,
        "unknown_count": row.unknown_count,
        "overdue_count": row.known_overdue_count if complete else None,
        "known_overdue_count": row.known_overdue_count,
        "total_tardiness_hours": tardiness if complete else None,
        "known_tardiness_hours": tardiness if row.evaluation_count else None,
        "total_tardiness_us": row.tardiness_us if complete else None,
        "known_tardiness_us": row.tardiness_us if row.evaluation_count else None,
        "on_time_count": row.known_on_time_count if complete else None,
        "known_on_time_count": row.known_on_time_count,
        "complete_batch_count": row.complete_count,
        "incomplete_batch_count": row.incomplete_count,
        "closed_out_batch_count": row.closed_out_count,
        "completed_actual_batch_count": row.completed_actual_count,
        "deferred_batch_count": row.deferred_count,
    }


def _comparison(delta: DlvPairDeltaRow) -> Tuple[bool, Dict[str, Any]]:
    return delta.comparable, {
        "finish_delta_us": delta.finish_delta_us if delta.has_finish_delta else None,
        "delay_delta_us": delta.delay_delta_us if delta.has_delay_delta else None,
        "change_kinds": [name for bit, name in _CHANGES if delta.change_kinds & bit],
    }


def empty_delivery_summary() -> Dict[str, Any]:
    """The summary over no batch."""
    return _summary(_EMPTY_SUMMARY, 0)


def delivery_summaries(*groups: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """The summary over each group of delivery rows a source saved (``DeliveryRequest.saved``), in one request."""
    request = DeliveryRequest()
    indices = [request.summary([request.saved(row) for row in rows]) for rows in groups]
    projected = request.project()
    return [projected.summary(index) for index in indices]


def delivery_summary(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """The summary over one group of saved delivery rows (``delivery_summaries``)."""
    return delivery_summaries(rows)[0]


def known_delivery_batch_refs(items) -> List[str]:
    """The batches judged on time or overdue: a whole-batch finish against a specified due date."""
    return sorted(row["batch_ref"] for row in items if row["risk"] in _KNOWN_RISKS)


def project_overdue_entries(
    rows: Sequence[Mapping[str, Any]], *, as_of: datetime
) -> List[Tuple[Dict[str, Any], int, int]]:
    """The overdue report rows paired with exact kernel ``(bucket, delay_us)``."""
    request = DeliveryRequest()
    request.overdue_report(rows, as_of=as_of)
    return request.project().overdue_report_entries()
