"""Shared test helper for building WorkCalendarNormalizationContext with global default workday periods."""

from __future__ import annotations

from core.models.calendar_periods import DEFAULT_WORK_PERIODS, admit_periods, decode_period_facts
from core.services.scheduler.calendar.admin import WorkCalendarNormalizationContext
from core.services.scheduler.calendar.defaults import validate_default_periods
from data.repositories.calendar_defaults_repo import CalendarDefaultsRepository


def _default_periods_json(conn) -> str:
    row = CalendarDefaultsRepository(conn).get()
    facts = admit_periods(DEFAULT_WORK_PERIODS) if row is None else decode_period_facts(row["periods_json"])
    validate_default_periods(facts.periods)
    return facts.periods_json


def work_calendar_normalization_context(conn, logger=None) -> WorkCalendarNormalizationContext:
    return WorkCalendarNormalizationContext(
        conn,
        logger=logger,
        periods_json_reader=lambda: _default_periods_json(conn),
    )
