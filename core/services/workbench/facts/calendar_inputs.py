"""Assemble connection-free CalendarInputs from workbench captures, fact mappings, or snapshots."""

from __future__ import annotations

from typing import Any, Dict, Iterable, Mapping, Sequence

from core.services.scheduler.calendar.engine import CalendarInputs
from data.repositories.calendar_defaults_repo import CalendarDefaultsRepository


def calendar_inputs_from_capture(
    capture: Any, *, operator_ids: Iterable[str],
) -> CalendarInputs:
    scoped_ids = frozenset(operator_ids)
    if scoped_ids:
        personal_days = tuple(
            row for row in capture.business_table("OperatorCalendar")
            if row["operator_id"] in scoped_ids
        )
        operator_profiles = tuple(
            row for row in capture.business_table("WorkbenchOperatorProfiles")
            if row["operator_id"] in scoped_ids
        )
        referenced_profile_ids = frozenset(
            row["shift_profile_id"]
            for row in operator_profiles
            if row["shift_profile_id"] is not None
        )
        if referenced_profile_ids:
            shift_profiles = tuple(
                row for row in capture.business_table("WorkbenchShiftProfiles")
                if row["profile_id"] in referenced_profile_ids
            )
            shift_patterns = tuple(
                row for row in capture.business_table("WorkbenchShiftPatternDays")
                if row["profile_id"] in referenced_profile_ids
            )
        else:
            shift_profiles = shift_patterns = ()
    else:
        personal_days = operator_profiles = shift_profiles = shift_patterns = ()
    return CalendarInputs(
        defaults=capture.business_table("WorkbenchCalendarDefaults"),
        public_days=capture.business_table("WorkCalendar"),
        personal_days=personal_days,
        operator_profiles=operator_profiles,
        shift_profiles=shift_profiles,
        shift_patterns=shift_patterns,
        period_facts=capture.period_facts,
    )


def calendar_inputs_from_facts(facts: Mapping[str, Any]) -> CalendarInputs:
    return CalendarInputs(
        defaults=facts["defaults"],
        public_days=facts["global"],
        personal_days=facts["personal"],
        operator_profiles=facts["profiles"],
        shift_profiles=facts["shift_profiles"],
        shift_patterns=facts["patterns"],
    )


def calendar_inputs_from_archive_tables(tables: Mapping[str, Any]) -> CalendarInputs:
    return CalendarInputs(
        defaults=tables["WorkbenchCalendarDefaults"],
        public_days=tables["WorkCalendar"],
        personal_days=tables["OperatorCalendar"],
        operator_profiles=tables["WorkbenchOperatorProfiles"],
        shift_profiles=tables["WorkbenchShiftProfiles"],
        shift_patterns=tables["WorkbenchShiftPatternDays"],
    )


def calendar_inputs_from_connection(
    conn: Any,
    *,
    public_days: Sequence[Dict[str, Any]],
) -> CalendarInputs:
    row = CalendarDefaultsRepository(conn).get()
    return CalendarInputs(
        defaults=() if row is None else (row,),
        public_days=public_days,
    )
