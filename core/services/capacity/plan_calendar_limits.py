"""Bounds that keep one calendar projection request finite."""

from core.services.scheduler.calendar.engine import MAX_CALENDAR_DATES

MAX_POLICY_CELLS = 40000

__all__ = ["MAX_CALENDAR_DATES", "MAX_POLICY_CELLS"]
