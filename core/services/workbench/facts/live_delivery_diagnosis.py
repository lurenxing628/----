"""Shared live-overdue delay diagnosis for dashboard items and overdue catalog reports."""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from .delay_diagnosis_copy import (
    attach_check_targets,
    build_actual_overdue_diagnosis,
    build_due_changed_planned_overdue_diagnosis,
    build_unscheduled_overdue_diagnosis,
)


def _normalize_timestamp_text(value: Optional[str]) -> Optional[str]:
    return None if value is None else value.replace("T", " ")


def build_live_overdue_diagnosis(
    kind: str,
    *,
    batch_ref: str,
    due_date: Optional[str],
    finish_text: Optional[str],
    as_of_text: str,
    delay_us: int,
    official_item: Optional[Mapping[str, Any]],
    carrier: str,
    nav_context: Mapping[str, Any],
) -> Optional[Dict[str, Any]]:
    """Build live diagnosis for actual / planned / unscheduled overdue batches shared by dashboard and overdue report.

    ``kind`` must be ``"actual_overdue"``, ``"planned_overdue"``, or ``"unscheduled_overdue"``.
    ``official_item is not None`` is the sole indicator that the batch belongs to the current official plan;
    when an archived diagnosis is reused from it, the caller owns exit isolation for shared caches.
    """
    if kind == "actual_overdue":
        if official_item is None:
            actual_basis = "closed_out"
        elif official_item["delivery_source"] == "completed_actual":
            actual_basis = "fixed"
        else:
            actual_basis = "live"
        stored = build_actual_overdue_diagnosis(
            basis="report_live",
            delay_us=delay_us,
            finish_text=finish_text,
            actual_basis=actual_basis,
            batch_ref=batch_ref,
        )
        return attach_check_targets(stored, carrier=carrier, nav_context=nav_context)
    if kind == "planned_overdue":
        if official_item is not None:
            official_diag = official_item["delay_diagnosis"]
            if (
                official_diag is not None
                and official_diag["kind"] == "planned_overdue"
                and official_item["due_date"] == due_date
                and _normalize_timestamp_text(official_item["planned_finish"]) == _normalize_timestamp_text(finish_text)
            ):
                return official_diag
        assert due_date is not None
        stored = build_due_changed_planned_overdue_diagnosis(
            delay_us=delay_us,
            finish_time=finish_text,
            due_date=due_date,
            batch_ref=batch_ref,
        )
        return attach_check_targets(stored, carrier=carrier, nav_context=nav_context)
    if kind == "unscheduled_overdue":
        official_diag = None if official_item is None else official_item["delay_diagnosis"]
        has_official_breakdown = (
            official_diag is not None
            and official_diag["kind"] in ("incomplete", "unscheduled_overdue")
            and bool(official_diag["confirmed_items"])
        )
        stored = build_unscheduled_overdue_diagnosis(
            basis="report_live",
            delay_us=delay_us,
            as_of_text=as_of_text,
            batch_ref=batch_ref,
            missing_operation_breakdown=not has_official_breakdown,
        )
        if has_official_breakdown and official_diag is not None:
            return {
                "kind": stored["kind"],
                "basis": stored["basis"],
                "summary": stored["summary"],
                "explanation": official_diag["explanation"],
                "gap_text": stored["gap_text"],
                "suggestion": official_diag["suggestion"],
                "confirmed_items": official_diag["confirmed_items"],
                "possible_clues": [],
                "ledger_items": [],
                "data_gaps": [],
                "check_targets": official_diag["check_targets"],
            }
        return attach_check_targets(stored, carrier=carrier, nav_context=nav_context)
    raise ValueError(f"Unsupported live overdue diagnosis kind: {kind!r}")
