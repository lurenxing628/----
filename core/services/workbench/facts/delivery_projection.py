"""Allowlisted planned-delivery DTOs; missing evidence is never a zero delay.

Every delivery view (official plan, dashboard, candidate, decision, trial) admits its own source into
``DeliveryBatch`` values once and projects them here with one whole-batch rule.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import AbstractSet, Any, Dict, List, Mapping, Tuple

from core.models.batch import (
    DueDateRecord,
    evaluate_batch_delivery,
    whole_batch_coverage,
)
from core.models.enums import DeliveryCompletionState, DeliveryRisk, DueState
from core.services.capacity.plan_calendar_intervals import HOUR_MICROSECONDS, hours_microseconds, interval_microseconds
from core.shared.local_datetime import parse_local_datetime as parse_dt

DELIVERY_SOURCES = frozenset(("planned", "completed_actual", "closed_out_actual"))


@dataclass(frozen=True)
class DeliveryTask:
    """One arranged task of a batch: its operation's permanent ref and its planned finish."""

    operation_ref: str
    finish: datetime


@dataclass(frozen=True)
class DeliveryBatch:
    """One batch's admitted delivery input, every operation named by its permanent ref.

    ``batch`` is the batch head the side reads (``batch_id``, ``part_no``, ``part_name``, ``quantity``, ``priority``,
    ``due_date``): a published version's own head (``ScheduleVersionBatches``), or a run or trial source's stored
    batch row; ``due`` is that head's stored ``due_date`` parsed once by its admitter (``parse_stored_due_date``);
    ``operation_refs`` are the operations in the side's scope and ``tasks`` its arranged ones in the full plan.
    ``batch_issues`` hold the reasons that keep this batch from claiming completion.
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


def _text(value):
    return value if isinstance(value, str) and value.strip() else None


def project_delivery_batch(item: DeliveryBatch, *, deferred_operation_refs: AbstractSet[str]):
    """One batch's delivery under the whole-batch rule. A batch with ``batch_issues`` vouches for no time: neither a
    finish nor a partial finish, and no actual delivery source; a healthy deferred or incomplete one keeps its partial
    finish."""
    expected = item.operation_refs
    closed_out, scheduled, missing = whole_batch_coverage(
        expected,
        {task.operation_ref for task in item.tasks},
        closed_out_ops=item.closed_out_operation_refs,
    )
    deferred = missing & deferred_operation_refs
    ordinary_missing = missing - deferred
    uncertain = item.batch_issues
    reasons = list(uncertain)
    if ordinary_missing:
        reasons.append("operations_unscheduled")
    if deferred:
        reasons.append("material_deferred")
    if item.incomplete and not (deferred and not ordinary_missing):
        reasons.append("saved_plan_incomplete")
    complete = not reasons
    if complete:
        state = DeliveryCompletionState.COMPLETE.value
    elif deferred and not ordinary_missing and not uncertain:
        state = DeliveryCompletionState.DEFERRED.value
    elif ordinary_missing or item.incomplete:
        state = DeliveryCompletionState.INCOMPLETE.value
    else:
        state = DeliveryCompletionState.UNKNOWN.value
    finish = None if uncertain else max((task.finish for task in item.tasks), default=None)
    schedule = {"schedule_complete": complete, "operation_count": len(expected),
                "scheduled_operation_count": len(scheduled),
                "unscheduled_operation_count": len(missing),
                "completion_state": state, "deferred_operation_count": len(deferred),
                "ordinary_unscheduled_operation_count": len(ordinary_missing)}
    row = _delivery_row(item.batch, item.due, item.batch_ref, schedule, finish, reasons)
    if uncertain:
        return row
    if expected <= closed_out:
        row["delivery_source"] = "closed_out_actual"
    elif expected <= (closed_out | (expected & item.actual_operation_refs)):
        row["delivery_source"] = "completed_actual"
    return row


def project_unbased_delivery_batch(batch, due: DueDateRecord, batch_ref, operation_refs: AbstractSet[str]):
    """A batch with no admission baseline: nothing is arranged against it, so its arrangement counts, completion,
    finish and delay are unknown, not zero; only its admitted operation count and its stored batch facts are known.
    ``due`` is the batch head's due date as its admitter parsed it once (``DeliveryBatch.due``)."""
    schedule = {"schedule_complete": False, "operation_count": len(operation_refs), "scheduled_operation_count": None,
                "unscheduled_operation_count": None,
                "completion_state": DeliveryCompletionState.UNKNOWN.value, "deferred_operation_count": None,
                "ordinary_unscheduled_operation_count": None}
    return _delivery_row(batch, due, batch_ref, schedule, None, ["no_admission_baseline"])


