"""Allowlisted planned-delivery DTOs; missing evidence is never a zero delay.

Every delivery view (official plan, dashboard, candidate, decision, trial) admits its own source into
``DeliveryBatch`` values once and projects them here with one whole-batch rule.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import AbstractSet, Any, Dict, List, Mapping, Tuple

from core.algorithm_contracts.date_parsers import due_exclusive
from core.models.enums import DeliveryCompletionState, DeliveryRisk, DueState
from core.shared.local_datetime import parse_local_datetime as parse_dt
from core.shared.stored_dates import stored_day

DELIVERY_SOURCES = frozenset(("planned", "completed_actual", "closed_out_actual"))


@dataclass(frozen=True)
class DeliveryTask:
    """One arranged task of a batch: its operation and its planned finish."""

    op_id: int
    finish: datetime


@dataclass(frozen=True)
class DeliveryBatch:
    """One batch's admitted delivery input.

    ``batch`` is the batch's stored row (``batch_id``, ``part_no``, ``part_name``, ``quantity``, ``priority``,
    ``due_date``); ``operation_ids`` are all of its operations and ``tasks`` its arranged ones in the full plan.
    ``batch_issues`` hold reasons that concern this batch only; reasons that concern the whole scope are the
    caller's ``scope_issues``.
    """

    batch: Mapping[str, Any]
    batch_ref: str
    operation_ids: AbstractSet[int]
    tasks: Tuple[DeliveryTask, ...]
    incomplete: bool
    batch_issues: Tuple[str, ...]
    closed_out_operation_ids: AbstractSet[int] = frozenset()
    actual_operation_ids: AbstractSet[int] = frozenset()


def parse_stored_due_date(raw):
    """A stored due date's raw text, under the same strict rule as scheduling admission."""
    day = stored_day(raw)
    if day is None:
        missing = raw is None or raw == ""
        return None, None, DueState.INVALID.value, "due_date_missing" if missing else "due_date_invalid"
    if day == date.max:
        return raw, None, DueState.UNSPECIFIED.value, None
    return raw, due_exclusive(day), DueState.SPECIFIED.value, None


def _text(value):
    return value if isinstance(value, str) and value.strip() else None


def project_delivery_batch(item: DeliveryBatch, *, deferred_operation_ids: AbstractSet[int],
                           scope_issues: Tuple[str, ...]):
    """``scope_issues`` keep every batch of the scope from claiming completion; ``()`` evaluates the batch alone."""
    expected = item.operation_ids
    closed_out = expected & item.closed_out_operation_ids
    scheduled = {task.op_id for task in item.tasks if task.op_id not in closed_out}
    missing = expected - scheduled - closed_out
    deferred = missing & deferred_operation_ids
    ordinary_missing = missing - deferred
    uncertain = scope_issues + item.batch_issues
    reasons = list(uncertain)
    if ordinary_missing:
        reasons.append("operations_unscheduled")
    if deferred:
        reasons.append("material_deferred")
    if not expected:
        reasons.append("operations_missing")
    if item.incomplete and not (deferred and not ordinary_missing):
        reasons.append("saved_plan_incomplete")
    complete = bool(expected) and not reasons
    if complete:
        state = DeliveryCompletionState.COMPLETE.value
    elif deferred and not ordinary_missing and not uncertain:
        state = DeliveryCompletionState.DEFERRED.value
    elif ordinary_missing or item.incomplete:
        state = DeliveryCompletionState.INCOMPLETE.value
    else:
        state = DeliveryCompletionState.UNKNOWN.value
    finish = max((task.finish for task in item.tasks), default=None)
    task_count = sum(1 for task in item.tasks if task.op_id not in closed_out)
    schedule = {"schedule_complete": complete, "operation_count": len(expected),
                "scheduled_operation_count": len(scheduled),
                "unscheduled_operation_count": len(missing), "task_count": task_count,
                "completion_state": state, "deferred_operation_count": len(deferred),
                "ordinary_unscheduled_operation_count": len(ordinary_missing)}
    row = _delivery_row(item.batch, item.batch_ref, schedule, finish, reasons)
    if expected and expected <= closed_out:
        row["delivery_source"] = "closed_out_actual"
    elif expected and expected <= (closed_out | (item.operation_ids & item.actual_operation_ids)):
        row["delivery_source"] = "completed_actual"
    return row