def _delivery_row(batch, due: DueDateRecord, batch_ref, schedule, finish, reasons):
    due_date, deadline, due_state, due_issue = due
    if due_issue:
        reasons.append(due_issue)
    part_label = _text(batch["part_name"])
    # The batch head's part_name (a published version's own head, or a run or trial source's stored batch row) is a
    # stored business label, not an invitation to guess a historical label from today's Parts master when it is absent.
    if part_label is None:
        reasons.append("part_label_missing")
    completeness = ("incomplete" if schedule["completion_state"] == DeliveryCompletionState.DEFERRED.value
                    else schedule["completion_state"])
    return {"batch_ref": batch_ref, "batch_id": batch["batch_id"], "part_no": batch["part_no"], "part_label": part_label,
            "priority": batch["priority"], "quantity": batch["quantity"],
            **schedule, **_finish_fields(schedule["schedule_complete"], finish),
            **_delivery_risk(schedule["schedule_complete"], finish, deadline, due_state),
            "due_date": due_date, "due_state": due_state, "due_issue": due_issue,
            "delivery_deadline_exclusive": deadline.isoformat(timespec="seconds") if deadline else None,
            "completeness": completeness, "delivery_source": "planned", "issues": sorted(set(reasons))}


def _finish_fields(complete, finish):
    value = finish.isoformat() if finish is not None else None
    return {"planned_finish": value if complete else None,
            "partial_planned_finish": None if complete else value}


def _delivery_risk(complete, finish, deadline, due_state):
    verdict = evaluate_batch_delivery(
        complete=complete,
        finish=finish,
        deadline=deadline,
        due_state=due_state,
    )
    return {
        "risk": verdict.risk,
        "is_overdue": verdict.is_overdue,
        "delay_hours": verdict.delay_hours,
        "delay_days": verdict.delay_days,
    }


def known_delivery_batch_refs(items) -> List[str]:
    return sorted(
        row["batch_ref"]
        for row in items
        if row["due_state"] == DueState.SPECIFIED.value
        and row["risk"] in (DeliveryRisk.ON_TIME.value, DeliveryRisk.OVERDUE.value)
    )


def delivery_summary(items):
    """Whole-chain and due coverage; invalid due values remain unknown evidence.

    Eligible means a specified due date. Evaluation also includes invalid due
    evidence, so invalid-only ranges never become not applicable. Unspecified
    dates have no tardiness value and are excluded from both sets.
    """
    eligible = [row for row in items if row["due_state"] == DueState.SPECIFIED.value]
    excluded = sum(row["due_state"] == DueState.UNSPECIFIED.value for row in items)
    invalid = sum(row["due_state"] == DueState.INVALID.value for row in items)
    known = [row for row in eligible if row["risk"] in (DeliveryRisk.ON_TIME.value, DeliveryRisk.OVERDUE.value)]
    evaluated = len(eligible) + invalid
    unknown = evaluated - len(known)
    state = ("not_applicable" if not evaluated else "complete" if not unknown
             else "partial" if known else "unavailable")
    overdue = sum(row["is_overdue"] is True for row in known)
    # Integer microseconds keep equal total tardiness equal however it splits across batches.
    tardiness = sum(hours_microseconds(row["delay_hours"]) for row in known) / HOUR_MICROSECONDS
    closed_out_count = sum(row["delivery_source"] == "closed_out_actual" for row in items)
    completed_actual_count = sum(row["delivery_source"] == "completed_actual" for row in items)
    complete_count = sum(
        bool(row["schedule_complete"]) and row["delivery_source"] != "closed_out_actual" for row in items
    )
    deferred_count = sum(row["completion_state"] == DeliveryCompletionState.DEFERRED.value for row in items)
    batch_count = len(items)
    return {"state": state, "batch_count": batch_count, "due_eligible_count": len(eligible),
            "excluded_due_count": excluded, "invalid_due_count": invalid, "due_evaluation_count": evaluated,
            "known_due_count": len(known), "unknown_due_count": unknown, "unknown_count": unknown,
            "overdue_count": overdue if state == "complete" else None, "known_overdue_count": overdue,
            "total_tardiness_hours": tardiness if state == "complete" else None,
            "known_tardiness_hours": tardiness if evaluated else None,
            "on_time_count": len(known) - overdue if state == "complete" else None,
            "known_on_time_count": len(known) - overdue,
            "complete_batch_count": complete_count,
            "incomplete_batch_count": batch_count - complete_count - closed_out_count,
            "closed_out_batch_count": closed_out_count,
            "completed_actual_batch_count": completed_actual_count,
            "deferred_batch_count": deferred_count}


def _delay_microseconds(row):
    return None if row["delay_hours"] is None else hours_microseconds(row["delay_hours"])


def delivery_pair_comparable(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    """True iff both sides share delivery_source and any actual-based finish/delay stayed identical."""
    before_source = before["delivery_source"]
    after_source = after["delivery_source"]
    if before_source != after_source:
        return False
    if before_source in ("closed_out_actual", "completed_actual"):
        return (before["planned_finish"] == after["planned_finish"]
                and _delay_microseconds(before) == _delay_microseconds(after))
    return True


def delivery_batch_comparison(
    before: Mapping[str, Any], after: Mapping[str, Any]
) -> Tuple[bool, Dict[str, Any]]:
    """Compare one batch pair once, returning ``(comparable, delta)`` over the shared whole-batch delivery facts."""
    if not delivery_pair_comparable(before, after):
        return False, {"finish_delta_hours": None, "delay_delta_hours": None, "change_kinds": ["unknown"]}
    first, second = _delay_microseconds(before), _delay_microseconds(after)
    delay = None if first is None or second is None else (second - first) / HOUR_MICROSECONDS
    before_finish, after_finish = before["planned_finish"], after["planned_finish"]
    if before_finish is None or after_finish is None:
        finish = None
    elif before_finish == after_finish:
        finish = 0.0 if parse_dt(before_finish) is not None else None
    else:
        old_finish, new_finish = parse_dt(before_finish), parse_dt(after_finish)
        finish = (None if old_finish is None or new_finish is None
                  else interval_microseconds(old_finish, new_finish) / HOUR_MICROSECONDS)
    kinds = []
    if finish is not None and finish != 0:
        kinds.append("earlier" if finish < 0 else "later")
    if before["is_overdue"] is not None and after["is_overdue"] is not None:
        if after["is_overdue"] and not before["is_overdue"]:
            kinds.append("new_overdue")
        elif before["is_overdue"] and not after["is_overdue"]:
            kinds.append("relieved_overdue")
    completion_known = (before["completion_state"] != DeliveryCompletionState.UNKNOWN.value
                        and after["completion_state"] != DeliveryCompletionState.UNKNOWN.value)
    if completion_known and before["schedule_complete"] != after["schedule_complete"]:
        kinds.append("completion_improved" if after["schedule_complete"] else "completion_worsened")
    if not kinds:
        kinds.append("unknown" if finish is None or before["due_state"] == DueState.INVALID.value
                     or after["due_state"] == DueState.INVALID.value else "unchanged")
    return True, {"finish_delta_hours": finish, "delay_delta_hours": delay, "change_kinds": kinds}