def project_unbased_delivery_batch(batch, batch_ref, operation_ids: AbstractSet[int]):
    """A batch with no admission baseline: nothing is arranged against it, so its arrangement counts, completion,
    finish and delay are unknown, not zero; only its admitted operation count and its stored batch facts are known."""
    schedule = {"schedule_complete": False, "operation_count": len(operation_ids), "scheduled_operation_count": None,
                "unscheduled_operation_count": None, "task_count": None,
                "completion_state": DeliveryCompletionState.UNKNOWN.value, "deferred_operation_count": None,
                "ordinary_unscheduled_operation_count": None}
    return _delivery_row(batch, batch_ref, schedule, None, ["no_admission_baseline"])


def _delivery_row(batch, batch_ref, schedule, finish, reasons):
    due_date, deadline, due_state, due_issue = parse_stored_due_date(batch["due_date"])
    if due_issue:
        reasons.append(due_issue)
    part_label = _text(batch["part_name"])
    # Batches.part_name is a stored business label, not an invitation to guess a
    # historical label from today's Parts master when the batch label is absent.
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
    known, overdue, delay = False, None, None
    if complete and finish is not None and deadline is not None:
        known, overdue = True, finish >= deadline
        delay = max(0.0, (finish - deadline).total_seconds())
    risk = (DeliveryRisk.NOT_APPLICABLE.value if due_state == DueState.UNSPECIFIED.value
            else DeliveryRisk.OVERDUE.value if overdue else DeliveryRisk.ON_TIME.value if known else DeliveryRisk.UNKNOWN.value)
    return {"risk": risk, "is_overdue": overdue,
            "delay_hours": delay / 3600.0 if delay is not None else None,
            "delay_days": delay / 86400.0 if delay is not None else None}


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
    tardiness = sum(row["delay_hours"] for row in known)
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


def delivery_pair_comparable(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    """True iff both sides share delivery_source and any actual-based finish/delay stayed identical."""
    before_source = before["delivery_source"]
    after_source = after["delivery_source"]
    if before_source != after_source:
        return False
    if before_source in ("closed_out_actual", "completed_actual"):
        return (
            before["planned_finish"] == after["planned_finish"]
            and before["delay_hours"] == after["delay_hours"]
        )
    return True


def delivery_batch_comparison(
    before: Mapping[str, Any], after: Mapping[str, Any]
) -> Tuple[bool, Dict[str, Any]]:
    """Compare one batch pair once, returning ``(comparable, delta)`` over the shared whole-batch delivery facts."""
    if not delivery_pair_comparable(before, after):
        return False, {"finish_delta_hours": None, "delay_delta_hours": None, "change_kinds": ["unknown"]}
    first, second = before["delay_hours"], after["delay_hours"]
    delay = None if first is None or second is None else second - first
    before_finish, after_finish = before["planned_finish"], after["planned_finish"]
    if before_finish is None or after_finish is None:
        finish = None
    elif before_finish == after_finish:
        finish = 0.0 if parse_dt(before_finish) is not None else None
    else:
        old_finish, new_finish = parse_dt(before_finish), parse_dt(after_finish)
        finish = None if old_finish is None or new_finish is None else (new_finish - old_finish).total_seconds() / 3600.0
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


def delivery_batch_delta(before: Mapping[str, Any], after: Mapping[str, Any]) -> Dict[str, Any]:
    """Selected minus reference over the shared whole-batch delivery facts."""
    return delivery_batch_comparison(before, after)[1]
